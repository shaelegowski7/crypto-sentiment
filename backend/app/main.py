from fastapi import FastAPI, Depends, HTTPException, Header, BackgroundTasks, Query
from sqlalchemy.orm import Session
from sqlalchemy import or_ as sa_or, func as sa_func
from fastapi import Request
from . import models, schemas
from .database import engine, get_db
from .scraper import fetch_headlines, fetch_rss_headlines, BACKGROUND_TICKERS, fetch_background_headlines, fetch_hn_headlines, HN_QUERIES, publisher_from_url, YAHOO_SOURCE_TYPE
from .ai_sources import fetch_ai_headlines
from .sentiment import analyse_sentiment
from .sources import classify_source, filter_sources, news_headlines, social_headline_filter
from .prices import fetch_prices, fetch_latest_price, fetch_latest_prices_all, fetch_latest_stock_price
from .candles import fetch_intraday_prices, INTRADAY_BACKFILL_PERIOD, INTRADAY_REFRESH_PERIOD
from datetime import datetime, timedelta, timezone
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from apscheduler.schedulers.background import BackgroundScheduler
from app.brief import send_morning_briefs
from app.trend_signal import send_trend_signal_email
from app.funding_monitor import check_funding_season
from app.trade_card import build_trade_card, format_trade_card_html, format_trade_card_text
from . import models
import math
from .database import SessionLocal
from scipy.stats import pearsonr
from fastapi.responses import StreamingResponse
from slowapi import Limiter
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from fastapi.responses import JSONResponse, Response, HTMLResponse
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from collections import defaultdict
from contextlib import asynccontextmanager
from typing import Literal
from prometheus_fastapi_instrumentator import Instrumentator
from prometheus_client import Counter, Gauge, Histogram
import numpy as np
import resend
import html
import os
import re
import uuid
import json
import requests
import stripe
import csv
import io
import secrets
import hashlib
from apscheduler.triggers.cron import CronTrigger
import time
import base64

last_scrape_time = None
last_scrape_duration = None

stripe.api_key = os.getenv("STRIPE_SECRET_KEY")
METRICS_TOKEN = os.getenv("METRICS_TOKEN")

models.Base.metadata.create_all(bind=engine)

# Idempotent schema patches for tables that already exist in prod.  We don't
# use Alembic here, and `create_all` doesn't add columns to existing tables,
# so any new APIKey/etc. column we introduce needs a hand-rolled ALTER guarded
# by `IF NOT EXISTS` (Postgres 9.6+).  Failure to add doesn't crash startup —
# the column may already be there or the DB user may lack DDL rights; we log
# and continue, and the app will 500 loudly on first use if the schema is
# genuinely wrong.
def _apply_startup_ddl_patches():
    from sqlalchemy import text as _text
    patches = [
        "ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS unlimited BOOLEAN DEFAULT FALSE NOT NULL",
        # Free keys moved from a one-off 100 calls to 1000 per rolling 30-day
        # window (see models.APIKey).  The UPDATE is data, not schema, but it
        # belongs with the change that needs it: lift existing free keys to the
        # new allowance.  Idempotent -- nothing matches once it has run.  The
        # monthly_allowance guard matters: a free key upgraded through Checkout
        # keeps its old free_calls=100 on top of the plan, and must not gain 900.
        "ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS free_window_started_at TIMESTAMP",
        "ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS free_window_calls INTEGER DEFAULT 0 NOT NULL",
        "UPDATE api_keys SET free_calls = 1000 WHERE free_calls = 100 "
        "AND COALESCE(monthly_allowance, 0) = 0 AND NOT unlimited",
        # Pro 1000 -> 15000 and Data 5000 -> 200000 calls/month.  The webhook
        # and /api/keys/me only write an allowance on purchase or a dashboard
        # visit, so without this, existing subscribers would keep the old one
        # (and be cut off past it) indefinitely.  The old values map 1:1 onto
        # tiers, nothing else writes them, and once lifted nothing matches.
        "UPDATE api_keys SET monthly_allowance = 15000 WHERE monthly_allowance = 1000",
        "UPDATE api_keys SET monthly_allowance = 200000 WHERE monthly_allowance = 5000",
        # Calls granted on a request-more ask (see AllowanceRequest).
        "ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS extra_calls INTEGER DEFAULT 0 NOT NULL",
        # Widened deal sources (ScraperAI / StockTwits / X): body holds full
        # article text where available, source_type tags the origin.  Both
        # nullable so existing rows are unaffected.
        "ALTER TABLE headlines ADD COLUMN IF NOT EXISTS body TEXT",
        "ALTER TABLE headlines ADD COLUMN IF NOT EXISTS source_type VARCHAR",
        # OHLC for candlestick charts — nullable, see models.Price docstring.
        "ALTER TABLE prices ADD COLUMN IF NOT EXISTS open_price DOUBLE PRECISION",
        "ALTER TABLE prices ADD COLUMN IF NOT EXISTS high_price DOUBLE PRECISION",
        "ALTER TABLE prices ADD COLUMN IF NOT EXISTS low_price DOUBLE PRECISION",
    ]
    try:
        with engine.begin() as conn:
            for stmt in patches:
                try:
                    conn.execute(_text(stmt))
                except Exception as e:
                    print(f"[STARTUP-DDL] skipped '{stmt}': {e}")
    except Exception as e:
        print(f"[STARTUP-DDL] transaction failed: {e}")
_apply_startup_ddl_patches()

def get_api_key_value(request: Request) -> str:
    """Rate limit by API key header, fall back to IP."""
    return request.headers.get("x-api-key") or get_remote_address(request)

# headers_enabled=True → SlowAPIMiddleware stamps X-RateLimit-Limit /
# X-RateLimit-Remaining / X-RateLimit-Reset (+ Retry-After on 429) onto every
# rate-limited route's response — standard developer-API behaviour.
limiter = Limiter(key_func=get_api_key_value, headers_enabled=True)

# ---------------------------------------------------------------------------
# NaN-safe JSON response
# ---------------------------------------------------------------------------
# Starlette's JSONResponse encodes with allow_nan=False, so any float('nan')
# or inf bubbling up from a handler (numpy stats, empty-bucket averages, etc.)
# crashes the request with "Out of range float values are not JSON compliant".
# Strict JSON has no representation for NaN/Inf, so the standard fix is to
# coerce to None at the boundary.  Registered as the FastAPI default so every
# endpoint gets the safety net without per-route changes.
def _scrub_non_finite(obj):
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _scrub_non_finite(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_scrub_non_finite(v) for v in obj]
    return obj


class SafeJSONResponse(JSONResponse):
    def render(self, content) -> bytes:
        return super().render(_scrub_non_finite(content))


app = FastAPI(default_response_class=SafeJSONResponse)

# ---------------------------------------------------------------------------
# Prometheus metrics
# ---------------------------------------------------------------------------

HEADLINES_INGESTED = Counter(
    "sfx_headlines_ingested_total",
    "Headlines successfully scored and stored",
    ["source", "ticker"],
)
SCRAPER_RUNS = Counter(
    "sfx_scraper_runs_total",
    "Scraper executions",
    ["status"],  # success | failure
)
SCRAPER_DURATION = Histogram(
    "sfx_scraper_duration_seconds",
    "How long a full scrape cycle takes",
)
ACTIVE_SUBSCRIPTIONS = Gauge(
    "sfx_active_subscriptions",
    "Active Stripe subscriptions",
    ["plan"],  # pro_monthly | pro_annual
)
API_CALLS = Counter(
    "sfx_api_calls_total",
    "Metered developer API calls",
    ["endpoint"],
)
FINBERT_LATENCY = Histogram(
    "sfx_finbert_latency_seconds",
    "FinBERT scoring latency per headline",
)

Instrumentator(
    should_group_status_codes=True,
    should_ignore_untemplated=True,
    excluded_handlers=["/metrics", "/health"],
).instrument(app).expose(
    app,
    endpoint="/metrics",
    include_in_schema=False,
)

# ---------------------------------------------------------------------------
# Metrics auth middleware — must be added before other middleware
# ---------------------------------------------------------------------------

@app.middleware("http")
async def protect_metrics(request: Request, call_next):
    if request.url.path == "/metrics":
        if METRICS_TOKEN:
            auth = request.headers.get("authorization", "")
            if auth.startswith("Basic "):
                try:
                    decoded = base64.b64decode(auth[6:]).decode()
                    password = decoded.split(":", 1)[-1]
                    if password != METRICS_TOKEN:
                        return JSONResponse(status_code=401, content={"detail": "Unauthorized"})
                except Exception:
                    return JSONResponse(status_code=401, content={"detail": "Unauthorized"})
            elif auth.startswith("Bearer "):
                if auth[7:] != METRICS_TOKEN:
                    return JSONResponse(status_code=401, content={"detail": "Unauthorized"})
            else:
                return JSONResponse(status_code=401, content={"detail": "Unauthorized"})
    return await call_next(request)


# ---------------------------------------------------------------------------
# Cache-Control middleware — allows CDN intermediaries and client browsers to
# cache hot read-only endpoints (public API, status, dashboard data) for short
# windows.  Writes and authed/personal endpoints get explicit no-store so they
# never leak between users.
# ---------------------------------------------------------------------------

_PUBLIC_GET_PREFIXES = ("/v1/",)
_PUBLIC_GET_PATHS = {"/", "/status", "/health", "/leaderboard", "/track-record", "/brief/latest", "/brief/archive"}
_PUBLIC_GET_DATA_PREFIXES = ("/dashboard/", "/correlation/", "/headlines/", "/prices/", "/summary/", "/brief/")

@app.middleware("http")
async def cache_control(request: Request, call_next):
    response = await call_next(request)
    if request.method != "GET" or response.status_code >= 400:
        return response
    path = request.url.path
    # Skip if endpoint already set Cache-Control explicitly
    if "cache-control" in (k.lower() for k in response.headers.keys()):
        return response
    if any(path.startswith(p) for p in _PUBLIC_GET_PREFIXES):
        # Developer API — 60s browser, 5min CDN, 10min stale-while-revalidate
        response.headers["Cache-Control"] = "public, max-age=60, s-maxage=300, stale-while-revalidate=600"
        response.headers["Vary"] = "Accept-Encoding, X-API-Key"
    elif path in _PUBLIC_GET_PATHS:
        response.headers["Cache-Control"] = "public, max-age=30, s-maxage=60, stale-while-revalidate=300"
        response.headers["Vary"] = "Accept-Encoding"
    elif any(path.startswith(p) for p in _PUBLIC_GET_DATA_PREFIXES):
        response.headers["Cache-Control"] = "public, max-age=60, s-maxage=300, stale-while-revalidate=600"
        response.headers["Vary"] = "Accept-Encoding"
    return response

# ---------------------------------------------------------------------------

app.state.limiter = limiter
app.add_middleware(GZipMiddleware, minimum_size=1000)


@app.middleware("http")
async def add_request_id(request: Request, call_next):
    """Stamp every response with a request id so support tickets and logs can
    be correlated ("what happened to req_ab12…?").  Cheap: one uuid per hit."""
    request.state.request_id = f"req_{uuid.uuid4().hex[:16]}"
    response = await call_next(request)
    response.headers["X-Request-Id"] = request.state.request_id
    return response


# ---------------------------------------------------------------------------
# /v1 error envelope
# ---------------------------------------------------------------------------
# Every /v1 error responds with the same shape — {"error": {"type", "message"}}
# — instead of FastAPI's bare {"detail": "..."}, so SDKs can branch on
# `error.type` (Stripe/Anthropic-style) rather than parsing prose. Scoped to
# /v1/* only: dashboard/admin/webhook routes keep their existing {"detail"}
# shape since the frontend already parses that.

def _v1_error_type(status_code: int) -> str:
    return {
        400: "invalid_request_error",
        401: "authentication_error",
        403: "permission_error",
        404: "not_found_error",
        402: "insufficient_quota",
        422: "invalid_request_error",
        429: "rate_limit_error",
    }.get(status_code, "api_error")


def _is_v1_path(request: Request) -> bool:
    return request.url.path.startswith("/v1/")


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    if not _is_v1_path(request):
        # Preserve FastAPI's default shape for every non-/v1 route.
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail}, headers=exc.headers)
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"type": _v1_error_type(exc.status_code), "message": exc.detail}},
        headers=exc.headers,
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    if not _is_v1_path(request):
        return JSONResponse(status_code=422, content={"detail": exc.errors()})
    # exc.errors() is a list of pydantic error dicts — collapse to one
    # readable message rather than exposing the raw structure.
    first = exc.errors()[0] if exc.errors() else {}
    loc = " -> ".join(str(p) for p in first.get("loc", []) if p != "query")
    message = f"{loc}: {first.get('msg')}" if loc else (first.get("msg") or "Invalid request")
    return JSONResponse(
        status_code=422,
        content={"error": {"type": "invalid_request_error", "message": message}},
    )


@app.exception_handler(RateLimitExceeded)
async def rate_limit_handler(request: Request, exc: RateLimitExceeded):
    message = f"Rate limit exceeded. {exc.detail}"
    content = (
        {"error": {"type": "rate_limit_error", "message": message}}
        if _is_v1_path(request)
        else {"detail": message}
    )
    response = JSONResponse(status_code=429, content=content)
    # Our custom handler bypasses slowapi's default, so re-inject the
    # X-RateLimit-*/Retry-After headers it would have set.
    try:
        response = request.app.state.limiter._inject_headers(response, request.state.view_rate_limit)
    except Exception:
        pass
    return response

app.add_middleware(SlowAPIMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://app.sentimentfx.org",
        "https://sentimentfx.org",
        "https://www.sentimentfx.org",
        "https://developers.sentimentfx.org",
        "http://localhost:5173",
        "https://status.sentimentfx.org",
    ],
    allow_methods=["*"],
    allow_headers=["*"],
    # Let browser-based API clients read the rate-limit and correlation headers.
    expose_headers=[
        "X-RateLimit-Limit", "X-RateLimit-Remaining", "X-RateLimit-Reset",
        "Retry-After", "X-Request-Id",
    ],
)

TICKERS = ["BTC", "ETH", "SOL", "XRP", "DOGE", "EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "USDCHF", "NZDUSD"]

TICKER_CATEGORIES = {
    "crypto":      {"BTC", "ETH", "SOL", "XRP", "DOGE"},
    "fx":          {"EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "USDCHF", "NZDUSD"},
    "stocks":      {"AAPL", "MSFT", "GOOGL", "AMZN", "META", "NVDA", "TSLA",
                    "JPM", "BAC", "GS", "V", "MA",
                    "XOM", "JNJ", "AMD", "NFLX", "WMT", "UBER", "CRM", "PLTR"},
    "etfs":        {"SPY", "QQQ", "GLD", "SLV", "USO", "ARKK"},
    "commodities": {"GC=F", "SI=F", "CL=F", "NG=F"},
}


def _category_for(ticker: str) -> str:
    for cat, members in TICKER_CATEGORIES.items():
        if ticker in members:
            return cat
    return "other"

# Stripe price IDs for Data tier
DATA_PRICE_IDS = {
    "price_1TUqVG2NzVdYK0wrKrPTE28e",
    "price_1TUqVx2NzVdYK0wryheortJg",
}
# Stripe price IDs for the Brief-only tier (£~10/mo).  Sourced from env so the
# user can spin up Stripe prices independently and just set BRIEF_PRICE_ID_*
# without a redeploy.  Empty set if not configured — checkout still works for
# Pro/Data, but the brief tier can't be purchased until prices are wired.
BRIEF_PRICE_IDS = {
    p for p in (
        os.getenv("BRIEF_PRICE_ID_MONTHLY"),
        os.getenv("BRIEF_PRICE_ID_YEARLY"),
    ) if p
}
PRO_MONTHLY_ALLOWANCE = 15000
DATA_MONTHLY_ALLOWANCE = 200000
FREE_WINDOW_ALLOWANCE = 1000   # per 30-day window; mirrors models.APIKey.free_calls' default


def _tier_for_price(price_id: str | None) -> str:
    """Map a plan price to its tier.  Brief is the cheapest, with no API
    allowance; Data is the most expensive, with the largest; anything else is
    Pro.  Shared by checkout and subscription-end so the two can't disagree."""
    if price_id in BRIEF_PRICE_IDS:
        return "brief"
    if price_id in DATA_PRICE_IDS:
        return "data"
    return "pro"


def _allowance_for_tier(tier: str | None) -> int:
    """Monthly API allowance a tier carries.  Brief and free carry none."""
    return {"data": DATA_MONTHLY_ALLOWANCE, "pro": PRO_MONTHLY_ALLOWANCE}.get(tier, 0)

# Tiers that get full access to the morning brief archive content.  Free
# users see the AI-summary paragraph + ticker list only; anyone in this set
# sees the full per-ticker breakdown that subscribers received by email.
_BRIEF_FULL_ACCESS_TIERS = {"brief", "pro", "data"}


# ---------------------------------------------------------------------------
# API key helpers
# ---------------------------------------------------------------------------

def _hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()

def _make_key() -> str:
    return "sfx_" + secrets.token_hex(24)

def _sget(obj, key, default=None):
    """Read a field from a Stripe resource OR a plain dict.

    stripe-python's StripeObject no longer subclasses dict, so `.get()` on any
    Stripe resource raises `AttributeError: get` — the attribute lookup falls
    through __getattr__, which treats "get" as a missing *field name* rather
    than a method.  requirements.txt pins `stripe` unpinned, so a rebuild can
    move across that boundary with no code change and no warning; the webhook
    handlers below then 500 on every event, Stripe retries for ~3 days and
    gives up, and paying customers get nothing.  Subscript access works on both
    shapes, and nested values that come back as plain dicts still need .get(),
    so this handles either.
    """
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    try:
        return obj[key]
    except (KeyError, AttributeError, TypeError):
        return default


# No per-call overage.  Every plan hard-stops at its allowance; callers who
# need more ask through POST /api/keys/request-more and an admin grants
# `extra_calls` (POST /admin/keys/grant).  The old £0.01/call metered price
# (STRIPE_METERED_PRICE_ID) is no longer attached to anything, and
# track_usage no longer emits meter events.  Subscriptions that already carry
# the metered item keep it, but with no usage reported it invoices £0.


def _create_stripe_customer_only(email: str):
    """Customer record with NO subscription — used for every new API key.

    We still want the customer row so an upgrade later has something to attach
    to.  Nothing here can bill: keys hard-stop at their allowance (see
    _allowance_exhausted), and plans are paid for through Checkout.
    """
    try:
        customer = stripe.Customer.create(email=email)
        return customer.id, None
    except Exception as e:
        print(f"Stripe error: {e}")
        return None, None


# Statuses under which a subscription still entitles its holder to the plan.
# past_due = Stripe is still retrying the payment; the plan hasn't ended yet.
_LIVE_SUB_STATUSES = {"active", "trialing", "past_due"}
_TIER_RANK = {"brief": 1, "pro": 2, "data": 3}


def _live_plan_tier(customer_ids) -> str | None:
    """The best plan tier still live across these Stripe customers, or None.

    One person can hold several Stripe customers (free signup creates one,
    Checkout may create another), so all of theirs are checked.  Metered items
    are skipped: some customers still carry the old £0.01/call price as a line
    item or as a whole separate subscription (annual buyers), and that ending
    says nothing about whether their plan has.
    """
    best = None
    for customer_id in customer_ids:
        subs = stripe.Subscription.list(customer=customer_id, status="all", limit=100)
        for sub in subs.auto_paging_iter():
            if _sget(sub, "status") not in _LIVE_SUB_STATUSES:
                continue
            for item in _sget(_sget(sub, "items"), "data", []) or []:
                price = _sget(item, "price")
                if _sget(_sget(price, "recurring"), "usage_type") == "metered":
                    continue
                tier = _tier_for_price(_sget(price, "id"))
                if best is None or _TIER_RANK[tier] > _TIER_RANK[best]:
                    best = tier
    return best


def _apply_tier_to_keys(keys, tier: str | None) -> list[str]:
    """Set each key's allowance to what `tier` carries; returns what changed.

    No plan (or Brief, which has no API allowance) drops a key to the free
    30-day window.  Unlimited keys are internal and never touched.
    `extra_calls` (a request-more grant) is left alone: an admin made it, an
    admin can withdraw it.
    """
    allowance = _allowance_for_tier(tier)
    changed = []
    for key in keys:
        if key.unlimited or (key.monthly_allowance or 0) == allowance:
            continue
        before = key.monthly_allowance or 0
        key.monthly_allowance = allowance
        if allowance == 0:
            key.free_calls = FREE_WINDOW_ALLOWANCE
        changed.append(f"{key.key_prefix}: {before:,} -> {allowance:,}/mo"
                       + (" (free window)" if allowance == 0 else ""))
    return changed


def _is_paid_plan(api_key) -> bool:
    """True when this key is NOT on the free 30-day window.

    Paid plans (monthly_allowance > 0) refill on the calendar month; `unlimited`
    is the internal/dogfood flag and is never gated at all.  Neither opens a
    free window.
    """
    if getattr(api_key, "unlimited", False):
        return True
    return (api_key.monthly_allowance or 0) > 0


FREE_WINDOW = timedelta(days=30)


def _free_window_end(api_key, now: datetime | None = None) -> datetime | None:
    """When the free key's current 30-day window lapses; None if none is running.

    A window opens on the key's first billable call (see track_usage), not on a
    calendar boundary and not at key creation, so an unused key never burns
    days of its allowance.  Once it lapses, the next billable call opens a
    fresh one.
    """
    start = getattr(api_key, "free_window_started_at", None)
    if start is None:
        return None
    end = start + FREE_WINDOW
    return end if (now or datetime.utcnow()) < end else None


def _free_window_calls(api_key, now: datetime | None = None) -> int:
    """Calls counted against the current free window -- 0 once it has lapsed."""
    if _free_window_end(api_key, now) is None:
        return 0
    return api_key.free_window_calls or 0


def _included_calls(api_key) -> int:
    """Calls the key may make per period: its plan's allowance plus any granted.

    `extra_calls` is what an admin grants on a request-more ask.  It lives in
    its own column because /api/keys/me rewrites `monthly_allowance` to the
    tier's figure on every dashboard visit, which would silently undo a raise.
    """
    return ((api_key.free_calls or 0) + (api_key.monthly_allowance or 0)
            + (getattr(api_key, "extra_calls", 0) or 0))


def _quota_snapshot(api_key) -> tuple[int | None, int, int | None]:
    """(limit, used, remaining) on whichever clock actually gates this key.

    Two clocks, deliberately:
      * free tier  -> per rolling 30-day window that starts at the key's first
                      billable call, counted in `free_window_calls`
                      (see _free_window_end).
      * paid plans -> per calendar month, counted in `calls_this_month`
                      (which the monthly reset job zeroes).
    Enforcement (_allowance_exhausted) reads this, so the X-Quota-* headers and
    /v1/usage can't report a quota the gate doesn't use.  Unlimited keys have
    no limit and no remaining.
    """
    if getattr(api_key, "unlimited", False):
        return None, api_key.calls_used or 0, None
    included = _included_calls(api_key)
    used = (api_key.calls_this_month or 0) if _is_paid_plan(api_key) else _free_window_calls(api_key)
    return included, used, max(included - used, 0)


def _allowance_exhausted(api_key) -> bool:
    """True when the key has spent its allowance and must be cut off.

    Every plan hard-stops: there is no per-call overage.  Callers who need
    more ask through POST /api/keys/request-more.  Unlimited keys never stop.
    """
    _, _, remaining = _quota_snapshot(api_key)
    return remaining is not None and remaining <= 0


def _quota_resets_at(api_key, now: datetime | None = None) -> datetime | None:
    """When this key's included calls next refill.

    Paid (and unlimited) keys: 00:00 UTC on the 1st, when the monthly reset job
    runs.  Free keys: the end of the running 30-day window, or None when no
    window is running -- the next billable call starts one with the full
    allowance.
    """
    now = now or datetime.utcnow()
    if not _is_paid_plan(api_key):
        return _free_window_end(api_key, now)
    return datetime(now.year + (1 if now.month == 12 else 0),
                    1 if now.month == 12 else now.month + 1, 1)


def _usage_payload(api_key) -> dict:
    """The usage report shared by GET /v1/usage and the MCP get_usage tool.

    One function rather than two mirrored copies: the copies drifted once
    already (both reported a free key's remaining calls on the wrong clock).
    """
    if api_key.unlimited:
        plan = "unlimited"
    elif _is_paid_plan(api_key):
        plan = "paid"
    else:
        # Not stripe_customer_id: free signup creates a customer record too,
        # which used to make every free key report itself as paid.
        plan = "free"
    _, _, remaining = _quota_snapshot(api_key)
    resets_at = _quota_resets_at(api_key)
    return {
        "key_prefix": api_key.key_prefix,
        "plan": plan,
        "calls_this_month": api_key.calls_this_month or 0,
        "calls_total": api_key.calls_used or 0,
        "included_allowance": _included_calls(api_key),
        "included_remaining": remaining,
        # Kept for existing clients; always false since per-call overage was
        # removed.  Past the allowance, requests are refused, never billed.
        "overage_billing": False,
        "resets_at": resets_at.isoformat() + "Z" if resets_at else None,
        "request_more": REQUEST_MORE_URL,
    }


REQUEST_MORE_URL = "https://developers.sentimentfx.org/#request-more"

_QUOTA_MESSAGE = (
    "Allowance used up: this key has made its {included} calls for {period}, "
    "which refills {ends}. Nothing is billed past the allowance. Need more? "
    "Request a higher allowance at " + REQUEST_MORE_URL + " — check remaining "
    "calls any time at GET /v1/usage (always free)."
)


def _quota_message(api_key) -> str:
    resets = _quota_resets_at(api_key)
    return _QUOTA_MESSAGE.format(
        included=f"{_included_calls(api_key):,}",
        period="this month" if _is_paid_plan(api_key) else "this 30-day window",
        ends=resets.strftime("%Y-%m-%d %H:%M UTC") if resets else "soon",
    )


def _email_new_api_key(email: str, key: str, tier: str, allowance: int) -> None:
    """Deliver a key minted by the Stripe webhook.

    Only used on the path where someone paid for an API plan without ever
    having created a free key — there is no browser session to hand the key
    back to, so email is the only channel.  The key is shown once here and
    never recoverable afterwards (we store a hash); losing it means using the
    reset-link flow, same as any other key.
    """
    try:
        resend.api_key = os.getenv("RESEND_API_KEY")
        resend.Emails.send({
            "from": "SentimentFX <hello@sentimentfx.org>",
            "to": email,
            "subject": "Your SentimentFX API key",
            "html": f"""
<!DOCTYPE html>
<html>
<body style="margin:0;padding:0;background:#080c10;font-family:'Courier New',monospace;">
<table width="100%" cellpadding="0" cellspacing="0" style="background:#080c10;padding:40px 20px;">
  <tr><td align="center">
    <table width="560" cellpadding="0" cellspacing="0" style="max-width:560px;width:100%;">
      <tr><td style="border-bottom:1px solid #21262d;padding-bottom:20px;">
        <span style="font-size:13px;font-weight:600;letter-spacing:0.2em;color:#f0b429;text-transform:uppercase;">SentimentFX</span>
      </td></tr>
      <tr><td style="padding:40px 0 32px;">
        <p style="font-size:10px;letter-spacing:0.2em;color:#f0b429;text-transform:uppercase;margin:0 0 20px;">— {tier.capitalize()} plan active</p>
        <h1 style="font-size:28px;font-weight:600;color:#e6edf3;margin:0 0 16px;line-height:1.2;">Your API key</h1>
        <p style="font-size:14px;color:#8b949e;line-height:1.7;margin:0 0 24px;">
          Thanks for subscribing. Your plan includes {allowance:,} API calls a month.
          Send this key as an <code style="color:#e6edf3;">X-API-Key</code> header.
        </p>
        <p style="font-size:15px;color:#f0b429;background:#0d1117;border:1px solid #f0b429;padding:14px 16px;margin:0 0 24px;word-break:break-all;">{key}</p>
        <p style="font-size:13px;color:#8b949e;line-height:1.7;margin:0 0 28px;">
          Save it now — it is stored as a hash and cannot be shown again.
          Check your remaining calls any time with <code style="color:#e6edf3;">GET /v1/usage</code> (free, never billed).
        </p>
        <a href="https://developers.sentimentfx.org" style="display:inline-block;font-size:12px;letter-spacing:0.1em;text-transform:uppercase;color:#080c10;background:#f0b429;padding:12px 22px;text-decoration:none;font-weight:600;">Read the docs</a>
      </td></tr>
      <tr><td style="border-top:1px solid #21262d;padding-top:20px;">
        <p style="font-size:11px;color:#484f58;margin:0;">SentimentFX · sentimentfx.org</p>
      </td></tr>
    </table>
  </td></tr>
</table>
</body>
</html>
""",
        })
    except Exception as e:
        # Never let a mail failure roll back a completed purchase.  The key row
        # is already committed; the buyer can recover it via the reset link.
        print(f"[BILLING] failed to email new API key to {email}: {e}")


# ---------------------------------------------------------------------------
# Auth dependencies
# ---------------------------------------------------------------------------

async def require_super_admin(authorization: str = Header(None)):
    """Email-allowlisted admin gate.  Uses Supabase JWT verification (same path
    as require_pro) but checks the user's email against the ADMIN_EMAILS env
    var (comma-separated, case-insensitive).  Cheaper than provisioning a
    separate admin token and works with the existing dashboard login flow —
    just sign in normally with an allowlisted email."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing authorization token")
    token = authorization.split(" ")[1]
    try:
        from supabase import create_client
        supabase_client = create_client(
            os.getenv("SUPABASE_URL"),
            os.getenv("SUPABASE_SERVICE_KEY"),
        )
        user_resp = supabase_client.auth.get_user(token)
        user = user_resp.user
        if not user:
            raise HTTPException(status_code=401, detail="Invalid token")
        allowlist = {
            e.strip().lower()
            for e in (os.getenv("ADMIN_EMAILS") or "").split(",")
            if e.strip()
        }
        if not allowlist:
            # If unset, deny — never allow open admin access by misconfiguration.
            raise HTTPException(status_code=403, detail="Admin allowlist not configured")
        if (user.email or "").lower() not in allowlist:
            raise HTTPException(status_code=403, detail="Admin only")
        return user
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"Auth error: {str(e)}")


async def require_pro(authorization: str = Header(None)):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing authorization token")

    token = authorization.split(" ")[1]

    try:
        from supabase import create_client
        supabase_client = create_client(
            os.getenv("SUPABASE_URL"),
            os.getenv("SUPABASE_SERVICE_KEY")
        )
        user_resp = supabase_client.auth.get_user(token)
        user = user_resp.user
        if not user:
            raise HTTPException(status_code=401, detail="Invalid token")

        profile = supabase_client.table("profiles").select("tier").eq("id", user.id).single().execute()
        tier = profile.data.get("tier")

        if tier not in ("pro", "data"):
            raise HTTPException(status_code=403, detail="Pro subscription required")

        return user
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"Auth error: {str(e)}")


async def require_admin(secret: str = None):
    admin_secret = os.getenv("ADMIN_SECRET")
    if not admin_secret or secret != admin_secret:
        raise HTTPException(status_code=401, detail="Unauthorized")


# Paths that keep working after a free key is exhausted.  Introspection has to
# stay reachable — being told "you're out of calls" is useless if the endpoint
# that tells you how many you have left is itself blocked.  Keep in sync with
# the free endpoints documented in CLAUDE.md.
_QUOTA_EXEMPT_PATHS = {"/v1/usage"}


def get_api_key(request: Request, x_api_key: str = Header(None), db: Session = Depends(get_db)):
    """Authenticate the key AND enforce its allowance.

    Enforcement lives here, rather than in a separate opt-in dependency, so
    that a newly added /v1 route is metered by default.  The failure mode of
    forgetting to opt in is giving the dataset away, which is the expensive
    direction to get wrong.
    """
    if not x_api_key:
        raise HTTPException(status_code=401, detail="Missing API key")

    key_hash = _hash_key(x_api_key)
    key = db.query(models.APIKey).filter(
        models.APIKey.key_hash == key_hash,
        models.APIKey.active == True
    ).first()
    if not key:
        raise HTTPException(status_code=401, detail="Invalid API key")

    if request.url.path not in _QUOTA_EXEMPT_PATHS and _allowance_exhausted(key):
        raise HTTPException(status_code=402, detail=_quota_message(key))
    return key


# ---------------------------------------------------------------------------
# Scheduled jobs
# ---------------------------------------------------------------------------

# Backtest-gated alerts: two thresholds a ticker must clear for an alert to
# fire.  A ticker whose OOS net is ≤0 or whose walk-forward positive-fold
# ratio is <70% is deemed to lack "our own backtest thinks the edge is real"
# — we suppress the alert rather than deliver a signal we cannot defend.
# The numbers are refreshed daily by _refresh_signal_quality(); check_alerts
# just reads the cached SignalQuality row (hot path stays fast).
_SIGNAL_QUALITY_MIN_OOS_NET_PCT   = 0.0    # strictly positive
_SIGNAL_QUALITY_MIN_WF_POS_RATIO  = 0.7    # ≥70% of walk-forward folds net-positive


def _signal_quality_gate(db, ticker: str) -> tuple[bool, str, dict | None]:
    """Consult the cached SignalQuality snapshot for `ticker`.

    Returns (gate_ok, reason, snapshot_dict).  When no row exists (fresh
    ticker, first-day-of-deploy, refresh crashed), we fail CLOSED with a
    reason of "no snapshot yet" so alerts don't fire on unvalidated tickers.
    Startup runs _refresh_signal_quality once so this only happens for
    genuinely-new tickers or after a wiped DB.
    """
    row = db.query(models.SignalQuality).filter(
        models.SignalQuality.ticker == ticker.upper()
    ).first()
    if row is None:
        return False, "no snapshot yet — will retry after next daily refresh", None
    snapshot = {
        "gate_ok": row.gate_ok,
        "oos_net_pct": row.oos_net_pct,
        "wf_pct_folds_positive": row.wf_pct_folds_positive,
        "wf_folds_total": row.wf_folds_total,
        "wf_folds_positive": row.wf_folds_positive,
        "n_trades_full": row.n_trades_full,
        "reason": row.reason,
        "computed_at": row.computed_at.isoformat() + "Z" if row.computed_at else None,
    }
    return bool(row.gate_ok), row.reason or ("gate passed" if row.gate_ok else "gate failed"), snapshot


def check_alerts(db):
    alerts = db.query(models.Alert).filter(models.Alert.active == True).all()

    for alert in alerts:
        recent = news_headlines(db).filter(
            models.Headline.ticker == alert.ticker,
            models.Headline.published_at >= datetime.utcnow() - timedelta(hours=24)
        ).all()

        if not recent:
            continue

        filtered = [h.sentiment_score for h in recent if abs(h.sentiment_score) > 0.05]
        avg_score = sum(filtered) / len(filtered) if filtered else 0


        triggered = (
            alert.direction == "above" and avg_score >= alert.threshold
        ) or (
            alert.direction == "below" and avg_score <= alert.threshold
        )

        if triggered:
            # Backtest gate — suppress alerts on tickers our own backtest can't
            # validate.  A user who set an alert on a gated ticker gets nothing
            # this cycle; the log entry names the reason so we can inspect via
            # /admin/signal-quality and (eventually) surface it in the UI.
            gate_ok, gate_reason, gate_snapshot = _signal_quality_gate(db, alert.ticker)
            if not gate_ok:
                print(f"[ALERT-GATE] {alert.ticker}: suppressing alert — {gate_reason}")
                continue
            # Build the full trade card BEFORE sending — if the card fails to
            # build (eg. backtest DB queries crash), we'd rather log and skip
            # than fall back to a bare-data email that under-delivers value.
            try:
                card = build_trade_card(db, alert.ticker)
            except Exception as e:
                print(f"Alert trade-card build error for {alert.ticker}: {e}")
                continue

            # Subject reflects the recommendation, not the bare threshold —
            # this is what shows up in the user's inbox preview and is the
            # single biggest pull on whether they open the email.
            if card["direction"] == "NEUTRAL":
                subject = f"SentimentFX: {alert.ticker} alert triggered"
            else:
                conf = card["confidence"].upper()
                subject = f"SentimentFX: {card['direction']} signal on {alert.ticker} · {conf} confidence"

            try:
                resend.api_key = os.getenv("RESEND_API_KEY")
                resend.Emails.send({
                    "from": "SentimentFX <hello@sentimentfx.org>",
                    "to": alert.email,
                    "subject": subject,
                    "html": format_trade_card_html(card),
                    # Plain-text fallback for clients that prefer it (or strip HTML).
                    # Mail providers also use this to score deliverability.
                    "text": format_trade_card_text(card),
                })
                alert.active = False
                alert.fired_at = datetime.utcnow()

                # Log an outcome row for every fired alert that recommended a
                # trade — feeds the future /track-record page.  Skip NEUTRAL
                # cards (no trade to settle).  Entry price = latest known close
                # on the Price table at fire time.  Settlement happens later
                # via the settle_alert_outcomes scheduler.
                if card["direction"] in ("LONG", "SHORT"):
                    latest_price = db.query(models.Price).filter(
                        models.Price.ticker == alert.ticker
                    ).order_by(models.Price.date.desc()).first()
                    entry_price = latest_price.close_price if latest_price else None
                    if entry_price is None:
                        print(f"[ALERT-OUTCOME] {alert.ticker}: no price on record, skipping outcome log")
                    else:
                        db.add(models.AlertOutcome(
                            alert_id=alert.id,
                            user_id=alert.user_id,
                            email=alert.email,
                            ticker=alert.ticker,
                            direction=card["direction"],
                            confidence=card["confidence"],
                            hold_days=card.get("exit_in_days") or 7,
                            fired_at=datetime.utcnow(),
                            entry_price=entry_price,
                            card_snapshot=json.dumps(card, default=str),
                        ))
                db.commit()
            except Exception as e:
                print(f"Alert email error: {e}")


def settle_alert_outcomes():
    """Settle alert outcomes whose hold period has elapsed.

    For each unsettled AlertOutcome where fired_at + hold_days <= now, look up
    the latest Price row for that ticker and record the exit + signed return.
    Stocks settle on the next trading day after the target if the target falls
    on a weekend — we just take whichever close is most recent, which biases
    toward "actual realisable price" rather than ghost weekend marks.

    Runs once a day; one missed settlement is fine — picked up next pass.
    """
    db = SessionLocal()
    settled_count = 0
    try:
        now = datetime.utcnow()
        # Pull unsettled outcomes that have ripened
        pending = db.query(models.AlertOutcome).filter(
            models.AlertOutcome.settled == False,
            models.AlertOutcome.entry_price.isnot(None),
        ).all()

        for outcome in pending:
            target_exit = outcome.fired_at + timedelta(days=outcome.hold_days)
            if now < target_exit:
                continue   # not ripe yet

            # Find latest price AT OR AFTER target_exit.  If no price has been
            # logged that late, fall back to the most recent overall — this
            # happens for low-coverage tickers; better an imperfect settlement
            # than leaving rows unsettled forever.
            exit_row = db.query(models.Price).filter(
                models.Price.ticker == outcome.ticker,
                models.Price.date >= target_exit,
            ).order_by(models.Price.date.asc()).first()
            if exit_row is None:
                exit_row = db.query(models.Price).filter(
                    models.Price.ticker == outcome.ticker,
                ).order_by(models.Price.date.desc()).first()
            if exit_row is None:
                continue   # ticker has zero price data — punt

            exit_price = exit_row.close_price
            entry = outcome.entry_price

            if outcome.direction == "LONG":
                ret = (exit_price - entry) / entry * 100
            elif outcome.direction == "SHORT":
                ret = (entry - exit_price) / entry * 100
            else:
                ret = 0.0   # shouldn't happen — NEUTRAL outcomes aren't logged

            outcome.exit_price = exit_price
            outcome.exit_at = exit_row.date
            outcome.return_pct = round(ret, 3)
            outcome.settled = True
            settled_count += 1

        if settled_count:
            db.commit()
        print(f"[OUTCOMES] settled {settled_count} alert outcome(s)")
    except Exception as e:
        db.rollback()
        print(f"[OUTCOMES] settle error: {e}")
    finally:
        db.close()


def refresh_subscription_gauge():
    """Query Stripe for active subscription counts and update the gauge."""
    try:
        monthly_count = 0
        annual_count = 0
        subscriptions = stripe.Subscription.list(status="active", limit=100)
        for sub in subscriptions.auto_paging_iter():
            for item in sub["items"]["data"]:
                interval = item["price"].get("recurring", {}).get("interval", "")
                if interval == "month":
                    monthly_count += 1
                elif interval == "year":
                    annual_count += 1
        ACTIVE_SUBSCRIPTIONS.labels(plan="pro_monthly").set(monthly_count)
        ACTIVE_SUBSCRIPTIONS.labels(plan="pro_annual").set(annual_count)
    except Exception as e:
        print(f"Subscription gauge refresh error: {e}")


def _ingest_headlines(db, headlines: list, label: str) -> int:
    """Dedup + FinBERT-score + save a batch of headline dicts.  Returns the
    number of NEW rows actually inserted (existing URLs are silently skipped).
    Used by both the 15-min RSS job and the hourly omnibus job so the ingest
    semantics stay identical regardless of which scheduler fires.

    `seen` covers repeats inside the batch: the session doesn't autoflush, so
    the lookup below can't see rows added earlier in this same call.  A Reddit
    feed is fetched once and fanned out to every ticker that lists it, so a
    post naming two coins arrives twice in one batch; like the per-ticker RSS
    path, the first ticker keeps it and FinBERT scores it once."""
    saved = 0
    seen = set()
    for h in headlines:
        if h["url"] in seen:
            continue
        seen.add(h["url"])
        exists = db.query(models.Headline).filter(
            models.Headline.url == h["url"]
        ).first()
        if exists:
            continue
        t0 = time.time()
        sentiment = analyse_sentiment(h["title"])
        FINBERT_LATENCY.observe(time.time() - t0)
        db.add(models.Headline(
            ticker=h["ticker"],
            title=h["title"],
            source=h["source"],
            url=h["url"],
            sentiment_score=sentiment["score"],
            sentiment_label=sentiment["label"],
            published_at=h["published_at"],
            body=h.get("body"),
            source_type=h.get("source_type"),
        ))
        # Labelled per feed where the fetcher names one: a Yahoo feed links to
        # 100+ sites, and a series per site would grow without limit.
        HEADLINES_INGESTED.labels(source=h.get("feed") or h["source"], ticker=h["ticker"]).inc()
        saved += 1
    return saved


def scrape_rss_only():
    """RSS-only headline ingestion.  Runs every 15 minutes — no prices, no
    GNews, no alerts.  RSS has no quota and FinBERT only fires on NEW rows
    (dedup happens first), so 4× polling cost is essentially zero on idle
    ticks and just discovers fresh headlines ~45 min sooner on average."""
    global last_scrape_time, last_scrape_duration
    start = time.time()
    print(f"[RSS-15M] fired at {datetime.utcnow()}")
    db = SessionLocal()
    any_failure = False
    try:
        for ticker in TICKERS:
            try:
                headlines = fetch_rss_headlines(ticker)
                saved = _ingest_headlines(db, headlines, "RSS")
                db.commit()
                print(f"[RSS-15M] {ticker}: +{saved} new / {len(headlines)} fetched")
            except Exception as e:
                any_failure = True
                db.rollback()
                print(f"[RSS-15M] {ticker} error: {e}")

        for ticker in BACKGROUND_TICKERS:
            try:
                headlines = fetch_background_headlines(ticker)
                saved = _ingest_headlines(db, headlines, "BACKGROUND")
                db.commit()
                print(f"[RSS-15M] {ticker}: +{saved} new / {len(headlines)} fetched")
            except Exception as e:
                any_failure = True
                db.rollback()
                print(f"[RSS-15M] {ticker} error: {e}")

        # Widened deal sources.  Each is best-effort and fully isolated: a
        # failure logs, flags the run, and rolls back its own ticker, but never
        # aborts the RSS job above.  All emit the same headline dict shape, so
        # _ingest_headlines dedups + FinBERT-scores them identically.
        #   - AI: ScraperAI replay configs (server-rendered, RSS-less news)
        # (StockTwits and X were removed on 2026-11-14; see scraper.py.)
        for ticker in list(TICKERS) + BACKGROUND_TICKERS:
            for fetch, label in ((fetch_ai_headlines, "AI"),):
                try:
                    headlines = fetch(ticker)
                    if not headlines:
                        continue
                    saved = _ingest_headlines(db, headlines, label)
                    db.commit()
                    print(f"[RSS-15M] {ticker} [{label}]: +{saved} new / {len(headlines)} fetched")
                except Exception as e:
                    any_failure = True
                    db.rollback()
                    print(f"[RSS-15M] {ticker} [{label}] error: {e}")
    finally:
        db.close()

    elapsed = round(time.time() - start, 2)
    status = "failure" if any_failure else "success"
    SCRAPER_RUNS.labels(status=status).inc()
    SCRAPER_DURATION.observe(elapsed)
    last_scrape_time = datetime.now(timezone.utc).isoformat()
    last_scrape_duration = elapsed
    print(f"[RSS-15M] complete in {elapsed}s (status={status})")


def scrape_all():
    """Hourly omnibus: GNews (gated off via GNEWS_ENABLED by default), price
    refresh for primary + background tickers, and alert checks.  RSS is
    handled by scrape_rss_only at higher cadence — this job intentionally
    does NOT re-scrape RSS to avoid wasting FinBERT calls on guaranteed-empty
    dedups every hour at minute=0."""
    global last_scrape_time, last_scrape_duration
    start = time.time()
    print(f"[SCHEDULER] fired at {datetime.utcnow()}")
    db = SessionLocal()
    any_failure = False
    try:
        latest_prices = fetch_latest_prices_all()
    except Exception as e:
        print(f"[SCHEDULER] price fetch error: {e}")
        latest_prices = {}

    for ticker in TICKERS:
        try:
            # GNews returns [] unless GNEWS_ENABLED=true — see scraper.fetch_headlines
            headlines = fetch_headlines(ticker)
            saved_count = _ingest_headlines(db, headlines, "GNEWS")

            prices = latest_prices.get(ticker)
            if prices:
                existing = db.query(models.Price).filter(
                    models.Price.ticker == prices["ticker"],
                    models.Price.date == prices["date"]
                ).first()
                if existing:
                    # Live spot ticks have no OHLC of their own — accumulate
                    # today's high/low across repeated hourly ticks instead of
                    # overwriting, so by end-of-day the placeholder row has
                    # approximated a real intraday range rather than staying a
                    # flat doji. `open_price` is left as whatever the first
                    # tick of the day set it to.
                    existing.close_price = prices["close_price"]
                    existing.volume = prices["volume"]
                    existing.high_price = max(existing.high_price or prices["close_price"], prices["close_price"])
                    existing.low_price = min(existing.low_price or prices["close_price"], prices["close_price"])
                else:
                    price = models.Price(
                        ticker=prices["ticker"],
                        close_price=prices["close_price"],
                        open_price=prices["close_price"],
                        high_price=prices["close_price"],
                        low_price=prices["close_price"],
                        volume=prices["volume"],
                        date=prices["date"]
                    )
                    db.add(price)

            db.commit()
            print(f"[SCHEDULER] {ticker} committed: {saved_count} new / {len(headlines)} fetched")
        except Exception as e:
            any_failure = True
            db.rollback()
            print(f"[SCHEDULER] {ticker} error: {e}")

    for ticker in BACKGROUND_TICKERS:
        try:
            price_data = fetch_latest_stock_price(ticker)
            if price_data:
                existing_price = db.query(models.Price).filter(
                    models.Price.ticker == price_data["ticker"],
                    models.Price.date == price_data["date"]
                ).first()
                if existing_price:
                    existing_price.close_price = price_data["close_price"]
                    existing_price.high_price = max(existing_price.high_price or price_data["close_price"], price_data["close_price"])
                    existing_price.low_price = min(existing_price.low_price or price_data["close_price"], price_data["close_price"])
                else:
                    db.add(models.Price(
                        **price_data,
                        open_price=price_data["close_price"],
                        high_price=price_data["close_price"],
                        low_price=price_data["close_price"],
                    ))

            db.commit()
            print(f"[BACKGROUND] {ticker} price refreshed")
        except Exception as e:
            any_failure = True
            db.rollback()
            print(f"[BACKGROUND] {ticker} error: {e}")

    try:
        check_alerts(db)
    except Exception as e:
        print(f"[SCHEDULER] alert check error: {e}")
    finally:
        db.close()

    elapsed = round(time.time() - start, 2)
    status = "failure" if any_failure else "success"
    SCRAPER_RUNS.labels(status=status).inc()
    SCRAPER_DURATION.observe(elapsed)
    last_scrape_time = datetime.now(timezone.utc).isoformat()
    last_scrape_duration = elapsed
    print(f"Scheduled scrape complete in {elapsed}s (status={status})")


def scrape_intraday_prices():
    """Hourly top-up of 1h OHLCV bars for candlestick charts. Isolated from
    scrape_all's daily price refresh — a failure here never touches the daily
    Price table or the alert/sentiment pipeline. Short period="2d" window per
    tick (see candles.INTRADAY_REFRESH_PERIOD); full history is filled once by
    POST /admin/intraday/backfill.
    """
    start = time.time()
    db = SessionLocal()
    all_tickers = list(TICKERS) + [t for t in BACKGROUND_TICKERS if t not in TICKERS]
    saved = 0
    try:
        for ticker in all_tickers:
            try:
                bars = fetch_intraday_prices(ticker, period=INTRADAY_REFRESH_PERIOD)
                for bar in bars:
                    existing = db.query(models.IntradayPrice).filter(
                        models.IntradayPrice.ticker == bar["ticker"],
                        models.IntradayPrice.ts == bar["ts"],
                    ).first()
                    if existing:
                        existing.close_price = bar["close_price"]
                        existing.open_price = bar["open_price"]
                        existing.high_price = bar["high_price"]
                        existing.low_price = bar["low_price"]
                        existing.volume = bar["volume"]
                    else:
                        db.add(models.IntradayPrice(**bar))
                        saved += 1
                db.commit()
            except Exception as e:
                db.rollback()
                print(f"[INTRADAY] {ticker} error: {e}")
    finally:
        db.close()
    print(f"[INTRADAY] done in {round(time.time() - start, 2)}s — {saved} new bars across {len(all_tickers)} tickers")


scheduler = BackgroundScheduler()
scheduler.add_job(
    lambda: send_morning_briefs(next(get_db())),
    CronTrigger(hour=7, minute=0, timezone="Europe/London"),
    id="morning_brief",
    replace_existing=True,
)
# Personal-use diversified trend signal (see trend_signal.py) — NOT the
# sentiment signal, NOT a product feature. Day 2 rather than day 1 so it
# never races a weekend/holiday-shifted month-end close still settling.
scheduler.add_job(
    lambda: send_trend_signal_email(next(get_db())),
    CronTrigger(day=2, hour=8, minute=0, timezone="Europe/London"),
    id="trend_signal",
    replace_existing=True,
)
# Basis-carry season monitor (see funding_monitor.py) — personal use. Daily
# because the whole point is not having to check manually; it only mails on
# a below->above hurdle crossing, so a quiet regime is silent.
scheduler.add_job(
    lambda: check_funding_season(next(get_db())),
    CronTrigger(hour=9, minute=0, timezone="Europe/London"),
    id="funding_monitor",
    replace_existing=True,
)
def reset_monthly_api_usage():
    db = SessionLocal()
    try:
        db.query(models.APIKey).update({"calls_this_month": 0})
        db.commit()
        print("[SCHEDULER] Monthly API usage reset complete")
    except Exception as e:
        print(f"[SCHEDULER] Monthly reset error: {e}")
    finally:
        db.close()


# RSS scrape runs at minute 0/15/30/45.  max_instances=1+coalesce=True means
# a slow run (FXStreet latency spikes can push a tick past 15min) won't
# pile up — APScheduler skips the overlap rather than spawning a parallel job.
scheduler.add_job(
    scrape_rss_only,
    CronTrigger(minute="*/15"),
    id="rss_scrape",
    max_instances=1,
    coalesce=True,
    replace_existing=True,
)
# Hourly omnibus stays at minute=0; if RSS run is still going it'll overlap
# briefly (different DB sessions, dedup-by-URL handles any contention), which
# is cheaper than staggering and having to reason about cross-job ordering.
scheduler.add_job(scrape_all, CronTrigger(minute=0))
# Intraday 1h candle top-up. minute=5 so it lands just after each hour closes
# and doesn't collide with scrape_all's minute=0 tick.
scheduler.add_job(
    scrape_intraday_prices,
    CronTrigger(minute=5),
    id="intraday_scrape",
    max_instances=1,
    coalesce=True,
    replace_existing=True,
)
scheduler.add_job(refresh_subscription_gauge, CronTrigger(minute=30))
scheduler.add_job(reset_monthly_api_usage, CronTrigger(day=1, hour=0, minute=0, timezone="UTC"))
# Settle ripened alert outcomes once a day.  06:00 UTC = after crypto close in
# all timezones we care about and well after equity weekly opens have settled.
scheduler.add_job(settle_alert_outcomes, CronTrigger(hour=6, minute=15, timezone="UTC"))
# Refresh SignalQuality daily at 05:00 UTC — before the 06:15 outcome-settlement
# job and well before the first business-hours alerts so gate decisions are
# never more than 24h stale.  See _run_signal_quality_refresh docstring.
#
# Wrapped in a lambda so the name lookup happens at call time, not at import
# time — `_run_signal_quality_refresh` and its helpers live near the admin
# endpoints ~2600 lines below, so a bare reference here would NameError at
# module load.  (morning_brief above also wraps in a lambda, though for a
# different reason — it passes a DB session argument.)
scheduler.add_job(lambda: _run_signal_quality_refresh(),
                  CronTrigger(hour=5, minute=0, timezone="UTC"),
                  id="signal_quality_refresh",
                  replace_existing=True)
scheduler.start()

# First-deploy safety net: if the SignalQuality table is empty (fresh table on
# first release, or DB wipe), populate it once in the background so alerts
# don't fail-closed on every ticker until tomorrow's 05:00 UTC job.  Uses the
# same background task machinery as the admin refresh route.
def _bootstrap_signal_quality_if_empty():
    db = SessionLocal()
    try:
        has_any = db.query(models.SignalQuality).first() is not None
    finally:
        db.close()
    if not has_any:
        print("[SIGNAL-QUALITY] table empty — running one-time bootstrap")
        _run_signal_quality_refresh()
    else:
        print("[SIGNAL-QUALITY] table populated — scheduler will refresh at 05:00 UTC daily")

# Kick the bootstrap in a scheduler one-shot so app start-up doesn't block on
# a 30-60s backtest sweep.  If the process dies mid-bootstrap, the next start
# just tries again; the refresh is idempotent (upsert semantics).
# _bootstrap_signal_quality_if_empty is defined above so passing it directly
# is fine; the name it references inside its body (_run_signal_quality_refresh)
# is only resolved when the scheduler actually fires the job 30s later.
# run_date must be timezone-aware: APScheduler interprets naive datetimes in
# the scheduler's *local* timezone, so a naive utcnow() on a non-UTC machine
# (e.g. local dev on BST) lands in the past and the one-shot is silently
# dropped as a misfire.
scheduler.add_job(_bootstrap_signal_quality_if_empty, "date",
                  run_date=datetime.now(timezone.utc) + timedelta(seconds=30))


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/")
def root():
    return {"message": "Crypto Sentiment API"}


@app.post("/scrape/all")
def scrape_all_endpoint(admin=Depends(require_admin)):
    scrape_all()
    return {"message": "Scrape complete", "last_scrape": last_scrape_time, "duration_seconds": last_scrape_duration}


@app.post("/scrape/{ticker}")
def scrape(ticker: str, db: Session = Depends(get_db), admin=Depends(require_admin)):
    headlines = fetch_headlines(ticker.upper()) + fetch_rss_headlines(ticker.upper())

    if not headlines:
        raise HTTPException(status_code=404, detail="No headlines found")

    saved = []
    for h in headlines:
        exists = db.query(models.Headline).filter(
            models.Headline.url == h["url"]
        ).first()
        if exists:
            continue
        t0 = time.time()
        sentiment = analyse_sentiment(h["title"])
        FINBERT_LATENCY.observe(time.time() - t0)
        headline = models.Headline(
            ticker=h["ticker"],
            title=h["title"],
            source=h["source"],
            url=h["url"],
            sentiment_score=sentiment["score"],
            sentiment_label=sentiment["label"],
            published_at=h["published_at"]
        )
        db.add(headline)
        saved.append(headline)
        HEADLINES_INGESTED.labels(source=h["source"], ticker=h["ticker"]).inc()

    prices = fetch_latest_price(ticker.upper())
    if prices:
        print(f"[DEBUG] querying date={prices['date']} type={type(prices['date'])}")
        existing = db.query(models.Price).filter(
            models.Price.ticker == prices["ticker"],
            models.Price.date == prices["date"]
        ).first()
        print(f"[DEBUG] existing={existing}")
        if existing:
            existing.close_price = prices["close_price"]
            existing.volume = prices["volume"]
            existing.high_price = max(existing.high_price or prices["close_price"], prices["close_price"])
            existing.low_price = min(existing.low_price or prices["close_price"], prices["close_price"])
        else:
            db.add(models.Price(
                ticker=prices["ticker"],
                close_price=prices["close_price"],
                open_price=prices["close_price"],
                high_price=prices["close_price"],
                low_price=prices["close_price"],
                volume=prices["volume"],
                date=prices["date"]
            ))

    db.commit()
    return {"message": f"Saved {len(saved)} headlines for {ticker}"}


def _backfill_prices_all():
    db = SessionLocal()
    all_tickers = list(TICKERS) + [t for t in BACKGROUND_TICKERS if t not in TICKERS]
    summary = {"saved": {}, "errors": {}}
    try:
        for ticker in all_tickers:
            try:
                prices = fetch_prices(ticker)
                if not prices:
                    summary["errors"][ticker] = "no data"
                    continue
                new_count = 0
                for p in prices:
                    exists = db.query(models.Price).filter(
                        models.Price.ticker == p["ticker"],
                        models.Price.date == p["date"],
                    ).first()
                    if exists:
                        continue
                    db.add(models.Price(
                        ticker=p["ticker"],
                        close_price=p["close_price"],
                        open_price=p["open_price"],
                        high_price=p["high_price"],
                        low_price=p["low_price"],
                        volume=p["volume"],
                        date=p["date"],
                    ))
                    new_count += 1
                db.commit()
                summary["saved"][ticker] = new_count
                print(f"[BACKFILL-PRICES] {ticker}: +{new_count} new / {len(prices)} fetched")
            except Exception as e:
                db.rollback()
                summary["errors"][ticker] = str(e)
                print(f"[BACKFILL-PRICES] {ticker} error: {e}")
    finally:
        db.close()
    print(f"[BACKFILL-PRICES] done — saved={sum(summary['saved'].values())} across {len(summary['saved'])} tickers, errors={len(summary['errors'])}")


# Must be registered before /prices/{ticker} so FastAPI doesn't capture "all"
# as a ticker name.
@app.post("/prices/all")
def save_all_prices(background_tasks: BackgroundTasks, admin=Depends(require_admin)):
    all_tickers = list(TICKERS) + [t for t in BACKGROUND_TICKERS if t not in TICKERS]
    background_tasks.add_task(_backfill_prices_all)
    return {
        "message": f"Queued price backfill for {len(all_tickers)} tickers — check logs for progress",
        "tickers": all_tickers,
    }


def _backfill_ohlc_all():
    """One-time reconciliation, distinct from `_backfill_prices_all`.  That
    function is insert-only (`if exists: continue`) so it will never correct
    an already-stored row — which means every daily Price row written before
    the open/high/low columns existed (all of history) or written from a live
    spot tick (open=high=low=close placeholder) would stay wrong/flat forever.
    This walks the same yfinance daily download and UPDATEs matching
    ticker+date rows in place. Safe to re-run; a no-op once history is clean.
    Not on a schedule — run once via POST /admin/prices/backfill-ohlc after
    this feature deploys.
    """
    db = SessionLocal()
    all_tickers = list(TICKERS) + [t for t in BACKGROUND_TICKERS if t not in TICKERS]
    summary = {"updated": {}, "errors": {}}
    try:
        for ticker in all_tickers:
            try:
                prices = fetch_prices(ticker)
                if not prices:
                    summary["errors"][ticker] = "no data"
                    continue
                by_date = {p["date"]: p for p in prices}
                rows = db.query(models.Price).filter(models.Price.ticker == ticker).all()
                updated = 0
                for row in rows:
                    p = by_date.get(row.date)
                    if not p:
                        continue
                    row.open_price = p["open_price"]
                    row.high_price = p["high_price"]
                    row.low_price = p["low_price"]
                    updated += 1
                db.commit()
                summary["updated"][ticker] = updated
                print(f"[BACKFILL-OHLC] {ticker}: reconciled {updated}/{len(rows)} rows")
            except Exception as e:
                db.rollback()
                summary["errors"][ticker] = str(e)
                print(f"[BACKFILL-OHLC] {ticker} error: {e}")
    finally:
        db.close()
    print(f"[BACKFILL-OHLC] done — updated={sum(summary['updated'].values())} across {len(summary['updated'])} tickers, errors={len(summary['errors'])}")


@app.post("/admin/prices/backfill-ohlc")
def backfill_ohlc(background_tasks: BackgroundTasks, admin=Depends(require_admin)):
    all_tickers = list(TICKERS) + [t for t in BACKGROUND_TICKERS if t not in TICKERS]
    background_tasks.add_task(_backfill_ohlc_all)
    return {
        "message": f"Queued OHLC reconciliation for {len(all_tickers)} tickers — check logs for progress",
        "tickers": all_tickers,
    }


def _backfill_intraday_all():
    """One-time deep backfill of 1h bars, bounded by yfinance's ~730-day cap
    on 60m history (see candles.INTRADAY_BACKFILL_PERIOD). Insert-only, same
    shape as _backfill_prices_all — the hourly scrape_intraday_prices job
    keeps things current going forward.
    """
    db = SessionLocal()
    all_tickers = list(TICKERS) + [t for t in BACKGROUND_TICKERS if t not in TICKERS]
    summary = {"saved": {}, "errors": {}}
    try:
        for ticker in all_tickers:
            try:
                bars = fetch_intraday_prices(ticker, period=INTRADAY_BACKFILL_PERIOD)
                if not bars:
                    summary["errors"][ticker] = "no data"
                    continue
                new_count = 0
                for bar in bars:
                    exists = db.query(models.IntradayPrice).filter(
                        models.IntradayPrice.ticker == bar["ticker"],
                        models.IntradayPrice.ts == bar["ts"],
                    ).first()
                    if exists:
                        continue
                    db.add(models.IntradayPrice(**bar))
                    new_count += 1
                db.commit()
                summary["saved"][ticker] = new_count
                print(f"[BACKFILL-INTRADAY] {ticker}: +{new_count} new / {len(bars)} fetched")
            except Exception as e:
                db.rollback()
                summary["errors"][ticker] = str(e)
                print(f"[BACKFILL-INTRADAY] {ticker} error: {e}")
    finally:
        db.close()
    print(f"[BACKFILL-INTRADAY] done — saved={sum(summary['saved'].values())} across {len(summary['saved'])} tickers, errors={len(summary['errors'])}")


@app.post("/admin/prices/purge-nan")
def purge_nan_prices(dry_run: bool = True, db: Session = Depends(get_db), admin=Depends(require_admin)):
    """Delete rows whose close_price is NaN.

    Source of these: the live spot fetchers had no finite-check, so on
    weekends/holidays yfinance's NaN close for equities and ETFs was written
    straight into `prices` (fixed in prices._finite). NaN rows corrupt
    backtests and correlation and are why the API needs a NaN scrubber on
    JSON responses at all.

    NOTE the Postgres semantics: NaN = NaN is TRUE in Postgres (unlike IEEE
    754), so the usual `col != col` idiom detects nothing here — the test has
    to be an explicit comparison against 'NaN'::float8.

    Genuine negative prices are NOT touched: CL=F really did settle at -37.63
    on 2020-04-20.

    Dry run by default — pass ?dry_run=false to actually delete.
    """
    nan_filter = models.Price.close_price == float("nan")
    rows = db.query(
        models.Price.ticker, sa_func.count(models.Price.id)
    ).filter(nan_filter).group_by(models.Price.ticker).all()
    by_ticker = {t: n for t, n in rows}
    total = sum(by_ticker.values())

    if dry_run:
        return {"dry_run": True, "would_delete": total, "by_ticker": by_ticker,
                "hint": "re-run with ?dry_run=false to delete"}

    deleted = db.query(models.Price).filter(nan_filter).delete(synchronize_session=False)
    db.commit()
    print(f"[PRICES-PURGE] deleted {deleted} NaN close_price rows")
    return {"dry_run": False, "deleted": deleted, "by_ticker": by_ticker}


@app.post("/admin/intraday/purge-bad-rows")
def purge_bad_intraday_rows(dry_run: bool = True, db: Session = Depends(get_db), admin=Depends(require_admin)):
    """Delete DAILY bars that leaked into intraday_prices.

    A yfinance call that silently returns daily data (see
    candles.INTRADAY_BACKFILL_PERIOD) writes one row per day at 00:00 into the
    hourly table, corrupting both the 1h view and the 4h bucketing.

    Detection is CADENCE-based, not age-based. An age cutoff is wrong: Yahoo's
    60m history is symbol-dependent and reaches back further than the commonly
    quoted 730 days (equities ~2023-09, FX ~2023-11), so "older than N days"
    would delete large amounts of perfectly good hourly data — measured at
    ~86k rows when this was first written that way.

    Instead, per ticker, find the first date carrying more than one bar (where
    genuine hourly coverage starts) and delete only the single-bar-per-day
    rows before it. Nothing is lost either way: those same daily candles live
    correctly in the `prices` table, which is what /candles?interval=1d reads.

    Dry run by default — pass ?dry_run=false to actually delete.
    """
    plan, total = {}, 0
    tickers = [r[0] for r in db.query(models.IntradayPrice.ticker).distinct().all()]

    for t in tickers:
        # First date with >1 bar == start of real hourly coverage. Aggregate
        # over the grouped subquery's own column — selecting min() straight
        # off the base table here silently produces a malformed query that
        # matches nothing.
        per_day = (
            db.query(
                sa_func.date(models.IntradayPrice.ts).label("d"),
                sa_func.count(models.IntradayPrice.id).label("n"),
            )
            .filter(models.IntradayPrice.ticker == t)
            .group_by(sa_func.date(models.IntradayPrice.ts))
            .having(sa_func.count(models.IntradayPrice.id) > 1)
            .subquery()
        )
        first_multi = db.query(sa_func.min(per_day.c.d)).scalar()
        if first_multi is None:
            continue   # no hourly coverage at all — leave it alone, don't guess

        n = db.query(sa_func.count(models.IntradayPrice.id)).filter(
            models.IntradayPrice.ticker == t,
            sa_func.date(models.IntradayPrice.ts) < first_multi,
        ).scalar() or 0
        if n:
            plan[t] = {"hourly_starts": str(first_multi), "rows": n, "_cutoff": first_multi}
            total += n

    # Strip the internal date object before it hits JSON serialisation.
    public_plan = {t: {k: v for k, v in info.items() if not k.startswith("_")}
                   for t, info in plan.items()}

    if dry_run:
        return {
            "dry_run": True, "would_delete": total, "by_ticker": public_plan,
            "hint": "re-run with ?dry_run=false to delete",
        }

    deleted = 0
    for t, info in plan.items():
        deleted += db.query(models.IntradayPrice).filter(
            models.IntradayPrice.ticker == t,
            sa_func.date(models.IntradayPrice.ts) < info["_cutoff"],
        ).delete(synchronize_session=False)
    db.commit()
    print(f"[INTRADAY-PURGE] deleted {deleted} daily-cadence rows from intraday_prices")
    return {"dry_run": False, "deleted": deleted, "by_ticker": public_plan}


@app.post("/admin/intraday/backfill")
def backfill_intraday(background_tasks: BackgroundTasks, admin=Depends(require_admin)):
    all_tickers = list(TICKERS) + [t for t in BACKGROUND_TICKERS if t not in TICKERS]
    background_tasks.add_task(_backfill_intraday_all)
    return {
        "message": f"Queued intraday backfill for {len(all_tickers)} tickers — check logs for progress",
        "tickers": all_tickers,
    }


def _backfill_candles_all():
    """One-call combo of _backfill_ohlc_all + _backfill_intraday_all — the two
    one-time migration passes candlestick charts need after this feature
    deploys. Run via POST /admin/candles/backfill-all instead of hitting the
    two endpoints separately. Both halves are independently idempotent
    (OHLC reconciliation UPDATEs in place, intraday backfill skips existing
    rows), so re-running this is always safe.
    """
    _backfill_ohlc_all()
    _backfill_intraday_all()


@app.post("/admin/candles/backfill-all")
def backfill_candles_all(background_tasks: BackgroundTasks, admin=Depends(require_admin)):
    all_tickers = list(TICKERS) + [t for t in BACKGROUND_TICKERS if t not in TICKERS]
    background_tasks.add_task(_backfill_candles_all)
    return {
        "message": f"Queued OHLC reconciliation + intraday backfill for {len(all_tickers)} tickers — check logs for progress",
        "tickers": all_tickers,
    }


# Forward-fills any missing date between a ticker's earliest and latest record
# with the prior day's close (volume=0 so imputed rows are distinguishable from
# real ones).  This produces a continuous daily series — weekends and market
# holidays are filled with the most recent trading day's close.
def _forward_fill_gaps(db: Session, ticker: str) -> int:
    rows = db.query(models.Price).filter(
        models.Price.ticker == ticker
    ).order_by(models.Price.date.asc()).all()
    if len(rows) < 2:
        return 0
    inserted = 0
    prev = rows[0]
    for curr in rows[1:]:
        gap_days = (curr.date - prev.date).days
        if gap_days > 1:
            for i in range(1, gap_days):
                db.add(models.Price(
                    ticker=ticker,
                    close_price=prev.close_price,
                    open_price=prev.close_price,
                    high_price=prev.close_price,
                    low_price=prev.close_price,
                    volume=0.0,
                    date=prev.date + timedelta(days=i),
                ))
                inserted += 1
        prev = curr
    db.commit()
    return inserted


def _run_fill_gaps():
    db = SessionLocal()
    all_tickers = list(TICKERS) + [t for t in BACKGROUND_TICKERS if t not in TICKERS]
    summary = {}
    try:
        for ticker in all_tickers:
            try:
                inserted = _forward_fill_gaps(db, ticker)
                summary[ticker] = inserted
                print(f"[FILL-GAPS] {ticker}: +{inserted} forward-filled")
            except Exception as e:
                db.rollback()
                summary[ticker] = f"error: {e}"
                print(f"[FILL-GAPS] {ticker} error: {e}")
    finally:
        db.close()
    total = sum(v for v in summary.values() if isinstance(v, int))
    print(f"[FILL-GAPS] done — {total} rows inserted across {len(summary)} tickers")


@app.post("/prices/fill-gaps")
def fill_price_gaps(background_tasks: BackgroundTasks, admin=Depends(require_admin)):
    all_tickers = list(TICKERS) + [t for t in BACKGROUND_TICKERS if t not in TICKERS]
    background_tasks.add_task(_run_fill_gaps)
    return {
        "message": f"Queued gap fill for {len(all_tickers)} tickers — check logs",
        "tickers": all_tickers,
    }


@app.post("/prices/{ticker}")
def save_prices(ticker: str, db: Session = Depends(get_db), admin=Depends(require_admin)):
    prices = fetch_prices(ticker.upper())

    if not prices:
        raise HTTPException(status_code=404, detail="No price data found")

    for p in prices:
        exists = db.query(models.Price).filter(
            models.Price.ticker == p["ticker"],
            models.Price.date == p["date"]
        ).first()

        if exists:
            continue

        price = models.Price(
            ticker=p["ticker"],
            close_price=p["close_price"],
            open_price=p["open_price"],
            high_price=p["high_price"],
            low_price=p["low_price"],
            volume=p["volume"],
            date=p["date"]
        )
        db.add(price)

    db.commit()
    return {"message": f"Saved prices for {ticker}"}


@app.get("/sentiment/{ticker}", response_model=list[schemas.HeadlineResponse])
def get_sentiment(ticker: str, db: Session = Depends(get_db)):
    headlines = news_headlines(db).filter(
        models.Headline.ticker == ticker.upper()
    ).all()
    return headlines


@app.get("/prices/{ticker}", response_model=list[schemas.PriceResponse])
def get_prices(ticker: str, db: Session = Depends(get_db)):
    prices = db.query(models.Price).filter(
        models.Price.ticker == ticker.upper()
    ).all()
    return prices


@app.get("/dashboard/{ticker}")
def get_dashboard(ticker: str, days: int = 90, all: bool = False, page: int = 1, limit: int = 50, sources: str = "news", db: Session = Depends(get_db)):
    query_headlines = db.query(models.Headline).filter(
        models.Headline.ticker == ticker.upper()
    )
    query_prices = db.query(models.Price).filter(
        models.Price.ticker == ticker.upper()
    )

    if not all:
        since = datetime.utcnow() - timedelta(days=days)
        query_headlines = query_headlines.filter(models.Headline.published_at >= since)
        query_prices = query_prices.filter(models.Price.date >= since)

    # News only, whatever `sources` says.  Social posts stored before
    # 2026-11-14 (Reddit, StockTwits, and HN rows linking to X or YouTube) are
    # never shown: those platforms' terms don't allow commercial use of their
    # content.  `sources` is still accepted so older frontends and links keep
    # working.  Filtering is applied before the count so pagination stays
    # correct for the filtered set.
    query_headlines = query_headlines.filter(~social_headline_filter())

    # prices always returned in full for the chart
    prices = query_prices.order_by(models.Price.date.desc()).all()

    # headlines paginated
    total_headlines = query_headlines.count()
    headlines = query_headlines.order_by(
        models.Headline.published_at.desc()
    ).offset((page - 1) * limit).limit(limit).all()

    return {
        "ticker": ticker.upper(),
        "days": days if not all else None,
        "pagination": {
            "page": page,
            "limit": limit,
            "total": total_headlines,
            "pages": (total_headlines + limit - 1) // limit
        },
        "sentiment": [
            {
                "date": h.published_at,
                "score": h.sentiment_score,
                "label": h.sentiment_label,
                "title": h.title,
                "source": h.source,
                "source_kind": classify_source(h.source, h.source_type),
            } for h in headlines
        ],
        "prices": [
            {
                "date": p.date,
                "close_price": p.close_price,
                "open_price": p.open_price if p.open_price is not None else p.close_price,
                "high_price": p.high_price if p.high_price is not None else p.close_price,
                "low_price": p.low_price if p.low_price is not None else p.close_price,
                "volume": p.volume
            } for p in prices
        ]
    }


def _bucket_sentiment(headlines, bucket_fn):
    """Weighted-average sentiment per bucket — same convention as
    _build_daily_series (skip |score|<0.05 as noise, weight by |score|),
    just generalised to an arbitrary bucket_fn instead of hardcoding a
    calendar day, so it also covers the 1h/4h candle buckets. Returns
    {bucket_key: weighted_avg_sentiment}; a bucket with no headlines simply
    doesn't appear (caller should treat a missing key as "no data").
    """
    buckets = defaultdict(lambda: {"scores": [], "weights": []})
    for h in headlines:
        if abs(h.sentiment_score) < 0.05:
            continue
        key = bucket_fn(h.published_at)
        buckets[key]["scores"].append(h.sentiment_score)
        buckets[key]["weights"].append(abs(h.sentiment_score))

    result = {}
    for key, v in buckets.items():
        if not v["scores"]:
            continue
        w_sum = sum(v["weights"])
        result[key] = sum(s * w for s, w in zip(v["scores"], v["weights"])) / w_sum if w_sum else 0
    return result


@app.get("/candles/{ticker}")
def get_candles(ticker: str, interval: str = "1h", limit: int = 500, db: Session = Depends(get_db)):
    """OHLCV candles for the dashboard's candlestick chart.

    interval=1h / 4h read from the (bounded, ~730-day) IntradayPrice table;
    4h candles are bucketed from four consecutive 1h rows at read time since
    yfinance has no native 4h interval to fetch. interval=1d reads the daily
    Price table directly, so it carries the full 2019+ history the intraday
    table can't — falling back to close_price for any pre-migration row where
    open/high/low are still null (see models.Price docstring).

    Each candle also carries a `sentiment` field — the same weighted-average
    FinBERT score /dashboard uses, just bucketed to match the candle's own
    interval (day / hour / 4h) instead of always being daily. `null` means no
    headlines fell in that bucket, not a zero/neutral score.
    """
    ticker = ticker.upper()
    if interval not in ("1h", "4h", "1d"):
        raise HTTPException(status_code=400, detail="interval must be '1h', '4h', or '1d'")
    limit = max(1, min(limit, 2000))

    if interval == "1d":
        rows = db.query(models.Price).filter(
            models.Price.ticker == ticker
        ).order_by(models.Price.date.desc()).limit(limit).all()
        candles = [
            {
                "ts": r.date,
                "open": r.open_price if r.open_price is not None else r.close_price,
                "high": r.high_price if r.high_price is not None else r.close_price,
                "low": r.low_price if r.low_price is not None else r.close_price,
                "close": r.close_price,
                "volume": r.volume,
            }
            for r in reversed(rows)
        ]
    else:
        # 4h buckets 4 consecutive 1h rows, so fetch proportionally more raw
        # bars to end up with roughly `limit` buckets.
        raw_limit = limit if interval == "1h" else limit * 4
        rows = list(reversed(db.query(models.IntradayPrice).filter(
            models.IntradayPrice.ticker == ticker
        ).order_by(models.IntradayPrice.ts.desc()).limit(raw_limit).all()))

        if interval == "1h":
            candles = [
                {
                    "ts": r.ts,
                    "open": r.open_price,
                    "high": r.high_price,
                    "low": r.low_price,
                    "close": r.close_price,
                    "volume": r.volume,
                }
                for r in rows
            ]
        else:
            buckets = {}
            for r in rows:
                bucket_ts = r.ts.replace(hour=(r.ts.hour // 4) * 4, minute=0, second=0, microsecond=0)
                buckets.setdefault(bucket_ts, []).append(r)
            candles = []
            for bucket_ts in sorted(buckets.keys()):
                bars = buckets[bucket_ts]
                candles.append({
                    "ts": bucket_ts,
                    "open": bars[0].open_price,
                    "high": max(b.high_price for b in bars),
                    "low": min(b.low_price for b in bars),
                    "close": bars[-1].close_price,
                    "volume": sum(b.volume for b in bars),
                })
            candles = candles[-limit:]

    if candles:
        bucket_fn = {
            "1d": lambda dt: dt.replace(hour=0, minute=0, second=0, microsecond=0),
            "1h": lambda dt: dt.replace(minute=0, second=0, microsecond=0),
            "4h": lambda dt: dt.replace(hour=(dt.hour // 4) * 4, minute=0, second=0, microsecond=0),
        }[interval]
        headlines = news_headlines(db).filter(
            models.Headline.ticker == ticker,
            models.Headline.published_at >= candles[0]["ts"],
        ).all()
        sentiment_by_bucket = _bucket_sentiment(headlines, bucket_fn)
        for c in candles:
            c["sentiment"] = sentiment_by_bucket.get(bucket_fn(c["ts"]))

    return {"ticker": ticker, "interval": interval, "candles": candles}


@app.get("/stats")
def get_stats(db: Session = Depends(get_db)):
    tickers = [r[0] for r in db.query(models.Headline.ticker).distinct().all()]
    return {
        "total_headlines": db.query(models.Headline).count(),
        "total_prices": db.query(models.Price).count(),
        "tickers": tickers
    }


@app.get("/sentiment-index")
@limiter.limit("60/minute")
def sentiment_index(request: Request, response: Response, db: Session = Depends(get_db)):
    """Free, public, cross-asset sentiment index -- see sentiment_index.py for
    the methodology and why it's deliberately not a paid product. No API key:
    the whole point is that anyone (a journalist, a newsletter script, an
    embed on someone else's site) can pull it without friction.
    """
    from .sentiment_index import compute_index
    return compute_index(db)


@app.delete("/cleanup/duplicates")
def cleanup_duplicates(db: Session = Depends(get_db), admin=Depends(require_admin)):
    all_headlines = db.query(models.Headline).order_by(models.Headline.id).all()

    seen_urls = set()
    deleted = 0

    for headline in all_headlines:
        if headline.url in seen_urls:
            db.delete(headline)
            deleted += 1
        else:
            seen_urls.add(headline.url)

    db.commit()
    return {"message": f"Deleted {deleted} duplicate headlines"}


@app.delete("/cleanup/duplicate-prices")
def cleanup_duplicate_prices(db: Session = Depends(get_db), admin=Depends(require_admin)):
    all_prices = db.query(models.Price).order_by(models.Price.id).all()

    seen = set()
    deleted = 0

    for price in all_prices:
        key = (price.ticker, str(price.date))
        if key in seen:
            db.delete(price)
            deleted += 1
        else:
            seen.add(key)

    db.commit()
    return {"message": f"Deleted {deleted} duplicate prices"}


@app.get("/correlation/{ticker}")
def get_correlation(ticker: str, db: Session = Depends(get_db)):
    since = datetime.utcnow() - timedelta(days=180)

    headlines = news_headlines(db).filter(
        models.Headline.ticker == ticker.upper(),
        models.Headline.published_at >= since
    ).order_by(models.Headline.published_at).all()

    prices = db.query(models.Price).filter(
        models.Price.ticker == ticker.upper(),
        models.Price.date >= since
    ).order_by(models.Price.date).all()

    if len(headlines) < 30 or len(prices) < 30:
        return {"message": "Not enough data yet", "headlines": len(headlines), "prices": len(prices)}

    # Aggregate sentiment per day with volume + confidence weighting
    daily = defaultdict(lambda: {"scores": [], "weights": []})
    for h in headlines:
        if abs(h.sentiment_score) < 0.05:
            continue
        d = h.published_at.date()
        weight = abs(h.sentiment_score)  # confidence proxy
        daily[d]["scores"].append(h.sentiment_score)
        daily[d]["weights"].append(weight)

    daily_sentiment = {}
    daily_volume = {}
    for d, v in daily.items():
        if not v["scores"]:
            continue
        w_sum = sum(v["weights"])
        daily_sentiment[d] = sum(s * w for s, w in zip(v["scores"], v["weights"])) / w_sum if w_sum else 0
        daily_volume[d] = len(v["scores"])

    # Daily returns (next-day forward returns)
    sorted_prices = sorted(prices, key=lambda p: p.date)
    daily_return = {}
    for i in range(len(sorted_prices) - 1):
        d = sorted_prices[i].date.date()
        prev_close = sorted_prices[i].close_price
        next_close = sorted_prices[i + 1].close_price
        if prev_close and prev_close > 0:
            daily_return[d] = (next_close - prev_close) / prev_close * 100

    # Sentiment shift = today's sentiment minus 7-day rolling avg
    sorted_dates = sorted(daily_sentiment.keys())
    sentiment_shift = {}
    for i, d in enumerate(sorted_dates):
        window_start = max(0, i - 7)
        window = [daily_sentiment[sorted_dates[j]] for j in range(window_start, i)]
        if len(window) >= 3:
            sentiment_shift[d] = daily_sentiment[d] - (sum(window) / len(window))

    # Align all features against next-day returns
    common = sorted(set(sentiment_shift.keys()) & set(daily_return.keys()) & set(daily_volume.keys()))
    if len(common) < 30:
        return {"message": "Not enough overlapping data yet", "overlap_days": len(common)}

    shifts = np.array([sentiment_shift[d] for d in common])
    levels = np.array([daily_sentiment[d] for d in common])
    volumes = np.array([daily_volume[d] for d in common])
    returns = np.array([daily_return[d] for d in common])

    def safe_corr(x, y):
        if len(x) < 10 or np.std(x) == 0 or np.std(y) == 0:
            return None, None, None
        r, p = pearsonr(x, y)
        # Fisher z 95% CI
        n = len(x)
        if n < 4 or abs(r) >= 1:
            return round(r, 3), round(p, 4), None
        z = 0.5 * math.log((1 + r) / (1 - r))
        se = 1 / math.sqrt(n - 3)
        lo = math.tanh(z - 1.96 * se)
        hi = math.tanh(z + 1.96 * se)
        return round(r, 3), round(p, 4), [round(lo, 3), round(hi, 3)]

    shift_r, shift_p, shift_ci = safe_corr(shifts, returns)
    level_r, level_p, level_ci = safe_corr(levels, returns)
    volume_r, volume_p, volume_ci = safe_corr(volumes, returns)

    # Momentum baseline: yesterday's return vs today's return
    sorted_ret_dates = sorted(daily_return.keys())
    yest, today = [], []
    for i in range(1, len(sorted_ret_dates)):
        prev_d = sorted_ret_dates[i - 1]
        curr_d = sorted_ret_dates[i]
        if (curr_d - prev_d).days == 1:
            yest.append(daily_return[prev_d])
            today.append(daily_return[curr_d])
    momentum_r, momentum_p, _ = safe_corr(np.array(yest), np.array(today)) if len(yest) >= 10 else (None, None, None)

    # Headline signal = sentiment shift correlation
    primary_r = shift_r if shift_r is not None else 0
    primary_p = shift_p if shift_p is not None else 1
    primary_ci = shift_ci

    # Signal strength — classified on |r| magnitude only, no p-value gate
    if abs(primary_r) >= 0.25:
        strength = "strong"
    elif abs(primary_r) >= 0.10:
        strength = "weak"
    else:
        strength = "inconclusive"

    direction = "negative (contrarian)" if primary_r < 0 else "positive (momentum)"

    # Beats baseline?
    beats_momentum = (
        momentum_r is not None
        and primary_r is not None
        and abs(primary_r) > abs(momentum_r)
    )

    return {
        "ticker": ticker.upper(),
        "window_days": 180,
        "sample_size": len(common),
        "primary_signal": {
            "type": "sentiment_shift_vs_next_day_return",
            "correlation": primary_r,
            "p_value": primary_p,
            "ci_95": primary_ci,
            "strength": strength,
            "direction": direction,
        },
        "secondary_signals": {
            "sentiment_level_vs_next_day_return": {
                "correlation": level_r, "p_value": level_p, "ci_95": level_ci
            },
            "news_volume_vs_next_day_return": {
                "correlation": volume_r, "p_value": volume_p, "ci_95": volume_ci
            },
        },
        "baseline": {
            "momentum_autocorrelation": momentum_r,
            "momentum_p_value": momentum_p,
            "primary_beats_momentum": bool(beats_momentum) if beats_momentum is not None else None,
        },
        "interpretation": (
            f"Sentiment shifts show {'an' if strength[:1] in 'aeiou' else 'a'} "
            f"{strength} {direction} signal "
            f"(r={primary_r}, p={primary_p}, n={len(common)}). "
            f"{'Outperforms' if beats_momentum else 'Does not outperform'} momentum baseline."
        ),
    }

@app.get("/signal/{ticker}")
def get_signal(ticker: str, db: Session = Depends(get_db)):
    since = datetime.utcnow() - timedelta(days=180)
    today = datetime.utcnow().date()

    headlines = news_headlines(db).filter(
        models.Headline.ticker == ticker.upper(),
        models.Headline.published_at >= since
    ).order_by(models.Headline.published_at).all()

    if len(headlines) < 10:
        return {"message": "Not enough data yet"}

    # Build daily weighted sentiment (reuse same logic as correlation)
    daily = defaultdict(lambda: {"scores": [], "weights": []})
    for h in headlines:
        if abs(h.sentiment_score) < 0.05:
            continue
        d = h.published_at.date()
        daily[d]["scores"].append(h.sentiment_score)
        daily[d]["weights"].append(abs(h.sentiment_score))

    daily_sentiment = {}
    daily_volume = {}
    for d, v in daily.items():
        if not v["scores"]:
            continue
        w_sum = sum(v["weights"])
        daily_sentiment[d] = sum(s * w for s, w in zip(v["scores"], v["weights"])) / w_sum if w_sum else 0
        daily_volume[d] = len(v["scores"])

    sorted_dates = sorted(daily_sentiment.keys())
    if len(sorted_dates) < 8:
        return {"message": "Not enough data yet"}

    # Compute sentiment shifts for all days
    all_shifts = {}
    for i, d in enumerate(sorted_dates):
        window_start = max(0, i - 7)
        window = [daily_sentiment[sorted_dates[j]] for j in range(window_start, i)]
        if len(window) >= 3:
            all_shifts[d] = daily_sentiment[d] - (sum(window) / len(window))

    if not all_shifts:
        return {"message": "Not enough data yet"}

    # Today's values — use most recent day if today has no data yet
    most_recent = sorted_dates[-1]
    today_sentiment = daily_sentiment.get(most_recent)
    today_volume = daily_volume.get(most_recent, 0)
    today_shift = all_shifts.get(most_recent)

    if today_shift is None:
        return {"message": "Not enough data to compute today's shift"}

    # Shift percentile — where does today's shift rank historically?
    all_shift_values = sorted(all_shifts.values())
    n_shifts = len(all_shift_values)
    percentile = round(sum(1 for s in all_shift_values if s <= today_shift) / n_shifts * 100)

    # How unusual is this? Find last time shift was this large
    larger_shifts = [
        d for d, s in sorted(all_shifts.items())
        if d < most_recent and abs(s) >= abs(today_shift)
    ]
    last_similar = larger_shifts[-1] if larger_shifts else None
    days_since_similar = (most_recent - last_similar).days if last_similar else None

    # Shift magnitude label.  These describe SIZE relative to this ticker's own
    # history of daily shifts -- nothing more.  Deliberately avoid the word
    # "significant": this sentence renders directly above the correlation
    # strength verdict, which is a genuine p-value, and a reader seeing "a
    # significant shift" next to "INCONCLUSIVE" reasonably reads the two as
    # contradicting each other.  They don't -- one is about today's input, the
    # other about whether that input has ever predicted price -- but only if
    # the magnitude words stay unambiguously about magnitude.
    if percentile >= 90:
        magnitude = "extreme"
    elif percentile >= 75:
        magnitude = "large"
    elif percentile >= 50:
        magnitude = "moderate"
    else:
        magnitude = "minor"

    shift_direction = "up" if today_shift > 0 else "down"

    # Sentiment label
    sentiment_label = (
        "strongly bullish" if today_sentiment > 0.3
        else "bullish" if today_sentiment > 0.1
        else "strongly bearish" if today_sentiment < -0.3
        else "bearish" if today_sentiment < -0.1
        else "neutral"
    )

    # Plain-English summary. The dashboard displays sentiment on a 0-100
    # scale (display-only rescale — the `today`/`sentiment` fields returned
    # below stay on FinBERT's native -1..1 range for API/alert consumers),
    # so this human-readable sentence embeds the same 0-100 numbers a reader
    # sees everywhere else on the page instead of the raw -1..1 values.
    sign = "+" if today_shift > 0 else ""
    display_sentiment = round((today_sentiment + 1) * 50)
    display_shift = round(today_shift * 50)
    summary = f"{ticker.upper()} sentiment is {sentiment_label} ({display_sentiment}/100) "
    summary += f"with a {magnitude} {'upward' if shift_direction == 'up' else 'downward'} shift "
    summary += f"of {sign}{display_shift} vs the 7-day average "
    summary += f"({percentile}th percentile of all daily shifts). "
    if days_since_similar and days_since_similar > 7:
        summary += f"The last shift of this size was {days_since_similar} days ago. "
    if today_volume < 3:
        summary += f"Low confidence — only {today_volume} article{'s' if today_volume != 1 else ''} today."
    else:
        summary += f"Based on {today_volume} article{'s' if today_volume != 1 else ''}."

    return {
        "ticker": ticker.upper(),
        "date": str(most_recent),
        "today": {
            "sentiment": round(today_sentiment, 3),
            # The 0-100 number the UI shows, computed here from the
            # full-precision value. The frontend used to rescale `sentiment`
            # itself, which double-rounds: at today_sentiment ≈ 0.0496 the
            # summary said 52 while the gauge said 53, because 0.0496 -> 0.05
            # -> 52.5 -> 53. Python's banker's rounding and JS's round-half-up
            # disagree on .5 too. One computation, one number, both places.
            "sentiment_display": display_sentiment,
            "shift": round(today_shift, 3),
            "shift_display": display_shift,
            "shift_direction": shift_direction,
            "shift_percentile": percentile,
            "shift_magnitude": magnitude,
            "article_count": today_volume,
            "sentiment_label": sentiment_label,
        },
        "context": {
            "days_since_similar_shift": days_since_similar,
            "total_days_analysed": n_shifts,
        },
        "summary": summary,
    }

@app.get("/export/sentiment/{ticker}")
async def export_sentiment(ticker: str, days: int = 90, db: Session = Depends(get_db), user=Depends(require_pro)):
    days = min(days, 90)
    since = datetime.utcnow() - timedelta(days=days)
    query = news_headlines(db).filter(
        models.Headline.ticker == ticker.upper(),
        models.Headline.published_at >= since
    )
    headlines = query.order_by(models.Headline.published_at).all()

    if not headlines:
        raise HTTPException(status_code=404, detail="No data found")

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["date", "ticker", "title", "source", "sentiment_score", "sentiment_label", "url"])
    for h in headlines:
        writer.writerow([
            h.published_at.isoformat(),
            h.ticker,
            h.title,
            h.source,
            h.sentiment_score,
            h.sentiment_label,
            h.url
        ])

    output.seek(0)
    filename = f"sentimentfx_{ticker.lower()}_sentiment{'_' + str(days) + 'd' if days else '_all'}.csv"
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )


@app.get("/export/prices/{ticker}")
async def export_prices(ticker: str, days: int = 90, db: Session = Depends(get_db), user=Depends(require_pro)):
    days = min(days, 90)
    since = datetime.utcnow() - timedelta(days=days)
    query = db.query(models.Price).filter(
        models.Price.ticker == ticker.upper(),
        models.Price.date >= since
    )
    prices = query.order_by(models.Price.date).all()

    if not prices:
        raise HTTPException(status_code=404, detail="No data found")

    # Crypto is genuinely GBP (yfinance BTC-GBP etc). FX pairs are a raw
    # exchange rate, not a currency amount. Everything else (stocks, ETFs,
    # commodity futures) is stored in native USD -- prices.py never converts
    # non-crypto tickers. Mirrors brief.py's _price_currency() -- keep in sync.
    category = _category_for(ticker.upper())
    price_column = "close_price_gbp" if category == "crypto" else "close_price_rate" if category == "fx" else "close_price_usd"

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["date", "ticker", price_column, "volume"])
    for p in prices:
        writer.writerow([
            p.date.isoformat(),
            p.ticker,
            p.close_price,
            p.volume
        ])

    output.seek(0)
    filename = f"sentimentfx_{ticker.lower()}_prices{'_' + str(days) + 'd' if days else '_all'}.csv"
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )


@app.post("/waitlist")
def join_waitlist(data: schemas.WaitlistCreate, db: Session = Depends(get_db)):
    existing = db.query(models.WaitlistEmail).filter(
        models.WaitlistEmail.email == data.email
    ).first()
    if existing:
        return {"message": "Already on the waitlist!"}

    entry = models.WaitlistEmail(email=data.email)
    db.add(entry)
    db.commit()

    try:
        resend.api_key = os.getenv("RESEND_API_KEY")
        resend.Emails.send({
            "from": "SentimentFX <hello@sentimentfx.org>",
            "to": data.email,
            "subject": "You're on the SentimentFX waitlist",
            "html": """
<!DOCTYPE html>
<html>
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
</head>
<body style="margin:0;padding:0;background:#080c10;font-family:'Courier New',monospace;">
  <table width="100%" cellpadding="0" cellspacing="0" style="background:#080c10;padding:40px 20px;">
    <tr>
      <td align="center">
        <table width="560" cellpadding="0" cellspacing="0" style="max-width:560px;width:100%;">
          <tr>
            <td style="border-bottom:1px solid #21262d;padding-bottom:20px;margin-bottom:32px;">
              <span style="font-size:13px;font-weight:600;letter-spacing:0.2em;color:#f0b429;text-transform:uppercase;">
                SentimentFX
              </span>
            </td>
          </tr>
          <tr>
            <td style="padding:40px 0 32px;">
              <p style="font-size:10px;letter-spacing:0.2em;color:#f0b429;text-transform:uppercase;margin:0 0 20px;">
                - Waitlist Confirmed
              </p>
              <h1 style="font-size:28px;font-weight:600;color:#e6edf3;margin:0 0 16px;line-height:1.2;letter-spacing:-0.01em;">
                You're on the list.
              </h1>
              <p style="font-size:14px;color:#7d8590;margin:0 0 32px;line-height:1.7;">
                We'll reach out when early access opens.
              </p>
              <table cellpadding="0" cellspacing="0" style="margin-bottom:32px;">
                <tr>
                  <td style="background:#f0b429;border-radius:2px;">
                    <a href="https://app.sentimentfx.org"
                       style="display:inline-block;padding:12px 28px;font-size:11px;font-weight:600;letter-spacing:0.1em;color:#080c10;text-decoration:none;text-transform:uppercase;">
                      View Live Dashboard
                    </a>
                  </td>
                </tr>
              </table>
              <p style="font-size:12px;color:#7d8590;margin:0;line-height:1.6;">
                No spam. We'll only email you when something worth knowing happens.
              </p>
            </td>
          </tr>
          <tr>
            <td style="border-top:1px solid #21262d;padding-top:20px;">
              <p style="font-size:10px;color:#7d8590;margin:0;letter-spacing:0.05em;line-height:1.7;">
                SentimentFX - Crypto sentiment intelligence<br>
                <a href="mailto:hello@sentimentfx.org" style="color:#f0b429;text-decoration:none;">hello@sentimentfx.org</a>
              </p>
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>
            """
        })
    except Exception as e:
        print(f"Email error: {e}")

    return {"message": "You're on the list!"}


@app.get("/waitlist/count")
def waitlist_count(db: Session = Depends(get_db)):
    count = db.query(models.WaitlistEmail).count()
    return {"count": count}


def _run_hn_backfill(ticker_list: list, days: int, chunk_days: int = 14,
                     start_days_ago: int = 0):
    db = SessionLocal()
    summary = {}
    try:
        for ticker in ticker_list:
            try:
                headlines = fetch_hn_headlines(
                    ticker, days=days,
                    chunk_days=chunk_days,
                    start_days_ago=start_days_ago,
                )
                saved = 0
                for h in headlines:
                    exists = db.query(models.Headline).filter(
                        models.Headline.url == h["url"]
                    ).first()
                    if exists:
                        continue
                    t0 = time.time()
                    sentiment = analyse_sentiment(h["title"])
                    FINBERT_LATENCY.observe(time.time() - t0)
                    db.add(models.Headline(
                        ticker=h["ticker"],
                        title=h["title"],
                        source=h["source"],
                        url=h["url"],
                        sentiment_score=sentiment["score"],
                        sentiment_label=sentiment["label"],
                        published_at=h["published_at"],
                    ))
                    HEADLINES_INGESTED.labels(source="hn", ticker=h["ticker"]).inc()
                    saved += 1
                db.commit()
                summary[ticker] = saved
                print(f"[HN-BACKFILL] {ticker}: +{saved} new of {len(headlines)} fetched")
            except Exception as e:
                db.rollback()
                summary[ticker] = f"error: {e}"
                print(f"[HN-BACKFILL] {ticker} error: {e}")
    finally:
        db.close()
    total = sum(v for v in summary.values() if isinstance(v, int))
    print(f"[HN-BACKFILL] done — +{total} new headlines across {len(summary)} tickers")


@app.post("/backfill/hn")
@app.post("/backfill")   # default backfill path is now HN Algolia (GDELT was retired — see CLAUDE.md)
def backfill_hn(
    background_tasks: BackgroundTasks,
    tickers: str = "all",
    days: int = 365,
    chunk_days: int = 14,
    start_days_ago: int = 0,
    admin=Depends(require_admin),
):
    if tickers.lower() == "all":
        ticker_list = list(HN_QUERIES.keys())
    else:
        ticker_list = [t.strip().upper() for t in tickers.split(",") if t.strip()]

    unknown = [t for t in ticker_list if t not in HN_QUERIES]
    if unknown:
        raise HTTPException(status_code=404, detail=f"Unknown tickers: {','.join(unknown)}")

    chunk_days     = max(1, min(chunk_days, 90))
    start_days_ago = max(0, min(start_days_ago, 3650))   # 10y back, plenty
    days           = max(1, min(days, 3650))
    background_tasks.add_task(
        _run_hn_backfill, ticker_list, days, chunk_days, start_days_ago,
    )
    range_label = (
        f"{start_days_ago}d–{start_days_ago + days}d ago"
        if start_days_ago else f"last {days} days"
    )
    return {
        "message": f"HN backfill queued for {len(ticker_list)} ticker(s) over {range_label} "
                   f"({chunk_days}d chunks) — check Railway logs for progress",
        "tickers": ticker_list,
        "days": days,
        "start_days_ago": start_days_ago,
        "chunk_days": chunk_days,
    }


@app.post("/admin/trend-signal/send")
def admin_trend_signal_send(secret: str = None, db: Session = Depends(get_db)):
    """Manual trigger for the personal monthly trend signal (trend_signal.py)
    — for testing the scheduler job without waiting for day 2 of the month.
    Same idempotency as the scheduled run: a second call in the same month
    is a no-op (TrendSignalLog already has that month's rows).
    """
    if not os.getenv("ADMIN_SECRET") or secret != os.getenv("ADMIN_SECRET"):
        raise HTTPException(status_code=401, detail="Unauthorized")
    send_trend_signal_email(db)
    return {"message": "trend signal run triggered — check logs / TrendSignalLog for results"}


@app.post("/dataset/enquiry")
@limiter.limit("5/minute")
def dataset_enquiry(request: Request, response: Response, payload: dict, db: Session = Depends(get_db)):
    """Public: register interest in a bulk dataset licence.

    Deliberately a lead form, not a checkout. The corpus sells at a price worth
    a conversation, terms vary by use (redistribution vs internal research vs
    model training), and there's no sane self-serve SKU for "the archive".
    Every other product here is self-serve; this one is the exception on
    purpose.
    """
    email = (payload.get("email") or "").strip().lower()
    if not email or not _EMAIL_RE.match(email):
        raise HTTPException(status_code=400, detail="A valid email address is required.")

    enquiry = models.DatasetEnquiry(
        email=email,
        name=(payload.get("name") or "").strip()[:200] or None,
        organisation=(payload.get("organisation") or "").strip()[:200] or None,
        use_case=(payload.get("use_case") or "").strip()[:2000] or None,
        volume=(payload.get("volume") or "").strip()[:100] or None,
    )
    db.add(enquiry)
    db.commit()

    # Notify, best-effort. A delivery failure must not lose the lead — it's
    # already committed above, and /admin/dataset/enquiries can read it back.
    try:
        resend.api_key = os.getenv("RESEND_API_KEY")
        resend.Emails.send({
            "from": "SentimentFX <hello@sentimentfx.org>",
            "to": os.getenv("DATASET_ENQUIRY_EMAIL", "hello@sentimentfx.org"),
            "subject": f"Dataset enquiry — {enquiry.organisation or email}",
            "html": (f"<p><strong>{enquiry.name or '(no name)'}</strong> "
                     f"&lt;{email}&gt;<br>Org: {enquiry.organisation or '—'}<br>"
                     f"Volume: {enquiry.volume or '—'}</p>"
                     f"<p>{(enquiry.use_case or '(no use case given)')}</p>"),
        })
    except Exception as e:
        print(f"[DATASET] enquiry email failed (lead still saved): {e}")

    return {"message": "Thanks — we'll be in touch about dataset access."}


@app.get("/admin/dataset/enquiries")
def admin_dataset_enquiries(secret: str = None, db: Session = Depends(get_db)):
    if not os.getenv("ADMIN_SECRET") or secret != os.getenv("ADMIN_SECRET"):
        raise HTTPException(status_code=401, detail="Unauthorized")
    rows = db.query(models.DatasetEnquiry).order_by(models.DatasetEnquiry.created_at.desc()).limit(200).all()
    return {"enquiries": [
        {"id": r.id, "email": r.email, "name": r.name, "organisation": r.organisation,
         "use_case": r.use_case, "volume": r.volume, "contacted": r.contacted,
         "created_at": r.created_at.isoformat() + "Z"}
        for r in rows
    ]}


@app.get("/admin/dataset/export")
def admin_dataset_export(
    secret: str = None,
    table: str = Query("headlines", pattern="^(headlines|prices)$"),
    fmt: str = Query("csv", pattern="^(csv|jsonl)$"),
    ticker: str = None,
    start: str = None,
    end: str = None,
    include_body: bool = False,
    sources: str = Query("news", pattern="^news$"),
    db: Session = Depends(get_db),
):
    """Bulk export — the actual deliverable handed to a licensee.

    Streams row-by-row with a server-side cursor: the corpus is six figures of
    rows and materialising it would sit on Railway's memory ceiling. `body` is
    opt-in because full article text dwarfs everything else in the payload and
    most buyers want the scored headline, not the prose.

    Headlines export news only.  `sources=social` was withdrawn on 2026-11-14:
    Reddit's terms don't allow its content to be sold without a licence, and
    StockTwits and X have similar terms, so social posts never go to a
    licensee.  The parameter stays (news only) so existing export URLs work.
    """
    if not os.getenv("ADMIN_SECRET") or secret != os.getenv("ADMIN_SECRET"):
        raise HTTPException(status_code=401, detail="Unauthorized")

    if table == "headlines":
        cols = ["id", "ticker", "title", "source", "url", "sentiment_score",
                "sentiment_label", "published_at", "created_at"]
        if include_body:
            cols.append("body")
        q = filter_sources(db.query(models.Headline), sources)
        if ticker:
            q = q.filter(models.Headline.ticker == ticker.upper())
        if start:
            q = q.filter(models.Headline.published_at >= datetime.fromisoformat(start))
        if end:
            q = q.filter(models.Headline.published_at <= datetime.fromisoformat(end))
        q = q.order_by(models.Headline.published_at)
    else:
        cols = ["id", "ticker", "close_price", "open_price", "high_price",
                "low_price", "volume", "date"]
        q = db.query(models.Price)
        if ticker:
            q = q.filter(models.Price.ticker == ticker.upper())
        if start:
            q = q.filter(models.Price.date >= datetime.fromisoformat(start))
        if end:
            q = q.filter(models.Price.date <= datetime.fromisoformat(end))
        q = q.order_by(models.Price.date)

    def rows():
        if fmt == "csv":
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(cols)
            yield buf.getvalue()
            for obj in q.yield_per(1000):
                buf.seek(0); buf.truncate(0)
                writer.writerow([getattr(obj, c) for c in cols])
                yield buf.getvalue()
        else:
            for obj in q.yield_per(1000):
                out = {}
                for c in cols:
                    v = getattr(obj, c)
                    out[c] = v.isoformat() if isinstance(v, datetime) else v
                yield json.dumps(out, default=str) + "\n"

    stamp = datetime.utcnow().strftime("%Y%m%d")
    ext = "csv" if fmt == "csv" else "jsonl"
    return StreamingResponse(
        rows(),
        media_type="text/csv" if fmt == "csv" else "application/x-ndjson",
        headers={"Content-Disposition":
                 f'attachment; filename="sentimentfx-{table}-{stamp}.{ext}"'},
    )


@app.post("/admin/headlines/relabel-yahoo")
def admin_relabel_yahoo(apply: bool = False, db: Session = Depends(get_db),
                        admin=Depends(require_admin)):
    """Give rows from Yahoo's per-ticker feeds the publisher their link names.

    Until 2026-12 fetch_background_headlines stored the feed title ("Yahoo!
    Finance: NVDA News") as every item's source, though about half the items
    link to the site that wrote them.  This rewrites those rows the way the
    fetcher now writes new ones: source from publisher_from_url(url) and
    source_type "yahoo_rss".  It matches only the feed-title form, so GNews
    rows whose publisher really is "Yahoo Finance" and the HN backfill's
    domains are left alone, and a second run finds nothing left to change.

    DRY RUN BY DEFAULT: returns the count per new source; apply=true writes,
    committing every 1,000 rows, so an interrupted run can simply be re-run.
    """
    rows = (db.query(models.Headline.id, models.Headline.url)
            .filter(models.Headline.source.like("Yahoo! Finance:%"))
            .all())
    by_source = defaultdict(list)
    for row_id, url in rows:
        by_source[publisher_from_url(url)].append(row_id)
    ranked = sorted(by_source.items(), key=lambda kv: -len(kv[1]))
    result = {
        "dry_run": not apply,
        "rows": len(rows),
        "publishers": len(by_source),
        "top_sources": {source: len(ids) for source, ids in ranked[:40]},
        "rows_in_other_sources": sum(len(ids) for _, ids in ranked[40:]),
    }
    if not apply:
        result["hint"] = "re-run with apply=true to write"
        return result

    updated = 0
    for source, ids in ranked:
        for i in range(0, len(ids), 1000):
            updated += (db.query(models.Headline)
                        .filter(models.Headline.id.in_(ids[i:i + 1000]))
                        .update({"source": source, "source_type": YAHOO_SOURCE_TYPE},
                                synchronize_session=False))
            db.commit()
    print(f"[RELABEL-YAHOO] {updated} rows relabelled across {len(by_source)} sources")
    result["updated"] = updated
    return result


# REMOVED: POST /admin/billing/backfill-metered
#
# It attached the £0.01/call metered price to paid customers who lacked it.
# Per-call overage is gone -- every plan hard-stops at its allowance and more
# capacity is granted on request -- so there is nothing left to attach.


@app.post("/admin/billing/reconcile-plans")
def admin_reconcile_plans(secret: str = None, apply: bool = False, db: Session = Depends(get_db)):
    """Find keys whose paid allowance doesn't match a live Stripe plan, and
    (with apply=true) set them to the plan that is live -- usually free.

    One-off repair for cancellations before the subscription-end fix: the
    webhook used to leave the key alone, so those keys still serve 15,000 /
    200,000 calls a month.  Uses the webhook's own rules (_live_plan_tier across
    every Stripe customer tied to the key, then _apply_tier_to_keys), so this
    can't disagree with what future cancellations do.

    DRY RUN BY DEFAULT.  Guards against downgrading someone who is entitled:
      * a Stripe or Supabase lookup error skips the key (under `errors`);
      * no live Stripe plan but a Supabase tier of pro/data means the account
        was set by hand (comped), not cancelled -- reported under
        `left_alone_supabase_paid`, never changed.
    Where Stripe shows a live plan the dashboard tier disagrees with (the old
    webhook set `free` whenever ANY subscription ended), apply also corrects
    the Supabase tier.

    Must run where the LIVE Stripe key is (Railway): the local .env key is
    test-mode and sees none of production's subscriptions.
    """
    if not os.getenv("ADMIN_SECRET") or secret != os.getenv("ADMIN_SECRET"):
        raise HTTPException(status_code=401, detail="Unauthorized")

    from supabase import create_client
    sb = create_client(os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_SERVICE_KEY"))

    keys = db.query(models.APIKey).filter(
        models.APIKey.monthly_allowance > 0,
        models.APIKey.unlimited == False,  # noqa: E712
        models.APIKey.active == True,  # noqa: E712
    ).all()

    changes, left_alone, errors, matching = [], [], [], 0
    for key in keys:
        email = (key.email or "").strip().lower()
        try:
            customer_ids = {key.stripe_customer_id} - {None}
            if email:
                customer_ids |= {_sget(c, "id") for c in
                                 stripe.Customer.list(email=email, limit=100).auto_paging_iter()}
            tier = _live_plan_tier(customer_ids)
            target = _allowance_for_tier(tier)
            if target == (key.monthly_allowance or 0):
                matching += 1
                continue
            rows = sb.table("profiles").select("tier").eq("email", email).execute().data if email else []
            dashboard_tier = (rows[0].get("tier") if rows else None) or "free"
        except Exception as e:
            errors.append({"key_prefix": key.key_prefix, "email": key.email, "error": str(e)[:200]})
            continue

        row = {"key_prefix": key.key_prefix, "email": key.email,
               "allowance": key.monthly_allowance, "live_stripe_plan": tier or "none",
               "dashboard_tier": dashboard_tier, "new_allowance": target}
        if target == 0 and dashboard_tier in ("pro", "data"):
            left_alone.append(row)
            continue
        if apply:
            _apply_tier_to_keys([key], tier)
            if tier and dashboard_tier != tier and email:
                try:
                    sb.table("profiles").update({"tier": tier}).eq("email", email).execute()
                    row["dashboard_tier_set_to"] = tier
                except Exception as e:
                    row["dashboard_tier_error"] = str(e)[:200]
        changes.append(row)

    if apply:
        db.commit()
    return {
        "mode": "APPLIED" if apply else "dry-run (pass apply=true to change these keys)",
        "paid_keys_checked": len(keys),
        "already_matching": matching,
        "changes": changes,
        "left_alone_supabase_paid": left_alone,
        "errors": errors,
    }


@app.post("/api/keys/request-more")
@limiter.limit("5/minute")
def request_more_calls(request: Request, response: Response, payload: dict,
                       db: Session = Depends(get_db)):
    """Public: ask for a higher API allowance.

    Replaces per-call overage.  A lead, not a purchase: an admin reviews it and
    grants `extra_calls` with POST /admin/keys/grant.  Same shape as the dataset
    enquiry -- the lead is committed before the notification is attempted, so a
    Resend failure can't lose it.

    The reply is identical whether or not a key exists for the address, so the
    form can't be used to discover which emails hold keys.
    """
    email = (payload.get("email") or "").strip().lower()
    if not email or not _EMAIL_RE.match(email):
        raise HTTPException(status_code=400, detail="A valid email address is required.")
    try:
        calls_wanted = int(payload.get("calls_wanted") or 0) or None
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="calls_wanted must be a whole number.")
    if calls_wanted is not None and not (0 < calls_wanted <= 100_000_000):
        raise HTTPException(status_code=400, detail="calls_wanted must be between 1 and 100,000,000.")

    key = db.query(models.APIKey).filter(sa_func.lower(models.APIKey.email) == email).first()
    req = models.AllowanceRequest(
        email=email,
        key_prefix=key.key_prefix if key else None,
        calls_wanted=calls_wanted,
        use_case=(payload.get("use_case") or "").strip()[:2000] or None,
    )
    db.add(req)
    db.commit()

    try:
        if key:
            limit, used, _ = _quota_snapshot(key)
            standing = (f"Key {key.key_prefix} &middot; plan "
                        f"{'paid' if _is_paid_plan(key) else 'free'} &middot; "
                        f"{used:,} of {limit if limit is None else f'{limit:,}'} used")
        else:
            standing = "No key under this email yet."
        resend.api_key = os.getenv("RESEND_API_KEY")
        resend.Emails.send({
            "from": "SentimentFX <hello@sentimentfx.org>",
            # Same inbox as dataset enquiries.
            "to": os.getenv("DATASET_ENQUIRY_EMAIL", "hello@sentimentfx.org"),
            "subject": f"API allowance request — {email}",
            "html": (f"<p>&lt;{email}&gt; wants "
                     f"{f'{calls_wanted:,}' if calls_wanted else '(unspecified)'} calls/period.<br>"
                     f"{standing}</p>"
                     f"<p>{html.escape(req.use_case or '(no use case given)')}</p>"
                     f"<p>Request #{req.id}. Grant with POST /admin/keys/grant"
                     f"?email=...&amp;extra_calls=N&amp;request_id={req.id}</p>"),
        })
    except Exception as e:
        print(f"[REQUEST-MORE] notification failed (request still saved): {e}")

    return {"message": f"Thanks — we'll reply to {email} about a higher allowance."}


@app.get("/admin/keys/requests")
def admin_allowance_requests(secret: str = None, db: Session = Depends(get_db)):
    if not os.getenv("ADMIN_SECRET") or secret != os.getenv("ADMIN_SECRET"):
        raise HTTPException(status_code=401, detail="Unauthorized")
    rows = (db.query(models.AllowanceRequest)
            .order_by(models.AllowanceRequest.created_at.desc()).limit(200).all())
    return {"requests": [
        {"id": r.id, "email": r.email, "key_prefix": r.key_prefix,
         "calls_wanted": r.calls_wanted, "use_case": r.use_case,
         "granted_calls": r.granted_calls, "created_at": r.created_at.isoformat() + "Z"}
        for r in rows
    ]}


@app.post("/admin/keys/grant")
def admin_grant_calls(secret: str = None, email: str = None, extra_calls: int = None,
                      request_id: int = None, db: Session = Depends(get_db)):
    """Set a key's `extra_calls`: added to its allowance every period.

    Absolute, not additive, so re-running it is harmless; `extra_calls=0`
    withdraws a grant.  It counts per 30-day window on a free key and per month
    on a paid one, and the tier sync in /api/keys/me never touches it.
    `request_id` marks the matching request as granted.
    """
    if not os.getenv("ADMIN_SECRET") or secret != os.getenv("ADMIN_SECRET"):
        raise HTTPException(status_code=401, detail="Unauthorized")
    if not email or extra_calls is None or extra_calls < 0:
        raise HTTPException(status_code=400, detail="email and a non-negative extra_calls are required")
    key = db.query(models.APIKey).filter(
        sa_func.lower(models.APIKey.email) == email.strip().lower()).first()
    if not key:
        raise HTTPException(status_code=404, detail="No key for that email")
    key.extra_calls = extra_calls
    if request_id is not None:
        req = db.query(models.AllowanceRequest).filter(models.AllowanceRequest.id == request_id).first()
        if req:
            req.granted_calls = extra_calls
    db.commit()
    limit, used, remaining = _quota_snapshot(key)
    return {"email": key.email, "key_prefix": key.key_prefix, "extra_calls": key.extra_calls,
            "included_allowance": limit, "used": used, "remaining": remaining}


@app.get("/admin/funding-status")
def admin_funding_status(secret: str = None, db: Session = Depends(get_db)):
    """Current annualised funding + recent readings. Personal-use monitor
    (funding_monitor.py) — token-gated, not part of the public API.
    """
    if not os.getenv("ADMIN_SECRET") or secret != os.getenv("ADMIN_SECRET"):
        raise HTTPException(status_code=401, detail="Unauthorized")
    from .funding_monitor import current_annualised_funding, THRESHOLD
    live = current_annualised_funding()
    recent = db.query(models.FundingReading).order_by(
        models.FundingReading.ts.desc()
    ).limit(30).all()
    return {
        "live": {"ew_annualised": live["ew"], "per_symbol": live["per_symbol"]},
        "threshold": THRESHOLD,
        "in_season": (live["ew"] or 0) > THRESHOLD,
        "recent": [
            {"ts": r.ts.isoformat() + "Z", "ew_annualised": r.ew_annualised,
             "above_threshold": r.above_threshold, "alerted": r.alerted}
            for r in recent
        ],
    }


@app.get("/admin/trend-signal/history")
def admin_trend_signal_history(secret: str = None, months: int = 12, db: Session = Depends(get_db)):
    """Read back the forward-test log — what the strategy said each month,
    logged before the outcome was known. Token-gated, personal-use only.
    """
    if not os.getenv("ADMIN_SECRET") or secret != os.getenv("ADMIN_SECRET"):
        raise HTTPException(status_code=401, detail="Unauthorized")
    rows = db.query(models.TrendSignalLog).order_by(
        models.TrendSignalLog.month.desc(), models.TrendSignalLog.ticker
    ).limit(months * 26).all()
    return {
        "rows": [
            {
                "month": r.month.date().isoformat(), "ticker": r.ticker, "category": r.category,
                "signal": r.signal, "position": r.position, "price": r.price, "vol_ann": r.vol_ann,
            }
            for r in rows
        ]
    }


@app.get("/admin/coverage")
def admin_coverage(secret: str = None, db: Session = Depends(get_db)):
    """Per-ticker oldest/newest headline + count.  Used to decide what gap to
    backfill: if BTC's oldest is 180 days ago, run /backfill with
    start_days_ago=180 to extend backward without re-fetching what's covered.
    Token-gated via the existing ADMIN_SECRET so it stays out of the public API.
    """
    if not os.getenv("ADMIN_SECRET") or secret != os.getenv("ADMIN_SECRET"):
        raise HTTPException(status_code=401, detail="Unauthorized")
    from sqlalchemy import func as _f
    rows = db.query(
        models.Headline.ticker,
        _f.count(models.Headline.id).label("count"),
        _f.min(models.Headline.published_at).label("oldest"),
        _f.max(models.Headline.published_at).label("newest"),
    ).group_by(models.Headline.ticker).all()
    now = datetime.utcnow()
    out = {}
    for ticker, count, oldest, newest in rows:
        oldest_days_ago = (now - oldest).days if oldest else None
        newest_days_ago = (now - newest).days if newest else None
        out[ticker] = {
            "count": count,
            "oldest": oldest.isoformat() + "Z" if oldest else None,
            "newest": newest.isoformat() + "Z" if newest else None,
            "oldest_days_ago": oldest_days_ago,
            "newest_days_ago": newest_days_ago,
        }
    return {"computed_at": now.isoformat() + "Z", "tickers": out}


@app.post("/alerts")
async def create_alert(request: Request, db: Session = Depends(get_db), user=Depends(require_pro)):
    body = await request.json()
    ticker = body.get("ticker", "").upper()
    threshold = float(body.get("threshold", 0.3))
    direction = body.get("direction", "above")

    if ticker not in TICKERS:
        raise HTTPException(status_code=400, detail="Unknown ticker")
    if direction not in ("above", "below"):
        raise HTTPException(status_code=400, detail="Direction must be 'above' or 'below'")

    alert = models.Alert(
        user_id=user.id,
        email=user.email,
        ticker=ticker,
        threshold=threshold,
        direction=direction,
        active=True
    )
    db.add(alert)
    db.commit()
    return {"message": f"Alert created for {ticker}"}


@app.get("/alerts")
def get_alerts(db: Session = Depends(get_db), user=Depends(require_pro)):
    alerts = db.query(models.Alert).filter(models.Alert.user_id == user.id).all()
    return alerts


@app.delete("/alerts/{alert_id}")
def delete_alert(alert_id: int, db: Session = Depends(get_db), user=Depends(require_pro)):
    alert = db.query(models.Alert).filter(
        models.Alert.id == alert_id,
        models.Alert.user_id == user.id
    ).first()
    if not alert:
        raise HTTPException(status_code=404, detail="Alert not found")
    db.delete(alert)
    db.commit()
    return {"message": "Alert deleted"}


@app.get("/alerts/preview/{ticker}")
def preview_trade_card(
    ticker: str,
    format: str = "json",
    db: Session = Depends(get_db),
    user=Depends(require_pro),
):
    """Render the trade-card that WOULD be sent if an alert fired right now.

    Used by the dashboard's alert-setup UI ("what will this alert look like?")
    and by any user who wants to inspect a ticker's current actionable signal
    without configuring a real alert.  Pro-only because the card is the
    main value-add of the Pro tier — exposing it free would undercut alerts.

    `format=html` returns the rendered email body for a faithful preview;
    default JSON returns the underlying card so the frontend can render
    a native UI on top of the same data.
    """
    if ticker.upper() not in TICKERS and ticker.upper() not in BACKGROUND_TICKERS:
        raise HTTPException(status_code=404, detail="Unknown ticker")
    card = build_trade_card(db, ticker)
    if format == "html":
        return Response(format_trade_card_html(card), media_type="text/html")
    if format == "text":
        return Response(format_trade_card_text(card), media_type="text/plain")
    return card


@app.post("/create-checkout-session")
def create_checkout_session(price_id: str, email: str = None, db: Session = Depends(get_db)):
    """Start a Stripe Checkout session.

    `email` is optional but matters a lot when it's available.  The Data tier is
    an API product, and an API key is keyed on the email the developer typed
    into the portal — which is a completely separate free-text field from the
    one they type into Stripe Checkout.  When the caller knows which email the
    key belongs to (the portal does), we pass it through two ways:

      * `customer_email` prefills Checkout, so the buyer is nudged to pay with
        the address their key is already under.
      * `metadata.sfx_email` records the address we intend to credit, so the
        webhook can act on our value rather than trusting whatever the buyer
        ended up typing into Stripe's form.

    Callers that don't know (the landing page, where nobody has identified
    themselves yet) omit it; the webhook then falls back to the Checkout email
    and mints a key for it.
    """
    tier = _tier_for_price(price_id)

    email = (email or "").strip().lower() or None
    if email and not _EMAIL_RE.match(email):
        raise HTTPException(status_code=400, detail="That doesn't look like a valid email address.")

    # Data is bought for the API, so land the buyer on the developer portal;
    # everything else is a dashboard product.
    success_url = ("https://developers.sentimentfx.org?purchased=data"
                   if tier == "data" else
                   "https://app.sentimentfx.org?success=true")
    cancel_url = ("https://developers.sentimentfx.org?cancelled=true"
                  if tier == "data" else
                  "https://app.sentimentfx.org?cancelled=true")

    try:
        params = {
            "payment_method_types": ["card"],
            "line_items": [{"price": price_id, "quantity": 1}],
            "mode": "subscription",
            "allow_promotion_codes": True,
            "metadata": {"tier": tier, "sfx_email": email or ""},
            "success_url": success_url,
            "cancel_url": cancel_url,
        }
        if email:
            params["customer_email"] = email
        session = stripe.checkout.Session.create(**params)
        return {"url": session.url}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/prices/stripe")
def get_stripe_prices():
    prices = stripe.Price.list(active=True, expand=["data.product"])
    return {"prices": [
        {
            "id": p.id,
            "nickname": p.nickname,
            "unit_amount": p.unit_amount,
            "currency": p.currency,
            "interval": p.recurring.interval if p.recurring else None,
            "product_name": p.product.name if p.product else None,
        }
        for p in prices.data
    ]}


@app.post("/webhook")
async def stripe_webhook(request: Request):
    payload = await request.body()
    sig_header = request.headers.get("stripe-signature")
    webhook_secret = os.getenv("STRIPE_WEBHOOK_SECRET")

    try:
        event = stripe.Webhook.construct_event(payload, sig_header, webhook_secret)
    except stripe.error.SignatureVerificationError:
        raise HTTPException(status_code=400, detail="Invalid signature")

    from supabase import create_client
    supabase_client = create_client(
        os.getenv("SUPABASE_URL"),
        os.getenv("SUPABASE_SERVICE_KEY")
    )

    if event["type"] == "checkout.session.completed":
        session = event["data"]["object"]
        metadata = _sget(session, "metadata") or {}
        tier = _sget(metadata, "tier", "pro") or "pro"

        # Which address gets credited.  Prefer the one WE put on the session
        # (the portal knows which key the buyer already owns); fall back to
        # whatever they typed into Stripe.  Normalise, because the API key
        # table stores lowercase and Stripe echoes back the raw input — an
        # exact-match lookup here used to silently no-op on any case
        # difference, leaving a paying customer on the free tier.
        customer_email = (_sget(metadata, "sfx_email")
                          or _sget(_sget(session, "customer_details"), "email")
                          or "").strip().lower()

        if customer_email:
            # Stays .eq, deliberately: PostgREST's ilike treats _ and % as
            # wildcards, and underscores are ordinary in email addresses, so
            # first_last@acme.io would also match firstXlast@acme.io and set a
            # stranger's tier.  Supabase Auth already lowercases the addresses
            # it stores, and customer_email is lowercased above, so an exact
            # match is both correct and safe here.
            supabase_client.table("profiles").update({"tier": tier}).eq("email", customer_email).execute()
            # Brief tier intentionally gets zero API allowance — it's a
            # content product, not a data product.  Pro/Data get allowances.
            allowance = _allowance_for_tier(tier)
            webhook_db = SessionLocal()
            try:
                api_key = webhook_db.query(models.APIKey).filter(
                    sa_func.lower(models.APIKey.email) == customer_email
                ).first()
                if api_key:
                    api_key.monthly_allowance = allowance
                    # A key created through the free portal path may have no
                    # customer id yet.  Point it at the customer that holds the
                    # paid subscription, but never clobber an existing id.
                    if not api_key.stripe_customer_id and _sget(session, "customer"):
                        api_key.stripe_customer_id = session["customer"]
                    webhook_db.commit()
                elif allowance > 0:
                    # Nobody had a key under this address.  Before this branch
                    # existed the purchase completed and the buyer got nothing:
                    # the Data tier is bought FOR the API, and the only way to
                    # obtain a key afterwards was to guess that you had to go
                    # create a dashboard account under the same email.  Mint it
                    # here and email it, so paying is sufficient.
                    new_key = _make_key()
                    api_key = models.APIKey(
                        key_hash=_hash_key(new_key),
                        key_prefix=new_key[:12],
                        email=customer_email,
                        stripe_customer_id=_sget(session, "customer"),
                        monthly_allowance=allowance,
                        free_calls=0,
                    )
                    webhook_db.add(api_key)
                    webhook_db.commit()
                    _email_new_api_key(customer_email, new_key, tier, allowance)
            finally:
                webhook_db.close()
        refresh_subscription_gauge()

    elif event["type"] == "customer.subscription.deleted":
        # Fires when a subscription actually ends (cancel-at-period-end fires
        # at period end), but ALSO when a secondary one ends -- e.g. the
        # separate metered subscription annual buyers were given.  So the new
        # tier is derived from what is still live, not assumed to be free:
        # this used to set every such customer to free, and never touched
        # their API key at all, so a cancelled Pro/Data key kept its paid
        # allowance indefinitely.  Derived state is idempotent, so a Stripe
        # retry (any non-2xx, including a Stripe API error raised here) is safe.
        subscription = event["data"]["object"]
        customer_id = _sget(subscription, "customer")
        customer = stripe.Customer.retrieve(customer_id)
        customer_email = (_sget(customer, "email") or "").strip().lower()

        webhook_db = SessionLocal()
        try:
            match = models.APIKey.stripe_customer_id == customer_id
            if customer_email:
                match = sa_or(match, sa_func.lower(models.APIKey.email) == customer_email)
            keys = webhook_db.query(models.APIKey).filter(match).all()

            customer_ids = {customer_id} | {k.stripe_customer_id for k in keys if k.stripe_customer_id}
            if customer_email:
                customer_ids |= {_sget(c, "id") for c in
                                 stripe.Customer.list(email=customer_email, limit=100).auto_paging_iter()}
            tier = _live_plan_tier(customer_ids)

            if customer_email:
                # .eq, not ilike -- see the checkout branch above.
                supabase_client.table("profiles").update({"tier": tier or "free"}).eq("email", customer_email).execute()
            changed = _apply_tier_to_keys(keys, tier)
            webhook_db.commit()
            print(f"[WEBHOOK] subscription {_sget(subscription, 'id')} ended for "
                  f"{customer_email or customer_id}: now {tier or 'free'}; "
                  f"keys {'; '.join(changed) or 'unchanged'}")
        finally:
            webhook_db.close()
        refresh_subscription_gauge()

    elif event["type"] == "invoice.payment_failed":
        invoice = event["data"]["object"]
        customer_email = _sget(invoice, "customer_email")
        if customer_email:
            try:
                    resend.api_key = os.getenv("RESEND_API_KEY")
                    resend.Emails.send({
                        "from": "SentimentFX <hello@sentimentfx.org>",
                        "to": customer_email,
                        "subject": "SentimentFX – Payment failed",
                        "html": """
    <!DOCTYPE html>
    <html>
    <body style="margin:0;padding:0;background:#080c10;font-family:'Courier New',monospace;">
    <table width="100%" cellpadding="0" cellspacing="0" style="background:#080c10;padding:40px 20px;">
        <tr>
        <td align="center">
            <table width="560" cellpadding="0" cellspacing="0" style="max-width:560px;width:100%;">
            <tr>
                <td style="border-bottom:1px solid #21262d;padding-bottom:20px;">
                <span style="font-size:13px;font-weight:600;letter-spacing:0.2em;color:#f0b429;text-transform:uppercase;">SentimentFX</span>
                </td>
            </tr>
            <tr>
                <td style="padding:40px 0 32px;">
                <p style="font-size:10px;letter-spacing:0.2em;color:#f0b429;text-transform:uppercase;margin:0 0 20px;">— Payment Failed</p>
                <h1 style="font-size:28px;font-weight:600;color:#e6edf3;margin:0 0 16px;line-height:1.2;">We couldn't process your payment</h1>
                <p style="font-size:14px;color:#7d8590;margin:0 0 24px;line-height:1.7;">
                    Your SentimentFX Pro subscription payment failed. Please update your payment details to keep access to Pro features.
                </p>
                <p style="font-size:13px;color:#7d8590;margin:0 0 32px;line-height:1.7;">
                    If this was a mistake or your card has been updated, you can retry from your billing portal.
                </p>
                <table cellpadding="0" cellspacing="0" style="margin-bottom:32px;">
                    <tr>
                    <td style="background:#f0b429;border-radius:2px;">
                        <a href="https://app.sentimentfx.org" style="display:inline-block;padding:12px 28px;font-size:11px;font-weight:600;letter-spacing:0.1em;color:#080c10;text-decoration:none;text-transform:uppercase;">
                        Update Payment →
                        </a>
                    </td>
                    </tr>
                </table>
                </td>
            </tr>
            <tr>
                <td style="border-top:1px solid #21262d;padding-top:20px;">
                <p style="font-size:10px;color:#7d8590;margin:0;letter-spacing:0.05em;line-height:1.7;">
                    SentimentFX · Crypto sentiment intelligence<br>
                    <a href="mailto:hello@sentimentfx.org" style="color:#f0b429;text-decoration:none;">hello@sentimentfx.org</a>
                </p>
                </td>
            </tr>
            </table>
        </td>
        </tr>
    </table>
    </body>
    </html>
                """
            })
            except Exception as e:
                print(f"Payment failed email error: {e}")
        
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# API key management
# ---------------------------------------------------------------------------

# Deliberately loose: the point is to reject obvious junk and typos before we
# create a Stripe customer, not to adjudicate RFC 5322.
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s.]+(\.[^@\s.]+)+$")


async def _valid_signup_email(request: Request) -> str:
    """Parse and validate the signup email, normalised to lowercase.

    Deliberately a dependency rather than inline in the handler.  FastAPI
    resolves dependencies BEFORE invoking the endpoint function, and the
    slowapi decorator wraps that function -- so rejecting a malformed address
    here costs the caller nothing from their hourly quota.  Inline, five
    fat-fingered attempts would lock someone out for an hour before they ever
    got a valid request through, which is a miserable way to meet an API.
    Only requests that could actually create a Stripe customer are counted.
    """
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Expected a JSON body.")

    email = (body.get("email") or "").strip().lower()
    if not email:
        raise HTTPException(status_code=400, detail="Email required")
    if len(email) > 254 or not _EMAIL_RE.match(email):
        raise HTTPException(status_code=400, detail="That doesn't look like a valid email address.")
    return email


@app.post("/api/keys/generate")
@limiter.limit("5/hour")
async def generate_api_key(request: Request, response: Response,
                           email: str = Depends(_valid_signup_email),
                           db: Session = Depends(get_db)):
    """Self-serve free-tier key: email in, key out, 1000 calls per 30-day window.

    This is where the landing page's "Get an API key" CTA now leads.  It is
    intentionally unauthenticated -- requiring a paid Pro subscription before a
    developer could make their first call was the funnel's biggest hole -- so
    it carries its own guards:

      * 5/hour per IP, counted only on well-formed requests (see the
        dependency above).  The limiter keys on X-API-Key and falls back to IP,
        which is what happens here since callers have no key yet.  Every
        success creates a Stripe customer, so an unbounded endpoint would be a
        way to stuff the Stripe account with junk.
      * Email normalised, so Foo@Bar.com and foo@bar.com can't hold two keys.

    NB the @limiter.limit decorator requires the `response: Response` param --
    without it slowapi 500s when it tries to stamp X-RateLimit-* headers.
    """
    existing = db.query(models.APIKey).filter(models.APIKey.email == email).first()
    if existing:
        raise HTTPException(
            status_code=409,
            detail="A key already exists for this email. Use /api/keys/regenerate/request to have a reset link emailed to you."
        )

    # Customer record only -- NO metered subscription.  See
    # _create_stripe_customer_only: this key can never bill, it hard-stops at
    # its free allowance instead.
    stripe_customer_id, stripe_subscription_id = _create_stripe_customer_only(email)

    key = _make_key()
    api_key = models.APIKey(
        key_hash=_hash_key(key),
        key_prefix=key[:12],
        email=email,
        stripe_customer_id=stripe_customer_id,
        stripe_subscription_id=stripe_subscription_id,
    )
    db.add(api_key)
    db.commit()

    # Plaintext key returned ONCE - never stored again after this point
    return {
        "key": key,
        "prefix": key[:12],
        "free_calls": api_key.free_calls,
        "message": "API key generated. Save this key - it will not be shown again."
    }


# REMOVED: POST /api/keys/regenerate
#
# It took an email and nothing else, then returned a fresh plaintext key for
# whatever account owned that email.  Knowing someone's address was enough to
# (a) invalidate their working key and (b) obtain a key whose usage bills to
# their Stripe subscription.  No auth, no token, no ownership proof.
#
# It had no callers: the dashboard uses /api/keys/regenerate-linked (Supabase
# JWT) and the self-serve path is /api/keys/regenerate/request +
# /api/keys/regenerate/confirm (emailed, single-use, 30-minute token).  Both
# of those actually prove ownership; this one never did.
#
# Removed rather than patched because the two supported flows already cover
# every legitimate case.


@app.get("/api/keys/info")
async def get_key_info(request: Request, db: Session = Depends(get_db)):
    """Returns non-sensitive key info by email - prefix and usage only, never the full key."""
    email = request.query_params.get("email")
    if not email:
        raise HTTPException(status_code=400, detail="Email required")

    existing = db.query(models.APIKey).filter(models.APIKey.email == email).first()
    if not existing:
        raise HTTPException(status_code=404, detail="No key found for this email")

    return {
        "prefix": existing.key_prefix,
        "calls_used": existing.calls_used,
        "free_remaining": _quota_snapshot(existing)[2],
        "active": existing.active,
        "unlimited": bool(getattr(existing, "unlimited", False)),
    }


@app.post("/api/keys/generate-linked")
async def generate_linked_api_key(db: Session = Depends(get_db), user=Depends(require_pro)):
    """Generate an API key linked to the authenticated Supabase user."""
    email = user.email
    if not email:
        raise HTTPException(status_code=400, detail="No email on account")

    existing = db.query(models.APIKey).filter(models.APIKey.email == email).first()
    if existing:
        raise HTTPException(
            status_code=409,
            detail="A key already exists for this account."
        )

    try:
        from supabase import create_client
        supabase_client = create_client(os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_SERVICE_KEY"))
        profile = supabase_client.table("profiles").select("tier").eq("id", user.id).single().execute()
        tier = profile.data.get("tier", "free")
    except Exception:
        tier = "pro"

    allowance_map = {"pro": PRO_MONTHLY_ALLOWANCE, "data": DATA_MONTHLY_ALLOWANCE}
    monthly_allowance = allowance_map.get(tier, PRO_MONTHLY_ALLOWANCE)

    stripe_customer_id, stripe_subscription_id = _create_stripe_customer_only(email)

    key = _make_key()
    api_key = models.APIKey(
        key_hash=_hash_key(key),
        key_prefix=key[:12],
        email=email,
        stripe_customer_id=stripe_customer_id,
        stripe_subscription_id=stripe_subscription_id,
        monthly_allowance=monthly_allowance,
        free_calls=0,
    )
    db.add(api_key)
    db.commit()

    return {
        "key": key,
        "prefix": key[:12],
        "message": "API key generated. Save this key — it will not be shown again."
    }


@app.get("/api/keys/me")
async def get_my_key_info(db: Session = Depends(get_db), user=Depends(require_pro)):
    """Return API key info for the authenticated user (no full key)."""
    email = user.email
    if not email:
        raise HTTPException(status_code=400, detail="No email on account")

    existing = db.query(models.APIKey).filter(models.APIKey.email == email).first()
    if not existing:
        return {"has_key": False}

    # Sync monthly_allowance with current Supabase tier — handles keys created before this column existed
    try:
        from supabase import create_client
        _sc = create_client(os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_SERVICE_KEY"))
        _profile = _sc.table("profiles").select("tier").eq("id", user.id).single().execute()
        _tier = _profile.data.get("tier", "free")
        _expected = _allowance_for_tier(_tier)
        if existing.monthly_allowance != _expected or existing.free_calls != 0:
            existing.monthly_allowance = _expected
            existing.free_calls = 0
            db.commit()
    except Exception:
        pass

    return {
        "has_key": True,
        "prefix": existing.key_prefix,
        "calls_used": existing.calls_used,
        "calls_this_month": existing.calls_this_month,
        "free_calls": existing.free_calls,
        "monthly_allowance": existing.monthly_allowance,
        "extra_calls": existing.extra_calls or 0,
        "total_monthly": _included_calls(existing),
        "active": existing.active,
        "unlimited": bool(getattr(existing, "unlimited", False)),
    }


@app.post("/api/keys/regenerate-linked")
async def regenerate_linked_api_key(db: Session = Depends(get_db), user=Depends(require_pro)):
    """Regenerate the API key for the authenticated user."""
    email = user.email
    if not email:
        raise HTTPException(status_code=400, detail="No email on account")

    existing = db.query(models.APIKey).filter(models.APIKey.email == email).first()
    if not existing:
        raise HTTPException(status_code=404, detail="No key found. Generate one first.")

    new_key = _make_key()
    existing.key_hash = _hash_key(new_key)
    existing.key_prefix = new_key[:12]
    existing.active = True
    db.commit()

    return {
        "key": new_key,
        "prefix": new_key[:12],
        "message": "Key regenerated. Your old key is now invalid. Save this key — it will not be shown again."
    }


# ---------------------------------------------------------------------------
# Usage tracking
# ---------------------------------------------------------------------------

def track_usage(api_key: models.APIKey, db: Session, count: int = 1, endpoint: str = "unknown",
                response: Response = None):
    api_key.calls_used += count
    api_key.calls_this_month += count
    if not _is_paid_plan(api_key):
        # The first billable call with no window running opens one -- this is
        # the only place a free window starts, so "30 days from key use"
        # means use that was actually billed (GET /v1/usage doesn't count).
        now = datetime.utcnow()
        if _free_window_end(api_key, now) is None:
            api_key.free_window_started_at = now
            api_key.free_window_calls = 0
        api_key.free_window_calls = (api_key.free_window_calls or 0) + count
    API_CALLS.labels(endpoint=endpoint).inc(count)

    # Quota headers, alongside the X-RateLimit-* ones slowapi already stamps.
    # Credits are NOT one-per-request -- /v1/prices and /v1/summary charge per
    # day returned -- so without an in-band signal a developer's first hint
    # that the trial is spent is a 402. X-Quota-Cost makes each call's price
    # visible at the point it's paid.
    if response is not None:
        limit, used, remaining = _quota_snapshot(api_key)
        response.headers["X-Quota-Cost"] = str(count)
        response.headers["X-Quota-Limit"] = "unlimited" if limit is None else str(limit)
        response.headers["X-Quota-Used"] = str(used)
        if remaining is not None:
            response.headers["X-Quota-Remaining"] = str(remaining)

    # Counting only — nothing here bills.  Per-call overage (a Stripe meter
    # event past the allowance) was removed: every plan hard-stops in
    # get_api_key instead, and more capacity comes from a request-more grant.
    db.commit()


# ---------------------------------------------------------------------------
# Public v1 API
# ---------------------------------------------------------------------------

# Per-endpoint rate limits, surfaced in /v1/usage so integrators can discover
# them programmatically.  KEEP IN SYNC with the @limiter.limit decorators below.
_V1_RATE_LIMITS = {
    "/v1/sentiment/{ticker}":   "30/minute",
    "/v1/summary/{ticker}":     "20/minute",
    "/v1/prices/{ticker}":      "20/minute",
    "/v1/correlation/{ticker}": "10/minute",
    "/v1/usage":                "60/minute",
}


@app.get("/v1/usage", summary="Get API key usage", description="Introspect the calling API key: included allowance, calls remaining, when it refills, and rate limits. Free keys get 1,000 calls per 30-day window that starts at the key's first billable call; `resets_at` is null when no window is running. Paid plans refill on the 1st of each month. Every plan stops at its allowance — nothing is billed per call; `request_more` links to the form for a higher allowance. Free — does not consume API credits.")
@limiter.limit("60/minute")
def api_usage(request: Request, response: Response, api_key=Depends(get_api_key)):
    return {
        **_usage_payload(api_key),
        "rate_limits": _V1_RATE_LIMITS,
        "key_created_at": api_key.created_at.isoformat() + "Z" if api_key.created_at else None,
    }


# `sources` on /v1/sentiment and /v1/summary (and their MCP mirrors) accepts
# only "news".  `social` and `all` were withdrawn on 2026-11-14: Reddit's terms
# don't allow its content to be used commercially without a licence, and a
# paid API key serving post titles is commercial use (StockTwits and X have
# similar terms).  The parameter stays so existing `?sources=news` calls keep
# working, and stays a Literal so `?sources=social` is a 422 instead of
# silently returning news.  Bringing social back needs a licence from each
# platform first.
_SOURCES_DESC = "Only `news` (editorial news) is available. Social posts are not served."


@app.get("/v1/sentiment/{ticker}", summary="Get latest sentiment", description="Returns the latest FinBERT-scored news headlines for a given ticker. Use `limit` to control how many results are returned (1-100). Costs 1 API credit per 25 headlines actually returned; a 404 costs nothing.")
@limiter.limit("30/minute")
def api_sentiment(request: Request, response: Response, ticker: str,
                  limit: int = Query(25, ge=1, le=100),
                  sources: Literal["news"] = Query("news", description=_SOURCES_DESC),
                  db: Session = Depends(get_db), api_key=Depends(get_api_key)):
    import math
    query = filter_sources(db.query(models.Headline).filter(
        models.Headline.ticker == ticker.upper()
    ), sources)
    headlines = query.order_by(models.Headline.published_at.desc()).limit(limit).all()

    if not headlines:
        raise HTTPException(status_code=404, detail="No data found")

    # Charged on rows actually returned, and only once the query succeeded --
    # asking for 100 headlines on a ticker that has 3 costs 1 credit, and a
    # 404 costs nothing.  See the note above api_prices.
    calls = math.ceil(len(headlines) / 25)
    track_usage(api_key, db, calls, endpoint="sentiment", response=response)

    return {
        "ticker": ticker.upper(),
        "limit": limit,
        "sources": sources,
        "returned": len(headlines),
        "calls_used": calls,
        "data": [
            {
                "date": h.published_at,
                "title": h.title,
                "source": h.source,
                "source_kind": classify_source(h.source, h.source_type),
                "sentiment_score": h.sentiment_score,
                "sentiment_label": h.sentiment_label,
            } for h in headlines
        ]
    }


@app.get("/v1/summary/{ticker}", summary="Get daily sentiment summary", description="Returns aggregated daily news sentiment for a given ticker over the specified number of days (1-365). Costs 1 API credit per day actually returned; a 404 costs nothing.")
@limiter.limit("20/minute")
def api_summary(request: Request, response: Response, ticker: str,
                days: int = Query(30, ge=1, le=365),
                sources: Literal["news"] = Query("news", description=_SOURCES_DESC),
                db: Session = Depends(get_db), api_key=Depends(get_api_key)):
    since = datetime.utcnow() - timedelta(days=days)
    query = filter_sources(db.query(models.Headline).filter(
        models.Headline.ticker == ticker.upper(),
        models.Headline.published_at >= since
    ), sources)
    headlines = query.order_by(models.Headline.published_at.desc()).all()

    if not headlines:
        raise HTTPException(status_code=404, detail="No data found")

    by_date = {}
    for h in headlines:
        date = str(h.published_at.date())
        if date not in by_date:
            by_date[date] = []
        by_date[date].append(h.sentiment_score)

    summary = [
        {
            "date": date,
            "avg_sentiment": round(sum(scores) / len(scores), 4),
            "article_count": len(scores),
            "label": "positive" if sum(scores)/len(scores) > 0.1 else "negative" if sum(scores)/len(scores) < -0.1 else "neutral"
        }
        for date, scores in by_date.items()
    ]

    summary.sort(key=lambda x: x["date"], reverse=True)

    # Per DAY RETURNED, which is what the docs have always promised -- this
    # used to charge `days` requested, so ?days=365 on a ticker with a week of
    # coverage billed 365.  See the note above api_prices.
    calls = len(summary)
    track_usage(api_key, db, calls, endpoint="summary", response=response)

    return {
        "ticker": ticker.upper(),
        "days": days,
        "sources": sources,
        "returned": len(summary),
        "calls_used": calls,
        "data": summary
    }


@app.get("/v1/prices/{ticker}", summary="Get historical prices", description="Returns daily close prices for a given ticker over the specified number of days (1-365), in the ticker's native currency (GBP for crypto, USD for stocks/ETFs/commodities, or a raw exchange rate for FX pairs) -- see the `currency` field on each row. Costs 1 API credit per day actually returned; a 404 costs nothing.")
@limiter.limit("20/minute")
def api_prices(request: Request, response: Response, ticker: str,
               days: int = Query(30, ge=1, le=365),
               db: Session = Depends(get_db), api_key=Depends(get_api_key)):
    # Billing here is deliberately AFTER the query and sized to the rows that
    # came back, for three reasons this endpoint got wrong at once:
    #   * `days` was unbounded and drove the charge directly, so ?days=100000
    #     billed 100,000 credits from a single unvalidated integer;
    #   * a 404 still charged, because track_usage ran before the lookup;
    #   * asking for 30 days of a ticker holding 5 cost 30 credits, though the
    #     documented price has always been "1 call per day returned".
    # Query(le=365) now rejects out-of-range input at validation time, i.e.
    # before this function runs, so an oversized request costs nothing at all.
    since = datetime.utcnow() - timedelta(days=days)
    prices = db.query(models.Price).filter(
        models.Price.ticker == ticker.upper(),
        models.Price.date >= since
    ).order_by(models.Price.date.desc()).all()

    if not prices:
        raise HTTPException(status_code=404, detail="No data found")

    # Crypto is genuinely GBP (yfinance BTC-GBP etc). FX pairs are a raw
    # exchange rate, not a currency amount. Everything else (stocks, ETFs,
    # commodity futures) is stored in native USD -- prices.py never converts
    # non-crypto tickers. Mirrors brief.py's _price_currency() -- keep in sync.
    category = _category_for(ticker.upper())
    currency = "GBP" if category == "crypto" else "RATE" if category == "fx" else "USD"

    calls = len(prices)
    track_usage(api_key, db, calls, endpoint="prices", response=response)

    return {
        "ticker": ticker.upper(),
        "days": days,
        "returned": len(prices),
        "calls_used": calls,
        "currency": currency,
        "data": [
            {
                "date": p.date,
                "close_price": p.close_price,
                "volume": p.volume,
            } for p in prices
        ]
    }


@app.get("/v1/correlation/{ticker}", summary="Get sentiment-price correlation", description="Returns a 180-day Pearson correlation analysis between sentiment shifts and next-day price returns, including signal strength, direction, and 95% confidence interval. Costs 1 API credit.")
@limiter.limit("10/minute")
def api_correlation(request: Request, response: Response, ticker: str, db: Session = Depends(get_db), api_key=Depends(get_api_key)):
    since = datetime.utcnow() - timedelta(days=180)

    headlines = news_headlines(db).filter(
        models.Headline.ticker == ticker.upper(),
        models.Headline.published_at >= since
    ).order_by(models.Headline.published_at).all()

    prices = db.query(models.Price).filter(
        models.Price.ticker == ticker.upper(),
        models.Price.date >= since
    ).order_by(models.Price.date).all()

    if len(headlines) < 30 or len(prices) < 30:
        raise HTTPException(status_code=404, detail="Not enough data")

    # Flat 1 credit, but charged only once we know we can answer -- this used
    # to bill ahead of the "Not enough data" 404 above.
    track_usage(api_key, db, endpoint="correlation", response=response)

    daily = defaultdict(lambda: {"scores": [], "weights": []})
    for h in headlines:
        if abs(h.sentiment_score) < 0.05:
            continue
        d = h.published_at.date()
        weight = abs(h.sentiment_score)
        daily[d]["scores"].append(h.sentiment_score)
        daily[d]["weights"].append(weight)

    daily_sentiment = {}
    daily_volume = {}
    for d, v in daily.items():
        if not v["scores"]:
            continue
        w_sum = sum(v["weights"])
        daily_sentiment[d] = sum(s * w for s, w in zip(v["scores"], v["weights"])) / w_sum if w_sum else 0
        daily_volume[d] = len(v["scores"])

    sorted_prices = sorted(prices, key=lambda p: p.date)
    daily_return = {}
    for i in range(len(sorted_prices) - 1):
        d = sorted_prices[i].date.date()
        prev_close = sorted_prices[i].close_price
        next_close = sorted_prices[i + 1].close_price
        if prev_close and prev_close > 0:
            daily_return[d] = (next_close - prev_close) / prev_close * 100

    sorted_dates = sorted(daily_sentiment.keys())
    sentiment_shift = {}
    for i, d in enumerate(sorted_dates):
        window_start = max(0, i - 7)
        window = [daily_sentiment[sorted_dates[j]] for j in range(window_start, i)]
        if len(window) >= 3:
            sentiment_shift[d] = daily_sentiment[d] - (sum(window) / len(window))

    common = sorted(set(sentiment_shift.keys()) & set(daily_return.keys()) & set(daily_volume.keys()))
    if len(common) < 30:
        raise HTTPException(status_code=404, detail="Not enough overlapping data")

    shifts = np.array([sentiment_shift[d] for d in common])
    returns = np.array([daily_return[d] for d in common])

    def safe_corr(x, y):
        if len(x) < 10 or np.std(x) == 0 or np.std(y) == 0:
            return None, None, None
        r, p = pearsonr(x, y)
        n = len(x)
        if n < 4 or abs(r) >= 1:
            return round(r, 3), round(p, 4), None
        z = 0.5 * math.log((1 + r) / (1 - r))
        se = 1 / math.sqrt(n - 3)
        lo = math.tanh(z - 1.96 * se)
        hi = math.tanh(z + 1.96 * se)
        return round(r, 3), round(p, 4), [round(lo, 3), round(hi, 3)]

    shift_r, shift_p, shift_ci = safe_corr(shifts, returns)

    if abs(shift_r) >= 0.25:
        strength = "strong"
    elif abs(shift_r) >= 0.10:
        strength = "weak"
    else:
        strength = "inconclusive"

    direction = "negative (contrarian)" if shift_r < 0 else "positive (momentum)"

    return {
        "ticker": ticker.upper(),
        "calls_used": 1,
        "window_days": 180,
        "sample_size": len(common),
        "primary_signal": {
            "type": "sentiment_shift_vs_next_day_return",
            "correlation": shift_r,
            "p_value": shift_p,
            "ci_95": shift_ci,
            "strength": strength,
            "direction": direction,
        },
        "interpretation": (
            f"Sentiment shifts show a {strength} {direction} signal "
            f"(r={shift_r}, p={shift_p}, n={len(common)})"
        ),
    }

@app.get("/status")
def get_status(db: Session = Depends(get_db)):
    ticker_stats = {}
    all_tickers = list(TICKERS) + [t for t in BACKGROUND_TICKERS if t not in TICKERS]
    for t in all_tickers:
        headline_count = db.query(models.Headline).filter(models.Headline.ticker == t).count()
        price_count = db.query(models.Price).filter(models.Price.ticker == t).count()
        latest_headline = db.query(models.Headline).filter(
            models.Headline.ticker == t
        ).order_by(models.Headline.published_at.desc()).first()
        latest_price = db.query(models.Price).filter(
            models.Price.ticker == t
        ).order_by(models.Price.date.desc()).first()
        ticker_stats[t] = {
            "category": _category_for(t),
            "headlines": headline_count,
            "prices": price_count,
            "latest_headline": latest_headline.published_at.isoformat() if latest_headline else None,
            "latest_price": latest_price.date.isoformat() if latest_price else None,
            "latest_price_value": latest_price.close_price if latest_price else None,
        }
    resolved_scrape_time = last_scrape_time
    if not resolved_scrape_time:
        latest = db.query(models.Headline).order_by(models.Headline.published_at.desc()).first()
        if latest:
            resolved_scrape_time = latest.published_at.isoformat()

    return {
        "status": "operational",
        "last_scrape": resolved_scrape_time,
        "last_scrape_duration_seconds": last_scrape_duration,
        "tickers": ticker_stats,
        "total_headlines": db.query(models.Headline).count(),
        "total_prices": db.query(models.Price).count(),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

@app.get("/health")
def health(db: Session = Depends(get_db)):
    """Liveness + readiness for uptime monitors and Railway health checks.

    503 when the DB is unreachable or the scheduler died (both mean the
    service can't do its job even if HTTP still answers).  `scrape_age_s`
    is informational — stale scrapes degrade freshness but don't merit a
    restart, so they don't flip the status code.
    """
    from sqlalchemy import text as _sql_text

    checks = {"db": "ok", "scheduler": "ok"}
    status_code = 200

    try:
        db.execute(_sql_text("SELECT 1"))
    except Exception as e:
        checks["db"] = f"error: {type(e).__name__}"
        status_code = 503

    if not scheduler.running:
        checks["scheduler"] = "not running"
        status_code = 503

    scrape_age_s = None
    if last_scrape_time:
        try:
            _last = datetime.fromisoformat(last_scrape_time)
            scrape_age_s = int((datetime.now(timezone.utc) - _last).total_seconds())
        except Exception:
            pass

    return JSONResponse(status_code=status_code, content={
        "status": "ok" if status_code == 200 else "degraded",
        "checks": checks,
        "scrape_age_s": scrape_age_s,
    })

@app.post("/api/keys/regenerate/request")
async def request_key_regenerate(request: Request, db: Session = Depends(get_db)):
    body = await request.json()
    email = body.get("email")

    if not email:
        raise HTTPException(status_code=400, detail="Email required")

    existing = db.query(models.APIKey).filter(models.APIKey.email == email).first()
    if not existing:
        # Don't reveal whether email exists — return same response either way
        return {"message": "If a key exists for this email, a reset link has been sent."}

    # Invalidate any existing unused tokens for this email
    db.query(models.KeyResetToken).filter(
        models.KeyResetToken.email == email,
        models.KeyResetToken.used == False
    ).delete()
    db.commit()

    # Generate token
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    expires_at = datetime.utcnow() + timedelta(minutes=30)

    reset_token = models.KeyResetToken(
        email=email,
        token_hash=token_hash,
        expires_at=expires_at
    )
    db.add(reset_token)
    db.commit()

    # Send email
    try:
        resend.api_key = os.getenv("RESEND_API_KEY")
        reset_url = f"https://developers.sentimentfx.org?reset={token}"
        resend.Emails.send({
            "from": "SentimentFX <hello@sentimentfx.org>",
            "to": email,
            "subject": "Reset your SentimentFX API key",
            "html": f"""
<!DOCTYPE html>
<html>
<body style="margin:0;padding:0;background:#080c10;font-family:'Courier New',monospace;">
  <table width="100%" cellpadding="0" cellspacing="0" style="background:#080c10;padding:40px 20px;">
    <tr>
      <td align="center">
        <table width="560" cellpadding="0" cellspacing="0" style="max-width:560px;width:100%;">
          <tr>
            <td style="border-bottom:1px solid #21262d;padding-bottom:20px;">
              <span style="font-size:13px;font-weight:600;letter-spacing:0.2em;color:#f0b429;text-transform:uppercase;">SentimentFX</span>
            </td>
          </tr>
          <tr>
            <td style="padding:40px 0 32px;">
              <p style="font-size:10px;letter-spacing:0.2em;color:#f0b429;text-transform:uppercase;margin:0 0 20px;">— API Key Reset</p>
              <h1 style="font-size:24px;font-weight:600;color:#e6edf3;margin:0 0 16px;">Reset your API key</h1>
              <p style="font-size:14px;color:#7d8590;margin:0 0 24px;line-height:1.7;">
                Click the button below to regenerate your API key. Your current key will be immediately invalidated.
                This link expires in <strong style="color:#e6edf3;">30 minutes</strong>.
              </p>
              <p style="font-size:13px;color:#7d8590;margin:0 0 32px;">
                If you didn't request this, you can safely ignore this email. Your key will not change.
              </p>
              <table cellpadding="0" cellspacing="0" style="margin-bottom:32px;">
                <tr>
                  <td style="background:#f0b429;border-radius:2px;">
                    <a href="{reset_url}" style="display:inline-block;padding:12px 28px;font-size:11px;font-weight:600;letter-spacing:0.1em;color:#080c10;text-decoration:none;text-transform:uppercase;">
                      Reset API Key →
                    </a>
                  </td>
                </tr>
              </table>
              <p style="font-size:11px;color:#7d8590;margin:0;">
                Or copy this link: <span style="color:#58a6ff;">{reset_url}</span>
              </p>
            </td>
          </tr>
          <tr>
            <td style="border-top:1px solid #21262d;padding-top:20px;">
              <p style="font-size:10px;color:#7d8590;margin:0;line-height:1.7;">
                SentimentFX · Crypto sentiment intelligence<br>
                <a href="mailto:hello@sentimentfx.org" style="color:#f0b429;text-decoration:none;">hello@sentimentfx.org</a>
              </p>
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>
            """
        })
    except Exception as e:
        print(f"Reset email error: {e}")

    return {"message": "If a key exists for this email, a reset link has been sent."}


@app.post("/api/keys/regenerate/confirm")
async def confirm_key_regenerate(request: Request, db: Session = Depends(get_db)):
    body = await request.json()
    token = body.get("token")

    if not token:
        raise HTTPException(status_code=400, detail="Token required")

    token_hash = hashlib.sha256(token.encode()).hexdigest()

    reset_token = db.query(models.KeyResetToken).filter(
        models.KeyResetToken.token_hash == token_hash,
        models.KeyResetToken.used == False,
        models.KeyResetToken.expires_at > datetime.utcnow()
    ).first()

    if not reset_token:
        raise HTTPException(status_code=400, detail="Invalid or expired reset link")

    existing = db.query(models.APIKey).filter(
        models.APIKey.email == reset_token.email
    ).first()

    if not existing:
        raise HTTPException(status_code=404, detail="No key found for this email")

    # Regenerate key
    new_key = _make_key()
    existing.key_hash = _hash_key(new_key)
    existing.key_prefix = new_key[:12]
    existing.active = True

    # Mark token as used
    reset_token.used = True
    db.commit()

    return {
        "key": new_key,
        "prefix": new_key[:12],
        "message": "Key regenerated. Save this key - it will not be shown again."
    }

@app.get("/divergence/{ticker}")
def get_divergence(ticker: str, db: Session = Depends(get_db)):
    since = datetime.utcnow() - timedelta(days=45)

    headlines = news_headlines(db).filter(
        models.Headline.ticker == ticker.upper(),
        models.Headline.published_at >= since
    ).order_by(models.Headline.published_at).all()

    prices = db.query(models.Price).filter(
        models.Price.ticker == ticker.upper(),
        models.Price.date >= since
    ).order_by(models.Price.date).all()

    if len(headlines) < 10 or len(prices) < 14:
        return {"message": "Not enough data"}

    # Build daily weighted sentiment
    daily = defaultdict(lambda: {"scores": [], "weights": []})
    for h in headlines:
        if abs(h.sentiment_score) < 0.05:
            continue
        d = h.published_at.date()
        daily[d]["scores"].append(h.sentiment_score)
        daily[d]["weights"].append(abs(h.sentiment_score))

    daily_sentiment = {}
    for d, v in daily.items():
        if not v["scores"]:
            continue
        w_sum = sum(v["weights"])
        daily_sentiment[d] = sum(s * w for s, w in zip(v["scores"], v["weights"])) / w_sum if w_sum else 0

    daily_price = {p.date.date(): p.close_price for p in prices}

    common = sorted(set(daily_sentiment.keys()) & set(daily_price.keys()))

    if len(common) < 14:
        return {"message": "Not enough overlapping data"}

    THRESHOLD_S = 0.02   # minimum meaningful sentiment shift
    THRESHOLD_P = 0.5    # minimum meaningful price change (%)

    def _check_window(window):
        p7, r7 = window[:7], window[7:]
        ps = sum(daily_sentiment[d] for d in p7) / 7
        rs = sum(daily_sentiment[d] for d in r7) / 7
        pp = sum(daily_price[d] for d in p7) / 7
        rp = sum(daily_price[d] for d in r7) / 7
        sc = rs - ps
        pc = (rp - pp) / pp * 100 if pp > 0 else 0
        s_up = sc > THRESHOLD_S
        s_dn = sc < -THRESHOLD_S
        p_up = pc > THRESHOLD_P
        p_dn = pc < -THRESHOLD_P
        if s_up and p_dn:
            return "bullish", sc, pc
        if s_dn and p_up:
            return "bearish", sc, pc
        return "none", sc, pc

    divergence_type, sentiment_change, price_change_pct = _check_window(common[-14:])

    # Count consecutive days (sliding window back)
    streak = 0
    if divergence_type != "none":
        for shift in range(min(len(common) - 14, 30)):
            end = len(common) - shift
            if end < 14:
                break
            dtype, _, _ = _check_window(common[end - 14:end])
            if dtype == divergence_type:
                streak += 1
            else:
                break

    magnitude = round(min(abs(sentiment_change) * abs(price_change_pct) / 5, 1.0), 3)

    sent_dir = "up" if sentiment_change > THRESHOLD_S else "down" if sentiment_change < -THRESHOLD_S else "flat"
    price_dir = "up" if price_change_pct > THRESHOLD_P else "down" if price_change_pct < -THRESHOLD_P else "flat"
    sign_s = "+" if sentiment_change >= 0 else ""
    sign_p = "+" if price_change_pct >= 0 else ""
    # Dashboard-display 0-100 scale for the human-readable summary only — see
    # the matching comment in get_signal(); sentiment_change_7d below stays
    # on the native -1..1 scale for API/alert consumers.
    display_sentiment_change = round(sentiment_change * 50)

    if divergence_type == "bullish":
        summary = (
            f"{ticker.upper()} sentiment is rising ({sign_s}{display_sentiment_change}) "
            f"while price is falling ({sign_p}{round(price_change_pct, 1)}%) over the last 7 days. "
            f"Bullish divergence — narrative improvement has not yet been reflected in price."
        )
    elif divergence_type == "bearish":
        summary = (
            f"{ticker.upper()} sentiment is falling ({sign_s}{display_sentiment_change}) "
            f"while price is rising ({sign_p}{round(price_change_pct, 1)}%) over the last 7 days. "
            f"Bearish divergence — price is rising against deteriorating sentiment."
        )
    else:
        summary = (
            f"{ticker.upper()} sentiment ({sign_s}{display_sentiment_change}) and price "
            f"({sign_p}{round(price_change_pct, 1)}%) are moving in alignment over the last 7 days — "
            f"no meaningful divergence detected."
        )

    return {
        "ticker": ticker.upper(),
        "date": str(common[-1]),
        "divergence": divergence_type,
        "sentiment_direction": sent_dir,
        "price_direction": price_dir,
        "sentiment_change_7d": round(sentiment_change, 4),
        "price_change_7d": round(price_change_pct, 2),
        "streak_days": streak,
        "magnitude": magnitude,
        "summary": summary,
    }


@app.get("/leaderboard")
def get_leaderboard(db: Session = Depends(get_db)):
    """Public market-wide sentiment movers board.

    Returns one row per tracked ticker (all 42 across crypto/FX/stocks/ETFs/
    commodities) ranked by absolute 24h sentiment change.  Designed as an SEO
    landing surface — no auth, no paywall, served with the standard public-data
    Cache-Control so the CDN absorbs traffic spikes.

    Two bulk queries (headlines for last 48h, prices for last 5d) feed in-Python
    aggregation rather than 42 × N round-trips.  Sentiment is volume-weighted
    (|score| weighting) to match the existing /divergence convention so the
    leaderboard and divergence card agree on what "today's sentiment" means.
    """
    now = datetime.utcnow()
    cutoff_now = now - timedelta(hours=24)
    cutoff_prev = now - timedelta(hours=48)
    price_cutoff = now - timedelta(days=5)

    all_tickers = list(TICKERS) + [t for t in BACKGROUND_TICKERS if t not in TICKERS]

    # Pull only the columns we need; published_at index on Headline keeps this cheap.
    headline_rows = db.query(
        models.Headline.ticker,
        models.Headline.sentiment_score,
        models.Headline.published_at,
    ).filter(models.Headline.published_at >= cutoff_prev, ~social_headline_filter()).all()

    now_bucket = defaultdict(lambda: {"num": 0.0, "den": 0.0, "cnt": 0})
    prev_bucket = defaultdict(lambda: {"num": 0.0, "den": 0.0, "cnt": 0})
    for ticker, score, ts in headline_rows:
        bucket = now_bucket if ts >= cutoff_now else prev_bucket
        w = abs(score) if score is not None else 0.0
        if w == 0:
            continue   # neutral-scored articles contribute nothing to a weighted mean
        b = bucket[ticker]
        b["num"] += score * w
        b["den"] += w
        b["cnt"] += 1

    def _wavg(b):
        return b["num"] / b["den"] if b["den"] > 0 else None

    # Prices: last 5d gives ample slack for weekend/holiday gaps when finding a
    # "prior" close ≥24h before latest (24h crypto + 3-day equity weekend covered).
    price_rows = db.query(
        models.Price.ticker,
        models.Price.date,
        models.Price.close_price,
    ).filter(models.Price.date >= price_cutoff).order_by(
        models.Price.ticker, models.Price.date.desc()
    ).all()
    price_index = defaultdict(list)
    for ticker, date, close in price_rows:
        price_index[ticker].append((date, close))

    rows = []
    for t in all_tickers:
        s_now = _wavg(now_bucket[t])
        s_prev = _wavg(prev_bucket[t])
        sentiment_change = (s_now - s_prev) if (s_now is not None and s_prev is not None) else None

        prices = price_index.get(t, [])
        latest_close = prices[0][1] if prices else None
        prior_close = None
        if prices:
            latest_date = prices[0][0]
            # Walk back until we find a close that's at least ~20h older — robust
            # against intraday duplicate rows from the latest-price refresh path.
            for d, c in prices[1:]:
                if (latest_date - d) >= timedelta(hours=20):
                    prior_close = c
                    break
        price_change_pct = (
            (latest_close - prior_close) / prior_close * 100
            if (latest_close is not None and prior_close)
            else None
        )

        rows.append({
            "ticker": t,
            "category": _category_for(t),
            "sentiment_24h": round(s_now, 4) if s_now is not None else None,
            "sentiment_change_24h": round(sentiment_change, 4) if sentiment_change is not None else None,
            "article_count_24h": now_bucket[t]["cnt"],
            "price": round(latest_close, 4) if latest_close is not None else None,
            "price_change_24h_pct": round(price_change_pct, 2) if price_change_pct is not None else None,
        })

    # Default sort: tickers with NO 24h sentiment change sink to the bottom; the
    # rest sorted by absolute change descending so the biggest movers (in either
    # direction) lead.  Frontend can re-sort client-side for the other views.
    rows.sort(key=lambda r: (
        r["sentiment_change_24h"] is None,
        -abs(r["sentiment_change_24h"]) if r["sentiment_change_24h"] is not None else 0.0,
    ))

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "window_hours": 24,
        "default_sort": "abs_sentiment_change_24h_desc",
        "rows": rows,
    }


@app.get("/backtest/{ticker}")
def get_backtest(
    ticker: str,
    signal: str = "divergence",
    hold_days: int = 7,
    direction_mode: str = "momentum",
    costs_bps: int | None = None,
    stop_loss_pct: float | None = None,
    take_profit_pct: float | None = None,
    size_pct: float = 100.0,
    threshold_s: float | None = None,
    threshold_p: float | None = None,
    shift_thresh: float | None = None,
    donchian_n: int | None = None,
    db: Session = Depends(get_db),
):
    """Interactive backtest for any tracked ticker (crypto/FX/stocks/ETFs/
    commodities alike — the same query path serves all 42).

    `direction_mode`, `costs_bps`, `by_regime`, `walk_forward` mirror what
    /admin/backtest-board has always supported — this endpoint used to run
    its own momentum-only, cost-blind simulation in parallel (former marker:
    BACKTEST_THRESHOLDS_DUPLICATED); it now shares `_simulate_trades` with
    the admin board so both stay in sync automatically.

    `stop_loss_pct`/`take_profit_pct` (magnitude, e.g. 5.0 = 5%) exit a trade
    early if price moves against/for you by that much before hold_days is up.
    `size_pct` (1-100) scales how much of the equity curve each trade risks.
    `threshold_s`/`threshold_p`/`shift_thresh` override the signal-detection
    thresholds instead of the hardcoded defaults. All five are optional and
    default to today's production behaviour — see _simulate_trades.

    `summary` now reports both `gross` and `net` (cost-adjusted) blocks, same
    convention as the admin board — `net` is the honest number.

    `signal=donchian` is the price-only trend signal (`donchian_n` lookback,
    default 20): long above the trailing n-day high, flat below the low. It
    is the only one of the three with out-of-sample support — the sentiment
    signals test as null — but it is a drawdown-reduction overlay, not an
    alpha engine: it historically earns *less* than buy-and-hold on crypto
    while cutting the losing years hard. Deliberately NOT wired into alert
    generation or /admin/backtest-board, both of which stay pinned to
    `shift` so the SignalQuality gate keeps measuring the shipped strategy.
    """
    hold_days = max(1, min(hold_days, 30))
    if signal not in ("divergence", "shift", "donchian"):
        raise HTTPException(status_code=400, detail="signal must be 'divergence', 'shift' or 'donchian'")
    if donchian_n is not None and not (5 <= donchian_n <= 200):
        raise HTTPException(status_code=400, detail="donchian_n must be between 5 and 200")
    if direction_mode not in ("momentum", "contrarian"):
        raise HTTPException(status_code=400, detail="direction_mode must be 'momentum' or 'contrarian'")
    if costs_bps is not None:
        costs_bps = max(0, min(costs_bps, 500))
    size_pct = max(1.0, min(size_pct, 100.0))
    if stop_loss_pct is not None:
        stop_loss_pct = max(0.5, min(stop_loss_pct, 90.0))
    if take_profit_pct is not None:
        take_profit_pct = max(0.5, min(take_profit_pct, 500.0))
    if threshold_s is not None:
        threshold_s = max(0.001, min(threshold_s, 1.0))
    if threshold_p is not None:
        threshold_p = max(0.01, min(threshold_p, 50.0))
    if shift_thresh is not None:
        shift_thresh = max(0.001, min(shift_thresh, 1.0))

    since = datetime.utcnow() - timedelta(days=365)

    headlines = news_headlines(db).filter(
        models.Headline.ticker == ticker.upper(),
        models.Headline.published_at >= since
    ).order_by(models.Headline.published_at).all()

    prices = db.query(models.Price).filter(
        models.Price.ticker == ticker.upper(),
        models.Price.date >= since
    ).order_by(models.Price.date).all()

    # donchian is price-only, so the headline/overlap floors don't apply to it
    # — that's what lets it run on thinly-covered tickers (FX, commodities)
    # where the sentiment signals have never had enough news to fire.
    needs_sentiment = signal != "donchian"
    if len(prices) < 30 or (needs_sentiment and len(headlines) < 20):
        return {"message": "Not enough data", "trades": [], "equity_curve": []}

    daily_sentiment, daily_price, common = _build_daily_series(headlines, prices)
    sorted_price_dates = sorted(daily_price.keys())

    if needs_sentiment and len(common) < 20:
        return {"message": "Not enough overlapping data", "trades": [], "equity_curve": []}

    costs_pct = _costs_pct_for(ticker, costs_bps)
    size_frac = size_pct / 100.0

    trades_raw = _simulate_trades(
        daily_sentiment, daily_price, common, signal, hold_days,
        direction_mode=direction_mode,
        threshold_s=threshold_s, threshold_p=threshold_p, shift_thresh=shift_thresh,
        stop_loss_pct=stop_loss_pct, take_profit_pct=take_profit_pct, size_pct=size_pct,
        donchian_n=donchian_n,
    )

    if not trades_raw:
        return {
            "ticker": ticker.upper(), "signal": signal, "hold_days": hold_days,
            "message": "No trades generated — signal did not fire in this window.",
            "trades": [], "equity_curve": [],
        }

    costs_sized = costs_pct * size_frac

    def _agg(returns, hold_days_):
        n = len(returns)
        winning = sum(1 for r in returns if r > 0)
        running = peak = 100.0
        max_dd = 0.0
        for r in returns:
            running *= (1 + r / 100)
            peak = max(peak, running)
            max_dd = min(max_dd, (running - peak) / peak * 100)
        r_arr = np.array(returns)
        sharpe = None
        if n >= 3 and np.std(r_arr) > 0:
            sharpe = round(float(np.mean(r_arr) / np.std(r_arr) * np.sqrt(252 / hold_days_)), 2)
        return {
            "total_trades": n,
            "winning_trades": winning,
            "win_rate": round(winning / n, 3),
            "avg_return_pct": round(float(np.mean(r_arr)), 2),
            "total_return_pct": round(running - 100, 2),
            "max_drawdown_pct": round(max_dd, 2),
            "sharpe": sharpe,
        }

    sized_returns = [t["sized_return_pct"] for t in trades_raw]
    net_returns = [r - costs_sized for r in sized_returns]
    gross_summary = _agg(sized_returns, hold_days)
    net_summary = _agg(net_returns, hold_days)

    first_price = daily_price[sorted_price_dates[0]]
    last_price = daily_price[sorted_price_dates[-1]]
    buy_hold = round((last_price - first_price) / first_price * 100, 2)
    for s in (gross_summary, net_summary):
        s["buy_hold_return_pct"] = buy_hold
        s["alpha_pct"] = round(s["total_return_pct"] - buy_hold, 2)

    trades = [{
        "entry_date": str(t["entry_date"]),
        "exit_date": str(t["exit_date"]),
        "entry_price": round(t["entry_price"], 2),
        "exit_price": round(t["exit_price"], 2),
        "return_pct": round(t["sized_return_pct"], 2),
        "exit_reason": t["exit_reason"],
    } for t in trades_raw]

    # Daily equity curve — net-of-cost, sized. Tracks the live price ratio
    # during an open trade (so drawdown mid-hold is visible, not just
    # entry/exit jumps) scaled by size_frac; the round-trip cost is applied
    # once, as a lump deduction, at the exit day — matching how net_summary
    # compounds discrete per-trade net returns.
    portfolio_cash = 100.0
    pending = None  # (exit_date, exit_price, portfolio_at_entry, entry_price)
    trade_by_entry = {t["entry_date"]: (t["exit_date"], t["exit_price"]) for t in trades_raw}

    equity_curve = []
    for d in sorted_price_dates:
        price = daily_price[d]

        if pending and d >= pending[0]:
            _, p_exit_price, p_entry_val, p_entry_price = pending
            gross_mult = p_exit_price / p_entry_price
            sized_mult = 1 + size_frac * (gross_mult - 1) - size_frac * costs_pct / 100
            portfolio_cash = p_entry_val * sized_mult
            pending = None

        if d in trade_by_entry and pending is None:
            xd, xp = trade_by_entry[d]
            pending = (xd, xp, portfolio_cash, price)

        if pending:
            _, _, p_entry_val, p_entry_price = pending
            current = p_entry_val * (1 + size_frac * (price / p_entry_price - 1))
        else:
            current = portfolio_cash

        equity_curve.append({
            "date": str(d),
            "portfolio": round(current, 2),
            "buy_hold": round(100.0 * price / first_price, 2),
        })

    # Optional depth blocks: regime breakdown + walk-forward stability.
    # Both reuse the helpers used by the admin board so a single bug-fix on
    # either keeps the public single-ticker endpoint in sync.  Cost is one
    # extra simulation pass each; cheap relative to the headline/price queries
    # we already did.
    by_regime = _regime_split_stats(
        daily_sentiment, daily_price, common, signal, hold_days, costs_pct,
        direction_mode=direction_mode,
        threshold_s=threshold_s, threshold_p=threshold_p, shift_thresh=shift_thresh,
        stop_loss_pct=stop_loss_pct, take_profit_pct=take_profit_pct, size_pct=size_pct,
    )
    walk_fwd = _walk_forward(
        daily_sentiment, daily_price, common, signal, hold_days, costs_pct,
        direction_mode=direction_mode,
        threshold_s=threshold_s, threshold_p=threshold_p, shift_thresh=shift_thresh,
        stop_loss_pct=stop_loss_pct, take_profit_pct=take_profit_pct, size_pct=size_pct,
    )

    return {
        "ticker": ticker.upper(),
        "signal": signal,
        "hold_days": hold_days,
        "direction_mode": direction_mode,
        "window_days": (sorted_price_dates[-1] - sorted_price_dates[0]).days,
        "summary": {
            "gross": gross_summary,
            "net": net_summary,
            "costs_pct_per_trade": costs_pct,
        },
        "by_regime": by_regime,
        "walk_forward": walk_fwd,
        "trades": trades,
        "equity_curve": equity_curve,
    }


# Round-trip transaction-cost defaults by asset category, expressed in basis
# points (1 bp = 0.01%).  These approximate retail-broker reality across one
# full entry+exit.  Override per-request with ?costs_bps=N on the admin board.
#
#  - crypto:      ~10 bps taker fee + ~5 bps slippage, both sides ≈ 30 bps RT
#  - fx:          spread on EUR/USD ~0.7 pips ≈ 7-8 bps + retail markup → ~15 bps RT
#  - stocks:      0 commission retail, ~3 bps spread per side → ~6 bps RT
#  - etfs:        major ETFs trade tighter than single names → ~4 bps RT
#  - commodities: futures spread + commission → ~12 bps RT
#
# These are conservative — real fills on a small retail account may be worse;
# real fills on a market-making prop account would be better.  The point is
# to remove the cost-blind backtest artifact, not to pin to a specific broker.
_TICKER_COSTS_BPS_DEFAULT = {
    "crypto":      30,
    "fx":          15,
    "stocks":       6,
    "etfs":         4,
    "commodities": 12,
}

# In-memory cache for the admin backtest board.  Computing all 42 tickers
# synchronously takes ~13s on Railway (180d headlines + 180d prices per
# ticker, then trade simulation).  Results don't change minute-to-minute
# so a 1h TTL is fine.  Cache is process-local; survives within a Railway
# instance but resets on redeploy — acceptable for an admin tool.
_BACKTEST_BOARD_CACHE = {"key": None, "computed_at": None, "data": None}
_BACKTEST_BOARD_TTL_SECONDS = 3600


def _costs_pct_for(ticker: str, override_bps: int | None) -> float:
    """Return RT cost as a percentage (not bps).  override_bps wins if set."""
    bps = override_bps if override_bps is not None else \
          _TICKER_COSTS_BPS_DEFAULT.get(_category_for(ticker), 10)
    return bps / 100.0   # 30 bps → 0.30%


def _simulate_trades(
    daily_sentiment: dict,
    daily_price: dict,
    common: list,
    signal: str,
    hold_days: int,
    direction_mode: str = "momentum",
    threshold_s: float | None = None,
    threshold_p: float | None = None,
    shift_thresh: float | None = None,
    stop_loss_pct: float | None = None,
    take_profit_pct: float | None = None,
    size_pct: float = 100.0,
    donchian_n: int | None = None,
) -> list:
    """Shared trade-simulation core for get_backtest, _compact_backtest_summary
    and _regime_split_stats — the single place the divergence/shift signal
    rules and the entry/exit walk live now, replacing three near-duplicate
    copies of the same logic (former marker: BACKTEST_THRESHOLDS_DUPLICATED).

    Returns a list of raw per-trade dicts: entry_date, exit_date, entry_price,
    exit_price, gross_return_pct, sized_return_pct (gross scaled by
    size_pct/100 — equal to gross when size_pct=100, the default), regime
    (bull/bear/chop/unknown, by entry-day trailing trend), exit_reason
    ("hold_days"/"stop_loss"/"take_profit"). Callers aggregate, apply costs,
    and bucket as needed — this function only knows signal generation and
    trade mechanics.

    `direction_mode`: "momentum" (default) longs on bullish signals;
    "contrarian" longs on bearish signals instead (buy the panic). Both
    long-only so P&L stays directly comparable.

    `threshold_s`/`threshold_p`/`shift_thresh` override the divergence/shift
    signal-detection thresholds (defaults 0.02 / 0.5 / 0.05 when None —
    exactly the constants this logic always used).

    `stop_loss_pct`/`take_profit_pct` are OPTIONAL early-exit thresholds
    (e.g. 5.0 = a 5% adverse/favourable move from entry). When both are None
    — the only configuration the production alert gate / SignalQuality ever
    uses — the exit date is computed exactly as before this function existed:
    a straight jump to the first price on/after entry_date + hold_days. SL/TP
    only changes anything when a caller opts in, so this is a behaviour-
    preserving extraction for every existing caller.

    `size_pct` (0-100, default 100) scales each trade's contribution to
    compounding — the untraded remainder is implicitly flat cash. At the
    default 100 this is a no-op (sized_return_pct == gross_return_pct).

    `donchian_n` (default 20) is the lookback for the price-only "donchian"
    trend signal. Unlike divergence/shift it uses no sentiment at all, so it
    runs on every price date rather than the sentiment∩price intersection.

    NOTE on donchian fidelity: the strategy this signal is derived from is a
    *stateful* position — long from an upside break until the next downside
    break, trading only on state changes. This engine is discrete-trade
    (enter, hold `hold_days`, exit), so it re-enters while the trend state
    stays long and therefore pays more turnover than the continuous version.
    Larger `hold_days` tracks the original more closely; small values
    overstate costs. Same signal, different execution model.
    """
    sorted_price_dates = sorted(daily_price.keys())
    dn = donchian_n if donchian_n is not None else 20
    if signal == "donchian":
        # Needs price only, so the sentiment-intersection floor doesn't apply.
        if len(sorted_price_dates) < dn + 5:
            return []
    elif len(common) < 14:
        return []

    ts = threshold_s if threshold_s is not None else 0.02
    tp_thr = threshold_p if threshold_p is not None else 0.5
    st = shift_thresh if shift_thresh is not None else 0.05

    signal_series = {}
    if signal == "donchian":
        # Trend state: long once price breaks the trailing dn-day high, flat
        # once it breaks the low, carried forward in between. Emitted every
        # day (not just on the break) so the trade loop keeps re-entering
        # while the trend holds, rather than firing once and going quiet.
        state = None
        for i, d in enumerate(sorted_price_dates):
            if i < dn:
                continue
            window = [daily_price[x] for x in sorted_price_dates[i - dn:i]]
            px_d = daily_price[d]
            if px_d > max(window):
                state = "bullish"
            elif px_d < min(window):
                state = "bearish"
            if state:
                signal_series[d] = state
    elif signal == "divergence":
        for i in range(14, len(common) + 1):
            window = common[i - 14:i]
            p7, r7 = window[:7], window[7:]
            ps = sum(daily_sentiment[d] for d in p7) / 7
            rs = sum(daily_sentiment[d] for d in r7) / 7
            pp = sum(daily_price[d] for d in p7) / 7
            rp = sum(daily_price[d] for d in r7) / 7
            sc = rs - ps
            pc = (rp - pp) / pp * 100 if pp > 0 else 0
            if sc > ts and pc < -tp_thr:
                signal_series[common[i - 1]] = "bullish"
            elif sc < -ts and pc > tp_thr:
                signal_series[common[i - 1]] = "bearish"
    else:   # "shift"
        for i, d in enumerate(common):
            prior = [daily_sentiment[common[j]] for j in range(max(0, i - 7), i)]
            if len(prior) >= 3:
                shift = daily_sentiment[d] - sum(prior) / len(prior)
                if shift > st:
                    signal_series[d] = "bullish"
                elif shift < -st:
                    signal_series[d] = "bearish"

    # Long-only simulation, no overlap.  Entry on next available price after
    # signal day. Baseline exit is the first price on/after entry+hold_days
    # (window edge case: may fall outside `common`, which is intentional so a
    # signal firing near the end of a window doesn't get truncated). SL/TP,
    # when set, can only pull that exit EARLIER — never later — by scanning
    # the dates strictly between entry and the baseline exit.
    #
    # `entry_trigger` flips with direction_mode: momentum acts on bullish
    # signals (take the trend), contrarian acts on bearish signals (fade the
    # crash).
    entry_trigger = "bearish" if direction_mode == "contrarian" else "bullish"
    size_frac = max(0.0, min(size_pct, 100.0)) / 100.0

    trades = []
    in_trade_until = None
    for d in sorted(signal_series.keys()):
        if in_trade_until and d <= in_trade_until:
            continue
        if signal_series[d] != entry_trigger:
            continue
        entry_date = next((pd for pd in sorted_price_dates if pd > d), None)
        if not entry_date:
            continue
        entry_price = daily_price[entry_date]

        target = entry_date + timedelta(days=hold_days)
        baseline_exit_date = next((pd for pd in sorted_price_dates if pd >= target), sorted_price_dates[-1])

        exit_date, exit_price, exit_reason = baseline_exit_date, daily_price[baseline_exit_date], "hold_days"
        if stop_loss_pct is not None or take_profit_pct is not None:
            for pd in sorted_price_dates:
                if pd <= entry_date or pd > baseline_exit_date:
                    continue
                px = daily_price[pd]
                move_pct = (px - entry_price) / entry_price * 100
                if stop_loss_pct is not None and move_pct <= -abs(stop_loss_pct):
                    exit_date, exit_price, exit_reason = pd, px, "stop_loss"
                    break
                if take_profit_pct is not None and move_pct >= abs(take_profit_pct):
                    exit_date, exit_price, exit_reason = pd, px, "take_profit"
                    break

        gross_ret = (exit_price - entry_price) / entry_price * 100
        regime = _regime_for_date(daily_price, sorted_price_dates, entry_date) or "unknown"
        trades.append({
            "entry_date": entry_date,
            "exit_date": exit_date,
            "entry_price": entry_price,
            "exit_price": exit_price,
            "gross_return_pct": gross_ret,
            "sized_return_pct": gross_ret * size_frac,
            "regime": regime,
            "exit_reason": exit_reason,
        })
        in_trade_until = exit_date

    return trades


def _compact_backtest_summary(
    daily_sentiment: dict,
    daily_price: dict,
    common: list,
    signal: str,
    hold_days: int,
    costs_pct: float,
    direction_mode: str = "momentum",
    threshold_s: float | None = None,
    threshold_p: float | None = None,
    shift_thresh: float | None = None,
    stop_loss_pct: float | None = None,
    take_profit_pct: float | None = None,
    size_pct: float = 100.0,
):
    """Pure trade-sim + summary stats over a date window.  No equity curve,
    no per-trade list.  Returns a dict with both `gross` and `net` summaries,
    or None if the window can't generate any trades.

    The `net` block subtracts `costs_pct` (scaled by size_pct, since costs are
    only paid on the capital actually traded) from each trade's gross return
    BEFORE compounding — so the net total_return is the geometric truth, not
    just gross minus (n × costs).

    Trade simulation itself lives in `_simulate_trades` — this function just
    aggregates its output into gross/net stats blocks.
    """
    trades = _simulate_trades(
        daily_sentiment, daily_price, common, signal, hold_days,
        direction_mode=direction_mode,
        threshold_s=threshold_s, threshold_p=threshold_p, shift_thresh=shift_thresh,
        stop_loss_pct=stop_loss_pct, take_profit_pct=take_profit_pct, size_pct=size_pct,
    )
    if not trades:
        return None

    size_frac = max(0.0, min(size_pct, 100.0)) / 100.0
    costs_sized = costs_pct * size_frac

    def _stats(returns):
        n = len(returns)
        winning = sum(1 for r in returns if r > 0)
        compounded = 100.0
        for r in returns:
            compounded *= (1 + r / 100)
        return {
            "trades": n,
            "win_rate": round(winning / n, 3),
            "avg_return_pct": round(sum(returns) / n, 2),
            "total_return_pct": round(compounded - 100, 2),
        }

    sized_returns = [t["sized_return_pct"] for t in trades]
    return {
        "gross": _stats(sized_returns),
        "net": _stats([r - costs_sized for r in sized_returns]),
        "costs_pct_per_trade": costs_pct,
    }


# ---------------------------------------------------------------------------
# Backtest depth helpers — walk-forward + regime tagging
# ---------------------------------------------------------------------------
# A single IS/OOS split is one number that can luck out on a friendly regime.
# Walk-forward slides a fixed-size test window through history so we get N
# stability points instead.  Regime tagging buckets trade returns by the
# trailing 60-day market trend so a strategy that's positive on average but
# bleeds in bears can't hide behind the average.
#
# Neither feature retrains anything — the strategy thresholds (THRESHOLD_S,
# THRESHOLD_P, SHIFT_THRESH) are static.  We're measuring stability of a
# fixed rule across time, not optimising it.

# Regime definition: log-return slope over `lookback` days, annualised.
# We classify a day as bull/bear/chop based on the trailing trend, then tag
# each TRADE by its entry-day regime.  Thresholds are deliberately generous
# (±15% annualised) so most days fall into bull/bear, not chop.
_REGIME_LOOKBACK_DAYS  = 60
_REGIME_BULL_THRESHOLD =  0.15    # annualised log-return
_REGIME_BEAR_THRESHOLD = -0.15


def _regime_for_date(daily_price: dict, sorted_price_dates: list, d) -> str | None:
    """Classify date `d` as 'bull'/'bear'/'chop' based on trailing 60d trend.

    Returns None if we don't have enough lookback (early window edge).  We use
    log returns so the threshold is scale-free across BTC (£70k) and DOGE (£0.05);
    the same +15% annualised drift means the same thing on both.
    """
    if d not in daily_price:
        return None
    end_idx = sorted_price_dates.index(d) if d in sorted_price_dates else None
    if end_idx is None or end_idx < _REGIME_LOOKBACK_DAYS:
        return None
    start_date = sorted_price_dates[end_idx - _REGIME_LOOKBACK_DAYS]
    start_p = daily_price[start_date]
    end_p   = daily_price[d]
    if start_p <= 0 or end_p <= 0:
        return None
    days = (d - start_date).days or 1
    # log-return over the lookback, annualised to 252 trading-day equivalents
    log_ret = math.log(end_p / start_p)
    annualised = log_ret * (252 / days)
    if annualised >= _REGIME_BULL_THRESHOLD:
        return "bull"
    if annualised <= _REGIME_BEAR_THRESHOLD:
        return "bear"
    return "chop"


def _regime_split_stats(
    daily_sentiment: dict,
    daily_price: dict,
    common: list,
    signal: str,
    hold_days: int,
    costs_pct: float,
    direction_mode: str = "momentum",
    threshold_s: float | None = None,
    threshold_p: float | None = None,
    shift_thresh: float | None = None,
    stop_loss_pct: float | None = None,
    take_profit_pct: float | None = None,
    size_pct: float = 100.0,
) -> dict | None:
    """Bucket _simulate_trades' output by each trade's entry-day regime so
    the per-regime net stats are visible.

    Returns {'bull': {...}, 'bear': {...}, 'chop': {...}} where each value is
    a stats dict like the `net` block of _compact_backtest_summary, or None
    if no trades fired in that regime.  Returns None overall if the window
    can't generate any trades at all (matches _compact_backtest_summary).
    """
    trades = _simulate_trades(
        daily_sentiment, daily_price, common, signal, hold_days,
        direction_mode=direction_mode,
        threshold_s=threshold_s, threshold_p=threshold_p, shift_thresh=shift_thresh,
        stop_loss_pct=stop_loss_pct, take_profit_pct=take_profit_pct, size_pct=size_pct,
    )
    if not trades:
        return None

    size_frac = max(0.0, min(size_pct, 100.0)) / 100.0
    costs_sized = costs_pct * size_frac

    buckets = {"bull": [], "bear": [], "chop": [], "unknown": []}
    for t in trades:
        buckets[t["regime"]].append(t["sized_return_pct"])

    def _stats(returns):
        if not returns:
            return None
        n = len(returns)
        winning = sum(1 for r in returns if r > 0)
        compounded = 100.0
        for r in returns:
            compounded *= (1 + (r - costs_sized) / 100)
        return {
            "trades": n,
            "win_rate": round(winning / n, 3),
            "avg_return_pct": round(sum(returns) / n, 2),
            "total_return_pct": round(compounded - 100, 2),
        }

    return {regime: _stats(rs) for regime, rs in buckets.items() if rs}


def _walk_forward(
    daily_sentiment: dict,
    daily_price: dict,
    common: list,
    signal: str,
    hold_days: int,
    costs_pct: float,
    direction_mode: str = "momentum",
    window_days: int = 45,
    step_days: int = 15,
    threshold_s: float | None = None,
    threshold_p: float | None = None,
    shift_thresh: float | None = None,
    stop_loss_pct: float | None = None,
    take_profit_pct: float | None = None,
    size_pct: float = 100.0,
) -> dict | None:
    """Slide a fixed-size test window through `common` and report per-fold net
    stats + stability summary.

    Unlike train/test ML walk-forward, we don't retrain anything: thresholds
    are static, we're measuring stability of a fixed rule across regimes.
    A flat-positive ribbon across folds is the credibility signal; alternating
    +30% / -25% folds means the edge depends on which window you start from.

    `window_days` must be ≥ 30 — anything shorter and the signal-detection
    14-day burn-in dominates.  `step_days` controls overlap; step < window
    means folds share data (typical), step ≥ window means disjoint.

    Returns None if we can't fit even one fold.
    """
    if len(common) < window_days:
        return None
    window_days = max(30, window_days)
    step_days   = max(1, step_days)

    folds = []
    fold_returns = []
    i = 0
    while i + window_days <= len(common):
        fold_window = common[i : i + window_days]
        fold = _compact_backtest_summary(
            daily_sentiment, daily_price, fold_window,
            signal, hold_days, costs_pct, direction_mode,
            threshold_s=threshold_s, threshold_p=threshold_p, shift_thresh=shift_thresh,
            stop_loss_pct=stop_loss_pct, take_profit_pct=take_profit_pct, size_pct=size_pct,
        )
        if fold is not None:
            folds.append({
                "start": str(fold_window[0]),
                "end":   str(fold_window[-1]),
                "net":   fold["net"],
                "gross": fold["gross"],
            })
            fold_returns.append(fold["net"]["total_return_pct"])
        else:
            # Track empty folds too — a strategy that fires nothing for 3
            # consecutive folds is also a stability signal.
            folds.append({
                "start": str(fold_window[0]),
                "end":   str(fold_window[-1]),
                "net":   None,
                "gross": None,
            })
        i += step_days

    if not fold_returns:
        return {"folds": folds, "stability": None}

    arr = np.array(fold_returns)
    pos_folds = int((arr > 0).sum())
    stability = {
        "fold_window_days": window_days,
        "fold_step_days":   step_days,
        "folds_total":      len(folds),
        "folds_with_trades": len(fold_returns),
        "folds_positive":   pos_folds,
        "folds_negative":   len(fold_returns) - pos_folds,
        "pct_folds_positive": round(pos_folds / len(fold_returns), 3) if fold_returns else 0,
        "mean_net_return_pct": round(float(arr.mean()), 2),
        "std_net_return_pct":  round(float(arr.std()), 2) if len(arr) >= 2 else 0.0,
        "best_fold_pct":  round(float(arr.max()), 2),
        "worst_fold_pct": round(float(arr.min()), 2),
    }
    return {"folds": folds, "stability": stability}


def _build_daily_series(headlines, prices):
    """Build the (daily_sentiment, daily_price, common_dates) triple used by
    every backtest variant.  Pulled out so admin-board doesn't redo the work
    three times per ticker."""
    daily = defaultdict(lambda: {"scores": [], "weights": []})
    for h in headlines:
        if abs(h.sentiment_score) < 0.05:
            continue
        d = h.published_at.date()
        daily[d]["scores"].append(h.sentiment_score)
        daily[d]["weights"].append(abs(h.sentiment_score))

    daily_sentiment = {}
    for d, v in daily.items():
        if not v["scores"]:
            continue
        w_sum = sum(v["weights"])
        daily_sentiment[d] = sum(s * w for s, w in zip(v["scores"], v["weights"])) / w_sum if w_sum else 0

    daily_price = {p.date.date(): p.close_price for p in prices}
    common = sorted(set(daily_sentiment.keys()) & set(daily_price.keys()))
    return daily_sentiment, daily_price, common


# ---------------------------------------------------------------------------
# Signal-quality refresh — writes the SignalQuality gate consulted by check_alerts
# ---------------------------------------------------------------------------
# Runs the same helpers as /admin/backtest-board but pinned to the production
# alert config (shift signal, 7d hold, momentum, default per-category costs).
# Writes one SignalQuality row per ticker.  Registered as a daily scheduler job
# so alerts always fire against evidence <=24h old, and re-run on startup if
# the table is empty (first deploy after this feature ships).
#
# Not exposed as an endpoint — admin can force a refresh via
# POST /admin/signal-quality/refresh (below), but the scheduler is the normal
# operator.  Deliberately sequential (not concurrent) — 42 tickers times ~1s
# each is under a minute and avoids DB session juggling.

def _run_signal_quality_refresh() -> dict:
    """Compute + upsert SignalQuality for every tracked ticker.

    Returns a summary dict with per-ticker outcomes so the admin endpoint can
    show what changed.  Callers get their own SessionLocal so the function can
    be invoked from both the scheduler thread and a FastAPI BackgroundTask.
    """
    from sqlalchemy import func as _f  # noqa: F401 — kept for parity with other refreshers
    all_tickers = list(TICKERS) + [t for t in BACKGROUND_TICKERS if t not in TICKERS]

    # Production alert config, pinned.  Change here + on the alert side
    # together — mismatched configs would gate the wrong strategy.
    SIGNAL = "shift"
    HOLD_DAYS = 7
    DIRECTION_MODE = "momentum"

    since = datetime.utcnow() - timedelta(days=180)
    db = SessionLocal()
    outcomes = {}
    try:
        for t in all_tickers:
            try:
                costs_pct = _costs_pct_for(t, None)
                headlines = news_headlines(db).filter(
                    models.Headline.ticker == t,
                    models.Headline.published_at >= since,
                ).order_by(models.Headline.published_at).all()
                prices = db.query(models.Price).filter(
                    models.Price.ticker == t,
                    models.Price.date >= since,
                ).order_by(models.Price.date).all()

                if len(headlines) < 20 or len(prices) < 30:
                    _upsert_signal_quality(db, t, gate_ok=False,
                        reason=f"Insufficient data ({len(headlines)} headlines, {len(prices)} prices)",
                    )
                    outcomes[t] = "insufficient data"
                    continue

                daily_sentiment, daily_price, common = _build_daily_series(headlines, prices)
                if len(common) < 20:
                    _upsert_signal_quality(db, t, gate_ok=False,
                        reason=f"Only {len(common)} overlapping day-pairs (need 20)",
                    )
                    outcomes[t] = "insufficient overlap"
                    continue

                # 2/3 IS · 1/3 OOS — same split as the admin board.
                split = (len(common) * 2) // 3
                oos_window = common[split:]

                oos = _compact_backtest_summary(
                    daily_sentiment, daily_price, oos_window,
                    SIGNAL, HOLD_DAYS, costs_pct, DIRECTION_MODE,
                )
                full = _compact_backtest_summary(
                    daily_sentiment, daily_price, common,
                    SIGNAL, HOLD_DAYS, costs_pct, DIRECTION_MODE,
                )
                wf = _walk_forward(
                    daily_sentiment, daily_price, common,
                    SIGNAL, HOLD_DAYS, costs_pct, DIRECTION_MODE,
                )

                oos_net = oos["net"]["total_return_pct"] if oos else None
                wf_stab = wf.get("stability") if wf else None
                wf_pct  = wf_stab["pct_folds_positive"] if wf_stab else None

                # Both gates must clear.  Missing values = gate fails with the
                # specific missing-piece as the reason.
                if oos_net is None:
                    reason = "No OOS trades — strategy didn't fire in test window"
                    passed = False
                elif oos_net <= _SIGNAL_QUALITY_MIN_OOS_NET_PCT:
                    reason = f"OOS net {oos_net:+.2f}% ≤ {_SIGNAL_QUALITY_MIN_OOS_NET_PCT:+.2f}%"
                    passed = False
                elif wf_pct is None:
                    reason = "No walk-forward folds — window too short"
                    passed = False
                elif wf_pct < _SIGNAL_QUALITY_MIN_WF_POS_RATIO:
                    reason = f"WF positive ratio {wf_pct:.2f} < {_SIGNAL_QUALITY_MIN_WF_POS_RATIO:.2f}"
                    passed = False
                else:
                    reason = f"Passed (OOS net {oos_net:+.2f}%, WF {wf_stab['folds_positive']}/{wf_stab['folds_with_trades']})"
                    passed = True

                _upsert_signal_quality(
                    db, t,
                    gate_ok=passed,
                    oos_net_pct=oos_net,
                    wf_pct_folds_positive=wf_pct,
                    wf_folds_total=(wf_stab or {}).get("folds_with_trades"),
                    wf_folds_positive=(wf_stab or {}).get("folds_positive"),
                    n_trades_full=(full or {}).get("gross", {}).get("trades"),
                    reason=reason,
                )
                outcomes[t] = "pass" if passed else "fail"
            except Exception as e:
                # Never let one ticker crash the whole refresh — log + continue.
                # A ticker with no row keeps whatever it had; check_alerts will
                # still consult that (possibly stale) row until the next pass.
                db.rollback()
                outcomes[t] = f"error: {e}"
                print(f"[SIGNAL-QUALITY] {t}: error — {e}")
        db.commit()
    finally:
        db.close()

    passed = sum(1 for v in outcomes.values() if v == "pass")
    failed = sum(1 for v in outcomes.values() if v == "fail")
    print(f"[SIGNAL-QUALITY] refresh done — {passed} pass, {failed} fail, "
          f"{len(outcomes) - passed - failed} other")
    return {"passed": passed, "failed": failed, "outcomes": outcomes}


def _upsert_signal_quality(db: Session, ticker: str, **fields) -> None:
    """Insert-or-update the SignalQuality row for `ticker`."""
    row = db.query(models.SignalQuality).filter(
        models.SignalQuality.ticker == ticker
    ).first()
    fields.setdefault("computed_at", datetime.utcnow())
    if row is None:
        db.add(models.SignalQuality(ticker=ticker, **fields))
    else:
        for k, v in fields.items():
            setattr(row, k, v)


@app.get("/admin/backtest-board")
def admin_backtest_board(
    signal: str = "shift",
    hold_days: int = 7,
    costs_bps: int | None = None,
    direction_mode: str = "momentum",
    wf_window: int = 45,
    wf_step:   int = 15,
    refresh: bool = False,
    db: Session = Depends(get_db),
    admin=Depends(require_super_admin),
):
    """Per-ticker backtest leaderboard with in-sample / out-of-sample split
    and transaction-cost-adjusted returns.

    For each tracked ticker we compute three backtest windows:
      • full  — all 180d of history we have
      • IS    — first 2/3 of common dates (the "developer's view")
      • OOS   — last 1/3 of common dates (what the thresholds never saw
                when they were originally chosen)

    For each window, we report both `gross` and `net` summary stats.  `net`
    subtracts a per-trade round-trip cost (default by asset category; override
    with ?costs_bps=N to stress-test).  The headline number to look at is
    `oos.net.total_return_pct` — if that's positive, the edge probably
    survives a regime change AND transaction costs.  If it's negative, the
    backtest looks great in-sample because the thresholds happened to suit
    that window, and the strategy is unlikely to make money in production.

    Default sort is `oos.net.total_return_pct` descending — the most honest
    number we can compute leads.  Tickers without enough OOS data fall back
    to gross full ranking so they still show up.

    `?costs_bps=N` overrides ALL categories' costs with a single N value;
    useful for sensitivity analysis ("what if my real fills are 50 bps RT?").

    `?direction_mode=momentum` (default) — long on bullish signals, current
    behaviour.  `?direction_mode=contrarian` flips to long-on-bearish (buy
    the panic).  Same P&L math, same cost model — only the entry trigger
    changes.  Crypto rows turning positive under contrarian would tell you
    sentiment is a fade indicator there, not a follow indicator.

    `?refresh=true` bypasses the 1-hour cache.  The cache is keyed on the
    full (signal, hold_days, costs_bps, direction_mode) tuple so toggling
    any one re-runs cleanly without nuking the others.
    """
    if signal not in ("shift", "divergence"):
        raise HTTPException(status_code=400, detail="signal must be 'shift' or 'divergence'")
    if direction_mode not in ("momentum", "contrarian"):
        raise HTTPException(status_code=400, detail="direction_mode must be 'momentum' or 'contrarian'")
    hold_days = max(1, min(hold_days, 30))
    if costs_bps is not None:
        costs_bps = max(0, min(costs_bps, 500))   # 5% RT is already absurd
    wf_window = max(30, min(wf_window, 180))      # any narrower and the 14d burn-in dominates
    wf_step   = max(5,  min(wf_step,    90))

    cache_key = (signal, hold_days, costs_bps, direction_mode, wf_window, wf_step)
    now = datetime.utcnow()
    cached = _BACKTEST_BOARD_CACHE
    if (not refresh
        and cached.get("key") == cache_key
        and cached.get("computed_at")
        and (now - cached["computed_at"]).total_seconds() < _BACKTEST_BOARD_TTL_SECONDS):
        return cached["data"]

    since = datetime.utcnow() - timedelta(days=180)
    all_tickers = list(TICKERS) + [t for t in BACKGROUND_TICKERS if t not in TICKERS]
    rows = []

    for t in all_tickers:
        try:
            headlines = news_headlines(db).filter(
                models.Headline.ticker == t,
                models.Headline.published_at >= since,
            ).order_by(models.Headline.published_at).all()
            prices = db.query(models.Price).filter(
                models.Price.ticker == t,
                models.Price.date >= since,
            ).order_by(models.Price.date).all()

            if len(headlines) < 20 or len(prices) < 30:
                rows.append({
                    "ticker": t, "category": _category_for(t),
                    "full": None, "in_sample": None, "out_of_sample": None,
                    "costs_pct_per_trade": _costs_pct_for(t, costs_bps),
                    "message": "Not enough data",
                })
                continue

            daily_sentiment, daily_price, common = _build_daily_series(headlines, prices)
            if len(common) < 20:
                rows.append({
                    "ticker": t, "category": _category_for(t),
                    "full": None, "in_sample": None, "out_of_sample": None,
                    "costs_pct_per_trade": _costs_pct_for(t, costs_bps),
                    "message": "Not enough overlapping data",
                })
                continue

            # 2/3 IS, 1/3 OOS — conventional split.  We don't slide the boundary
            # because the thresholds are static, so any split point works the
            # same way.  For sliding-window stability, see `walk_forward` below.
            split = (len(common) * 2) // 3
            is_window  = common[:split]
            oos_window = common[split:]
            costs_pct  = _costs_pct_for(t, costs_bps)

            full_summary = _compact_backtest_summary(
                daily_sentiment, daily_price, common, signal, hold_days, costs_pct, direction_mode)
            is_summary   = _compact_backtest_summary(
                daily_sentiment, daily_price, is_window, signal, hold_days, costs_pct, direction_mode)
            oos_summary  = _compact_backtest_summary(
                daily_sentiment, daily_price, oos_window, signal, hold_days, costs_pct, direction_mode)
            by_regime    = _regime_split_stats(
                daily_sentiment, daily_price, common, signal, hold_days, costs_pct, direction_mode)
            walk_fwd     = _walk_forward(
                daily_sentiment, daily_price, common, signal, hold_days, costs_pct, direction_mode,
                window_days=wf_window, step_days=wf_step)

            rows.append({
                "ticker": t, "category": _category_for(t),
                "full": full_summary,
                "in_sample": is_summary,
                "out_of_sample": oos_summary,
                "by_regime":    by_regime,
                "walk_forward": walk_fwd,
                "costs_pct_per_trade": costs_pct,
                "window_days": (max(common) - min(common)).days if common else 0,
            })
        except Exception as e:
            rows.append({
                "ticker": t, "category": _category_for(t),
                "full": None, "in_sample": None, "out_of_sample": None,
                "error": str(e),
            })

    # Sort by OOS net total return desc — the most honest single number.
    # Tickers with no OOS sink to the bottom but stay visible so it's obvious
    # which assets are still data-starved.
    def _oos_net_key(r):
        try:    return r["out_of_sample"]["net"]["total_return_pct"]
        except (KeyError, TypeError): return None
    rows.sort(key=lambda r: (_oos_net_key(r) is None, -(_oos_net_key(r) or 0)))

    response = {
        "computed_at": now.isoformat() + "Z",
        "signal": signal,
        "hold_days": hold_days,
        "direction_mode": direction_mode,
        "costs_bps_override": costs_bps,
        "costs_defaults_by_category_bps": _TICKER_COSTS_BPS_DEFAULT,
        "split_ratio": "2/3 IS · 1/3 OOS",
        "walk_forward_params": {"window_days": wf_window, "step_days": wf_step},
        "regime_thresholds": {
            "lookback_days": _REGIME_LOOKBACK_DAYS,
            "bull_min_annualised": _REGIME_BULL_THRESHOLD,
            "bear_max_annualised": _REGIME_BEAR_THRESHOLD,
        },
        "rows": rows,
    }
    _BACKTEST_BOARD_CACHE.update({
        "key": cache_key, "computed_at": now, "data": response,
    })
    return response


@app.get("/admin/signal-quality")
def admin_signal_quality(
    db: Session = Depends(get_db),
    admin=Depends(require_super_admin),
):
    """Inspect the current SignalQuality gate state per ticker.

    Returns every tracked ticker's most-recent snapshot: whether the gate
    passed, the OOS-net-per-cent and walk-forward positive-fold ratio it
    passed/failed on, and a human-readable `reason`.  Sorted with passing
    tickers first (by OOS-net descending) so the "why isn't my alert
    firing?" investigation goes fastest.

    Read-only — the daily scheduler writes.  Trigger a manual refresh via
    POST /admin/signal-quality/refresh if you need fresher numbers.
    """
    rows = db.query(models.SignalQuality).all()
    out = []
    for r in rows:
        out.append({
            "ticker": r.ticker,
            "gate_ok": bool(r.gate_ok),
            "oos_net_pct": r.oos_net_pct,
            "wf_pct_folds_positive": r.wf_pct_folds_positive,
            "wf_folds_total": r.wf_folds_total,
            "wf_folds_positive": r.wf_folds_positive,
            "n_trades_full": r.n_trades_full,
            "reason": r.reason,
            "computed_at": r.computed_at.isoformat() + "Z" if r.computed_at else None,
        })
    # Passing tickers first; among each group sort by OOS net desc so the
    # sharpest edges lead.  A gate_ok=True with oos_net_pct=None can't happen
    # (see the "No OOS trades" path in _run_signal_quality_refresh), but we
    # guard anyway to keep the sort deterministic if that ever changes.
    out.sort(key=lambda r: (
        not r["gate_ok"],
        -(r["oos_net_pct"] if r["oos_net_pct"] is not None else -1e9),
    ))
    return {
        "computed_at": datetime.utcnow().isoformat() + "Z",
        "gate_thresholds": {
            "min_oos_net_pct":       _SIGNAL_QUALITY_MIN_OOS_NET_PCT,
            "min_wf_pos_fold_ratio": _SIGNAL_QUALITY_MIN_WF_POS_RATIO,
        },
        "passing": sum(1 for r in out if r["gate_ok"]),
        "failing": sum(1 for r in out if not r["gate_ok"]),
        "rows": out,
    }


@app.post("/admin/signal-quality/refresh")
def admin_signal_quality_refresh(
    background_tasks: BackgroundTasks,
    admin=Depends(require_super_admin),
):
    """Force a synchronous recompute of every ticker's SignalQuality row.

    Queued as a BackgroundTask so the HTTP call returns immediately — the
    actual refresh takes 30-60s for all 42 tickers.  Log lines land in the
    Railway console under [SIGNAL-QUALITY].
    """
    background_tasks.add_task(_run_signal_quality_refresh)
    return {"message": "Signal-quality refresh queued — check logs for progress"}


@app.post("/admin/keys/mint-unlimited")
def admin_mint_unlimited_key(
    email: str,
    rotate: bool = False,
    db: Session = Depends(get_db),
    admin=Depends(require_super_admin),
):
    """Mint (or upgrade) an unlimited API key for `email`.

    Behaviour:
      • No existing key for the email → generate a fresh one, mark unlimited,
        return the raw value (only chance to see it — we only store the hash).
      • Existing key + rotate=False → flip `unlimited=True` in place and return
        just the prefix.  The raw key can't be recovered — the owner should
        already have it.  Use this to grant unlimited to someone whose key is
        already deployed.
      • Existing key + rotate=True → rotate the raw value, mark unlimited,
        return the new raw value.  Old key stops working immediately.

    All variants: `active=True`, `stripe_customer_id/subscription_id` left
    untouched (so a paying user's Stripe link isn't nuked when they get a
    dogfood upgrade), `monthly_allowance` unchanged (irrelevant while
    unlimited is on, but preserved so removing the flag restores previous
    limits cleanly).

    Guarded by require_super_admin — Supabase JWT for an email on the
    ADMIN_EMAILS allow-list, same gate as the backtest board.
    """
    email = (email or "").strip().lower()
    if not email:
        raise HTTPException(status_code=400, detail="email is required")

    existing = db.query(models.APIKey).filter(models.APIKey.email == email).first()

    if existing is None:
        raw = _make_key()
        row = models.APIKey(
            email=email,
            key_hash=_hash_key(raw),
            key_prefix=raw[:12],   # sfx_ + first 8 hex chars
            free_calls=0,
            monthly_allowance=0,
            unlimited=True,
            active=True,
        )
        db.add(row)
        db.commit()
        return {
            "message": f"Minted new unlimited key for {email}",
            "email": email,
            "key": raw,               # only returned once — store it now
            "key_prefix": row.key_prefix,
            "unlimited": True,
            "note": "Save the `key` value — it is not recoverable from the DB.",
        }

    if not rotate:
        existing.unlimited = True
        existing.active = True
        db.commit()
        return {
            "message": f"Upgraded existing key for {email} to unlimited",
            "email": email,
            "key_prefix": existing.key_prefix,
            "unlimited": True,
            "note": (
                "Raw key value not returned — owner already has it. "
                "Pass ?rotate=true if they've lost it and need a new one."
            ),
        }

    # rotate=True: replace the raw value, mark unlimited, return the new raw
    raw = _make_key()
    existing.key_hash  = _hash_key(raw)
    existing.key_prefix = raw[:12]
    existing.unlimited = True
    existing.active    = True
    db.commit()
    return {
        "message": f"Rotated + marked unlimited for {email}",
        "email": email,
        "key": raw,
        "key_prefix": existing.key_prefix,
        "unlimited": True,
        "note": "Old key value has been invalidated. Save the new `key` — not recoverable.",
    }


@app.get("/admin/track-record")
def admin_track_record(
    days: int = 90,
    db: Session = Depends(get_db),
    admin=Depends(require_super_admin),
):
    """Live track record of every alert that fired, vs. its eventual outcome.

    Aggregates the AlertOutcome table.  Unsettled rows (alerts where the hold
    period hasn't elapsed yet) are reported separately and excluded from
    return/win-rate math — including them would bias toward whatever the
    most-recent regime is.

    Powers the future public /track-record page; right now it's the admin
    answer to "is the trade-card strategy actually working in real life,
    not just in backtests?".  Backtest uses 180d of historical data —
    track record uses ONLY alerts that actually fired through the system.
    """
    days = max(7, min(days, 365))
    since = datetime.utcnow() - timedelta(days=days)

    outcomes = db.query(models.AlertOutcome).filter(
        models.AlertOutcome.fired_at >= since,
    ).order_by(models.AlertOutcome.fired_at.desc()).all()

    settled = [o for o in outcomes if o.settled and o.return_pct is not None]
    pending = [o for o in outcomes if not o.settled]

    def _aggregate(rows):
        """Win rate + compounded return + avg return for a slice of settled rows."""
        if not rows:
            return {"count": 0, "win_rate": None, "avg_return_pct": None, "total_return_pct": None}
        rets = [r.return_pct for r in rows]
        wins = sum(1 for r in rets if r > 0)
        compounded = 100.0
        for r in rets:
            compounded *= (1 + r / 100)
        return {
            "count": len(rows),
            "win_rate": round(wins / len(rows), 3),
            "avg_return_pct": round(sum(rets) / len(rets), 2),
            "total_return_pct": round(compounded - 100, 2),
        }

    by_direction = {
        "LONG":  _aggregate([o for o in settled if o.direction == "LONG"]),
        "SHORT": _aggregate([o for o in settled if o.direction == "SHORT"]),
    }
    by_confidence = {
        "high":   _aggregate([o for o in settled if o.confidence == "high"]),
        "medium": _aggregate([o for o in settled if o.confidence == "medium"]),
        "low":    _aggregate([o for o in settled if o.confidence == "low"]),
    }
    by_ticker = {}
    for o in settled:
        by_ticker.setdefault(o.ticker, []).append(o)
    by_ticker_agg = {t: _aggregate(rows) for t, rows in by_ticker.items()}

    # Recent outcomes table — for the admin UI to render a "last 25" list.
    recent = []
    for o in outcomes[:25]:
        recent.append({
            "id": o.id,
            "ticker": o.ticker,
            "direction": o.direction,
            "confidence": o.confidence,
            "hold_days": o.hold_days,
            "fired_at": o.fired_at.isoformat() + "Z" if o.fired_at else None,
            "entry_price": o.entry_price,
            "settled": o.settled,
            "exit_at": o.exit_at.isoformat() + "Z" if o.exit_at else None,
            "exit_price": o.exit_price,
            "return_pct": o.return_pct,
        })

    return {
        "window_days": days,
        "overall": _aggregate(settled),
        "pending_count": len(pending),
        "by_direction": by_direction,
        "by_confidence": by_confidence,
        "by_ticker": by_ticker_agg,
        "recent": recent,
    }


@app.get("/track-record")
def public_track_record(days: int = 90, db: Session = Depends(get_db)):
    """Public, no-auth version of the alert outcome track record.

    Same aggregation as /admin/track-record but the recent-trades list strips
    user_id / email / alert_id — these would leak who set which alert.  Designed
    as the conversion surface: a visitor lands on /track-record, sees the
    headline win rate and total return, and signs up.  Cached at the CDN via
    the public-data Cache-Control rule (added to _PUBLIC_GET_PATHS).

    Reuses the same window-clamp (7..365d) and the same "settled only counts"
    convention as the admin endpoint, so the two pages can never disagree on
    the headline number.
    """
    days = max(7, min(days, 365))
    since = datetime.utcnow() - timedelta(days=days)

    outcomes = db.query(models.AlertOutcome).filter(
        models.AlertOutcome.fired_at >= since,
    ).order_by(models.AlertOutcome.fired_at.desc()).all()

    settled = [o for o in outcomes if o.settled and o.return_pct is not None]
    pending = [o for o in outcomes if not o.settled]

    def _aggregate(rows):
        if not rows:
            return {"count": 0, "win_rate": None, "avg_return_pct": None, "total_return_pct": None}
        rets = [r.return_pct for r in rows]
        wins = sum(1 for r in rets if r > 0)
        compounded = 100.0
        for r in rets:
            compounded *= (1 + r / 100)
        return {
            "count": len(rows),
            "win_rate": round(wins / len(rows), 3),
            "avg_return_pct": round(sum(rets) / len(rets), 2),
            "total_return_pct": round(compounded - 100, 2),
        }

    by_direction = {
        "LONG":  _aggregate([o for o in settled if o.direction == "LONG"]),
        "SHORT": _aggregate([o for o in settled if o.direction == "SHORT"]),
    }
    by_confidence = {
        "high":   _aggregate([o for o in settled if o.confidence == "high"]),
        "medium": _aggregate([o for o in settled if o.confidence == "medium"]),
        "low":    _aggregate([o for o in settled if o.confidence == "low"]),
    }
    by_ticker_map = {}
    for o in settled:
        by_ticker_map.setdefault(o.ticker, []).append(o)
    # Sorted list (best win rate first) is more useful to a visitor than a dict
    # — they want to see "which ticker is this working on?".  Tie-break by sample
    # size so a 1-of-1 100% ticker doesn't lead over a 7-of-10.
    by_ticker_rows = sorted(
        ({"ticker": t, "category": _category_for(t), **_aggregate(rows)} for t, rows in by_ticker_map.items()),
        key=lambda r: (r["win_rate"] is None, -(r["win_rate"] or 0), -(r["count"] or 0)),
    )

    # Recent 25 settled trades — public-safe fields only.  Unsettled rows are
    # excluded; the still-open count is exposed separately so the page can show
    # "N trades currently open" without leaking individual entries.
    recent_public = [
        {
            "ticker": o.ticker,
            "direction": o.direction,
            "confidence": o.confidence,
            "hold_days": o.hold_days,
            "fired_at": o.fired_at.isoformat() + "Z" if o.fired_at else None,
            "exit_at": o.exit_at.isoformat() + "Z" if o.exit_at else None,
            "entry_price": o.entry_price,
            "exit_price": o.exit_price,
            "return_pct": o.return_pct,
        }
        for o in outcomes if o.settled and o.return_pct is not None
    ][:25]

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "window_days": days,
        "overall": _aggregate(settled),
        "pending_count": len(pending),
        "by_direction": by_direction,
        "by_confidence": by_confidence,
        "by_ticker": by_ticker_rows,
        "recent": recent_public,
    }


@app.get("/headline-impact/{ticker}")
def get_headline_impact(ticker: str, days: int = 90, limit: int = 20, db: Session = Depends(get_db)):
    days = max(7, min(days, 365))
    limit = max(5, min(limit, 100))
    since = datetime.utcnow() - timedelta(days=days + 2)  # +2 to ensure next-day price exists

    headlines = news_headlines(db).filter(
        models.Headline.ticker == ticker.upper(),
        models.Headline.published_at >= since,
        models.Headline.sentiment_score.isnot(None)
    ).order_by(models.Headline.published_at).all()

    prices = db.query(models.Price).filter(
        models.Price.ticker == ticker.upper(),
        models.Price.date >= since
    ).order_by(models.Price.date).all()

    if not headlines or len(prices) < 2:
        return {"ticker": ticker.upper(), "days": days, "total_analysed": 0, "headlines": [], "summary": None}

    price_by_date = {p.date.date(): p.close_price for p in prices}
    sorted_price_dates = sorted(price_by_date.keys())

    # Precompute next-day return for each price date
    daily_return = {}
    for i in range(len(sorted_price_dates) - 1):
        d = sorted_price_dates[i]
        nd = sorted_price_dates[i + 1]
        prev = price_by_date[d]
        if prev and prev > 0:
            daily_return[d] = round((price_by_date[nd] - prev) / prev * 100, 2)

    results = []
    for h in headlines:
        if abs(h.sentiment_score) < 0.1:
            continue
        h_date = h.published_at.date()

        # Find the most recent price date on or before this headline
        price_date = max((d for d in price_by_date if d <= h_date), default=None)
        if price_date is None or price_date not in daily_return:
            continue

        next_ret = daily_return[price_date]
        if abs(next_ret) < 0.5:
            continue

        impact = abs(h.sentiment_score) * abs(next_ret)

        sent_positive = h.sentiment_score > 0
        price_up = next_ret > 0
        alignment = "confirmed" if sent_positive == price_up else "contrarian"

        results.append({
            "id": h.id,
            "title": h.title,
            "source": h.source,
            "url": h.url,
            "published_at": h.published_at.isoformat(),
            "sentiment_score": round(h.sentiment_score, 3),
            "sentiment_label": h.sentiment_label,
            "next_day_return_pct": next_ret,
            "impact_score": round(impact, 3),
            "alignment": alignment,
        })

    results.sort(key=lambda x: x["impact_score"], reverse=True)
    top = results[:limit]

    confirmed = sum(1 for r in top if r["alignment"] == "confirmed")
    contrarian = len(top) - confirmed
    confirmed_pct = round(confirmed / len(top) * 100) if top else None

    return {
        "ticker": ticker.upper(),
        "days": days,
        "total_analysed": len(results),
        "headlines": top,
        "summary": {
            "confirmed": confirmed,
            "contrarian": contrarian,
            "confirmed_pct": confirmed_pct,
        } if top else None,
    }


@app.get("/sentiment-summary/{ticker}")
def get_sentiment_summary(ticker: str, days: int = 90, all: bool = False, db: Session = Depends(get_db)):
    query = news_headlines(db).filter(
        models.Headline.ticker == ticker.upper()
    )
    if not all:
        since = datetime.utcnow() - timedelta(days=days)
        query = query.filter(models.Headline.published_at >= since)

    headlines = query.all()

    by_date = {}
    for h in headlines:
        date = str(h.published_at.date())
        if date not in by_date:
            by_date[date] = []
        if abs(h.sentiment_score) > 0.05:
            by_date[date].append(h.sentiment_score)

    return {
        "ticker": ticker.upper(),
        "data": [
            {
                "date": date,
                "avg_sentiment": round(sum(scores) / len(scores), 3),
                "count": len(scores)
            }
            for date, scores in sorted(by_date.items())
            if len(scores) > 0
        ]
    }

def _resolve_brief_tier(authorization: str | None) -> str:
    """Soft auth: look at the Bearer JWT if present and return the user's tier.
    Returns 'free' on any failure — these endpoints are public, auth just
    upgrades what's returned.  Failures here MUST NOT raise."""
    if not authorization or not authorization.startswith("Bearer "):
        return "free"
    try:
        from supabase import create_client
        sb = create_client(os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_SERVICE_KEY"))
        user = sb.auth.get_user(authorization.split(" ", 1)[1]).user
        if not user:
            return "free"
        profile = sb.table("profiles").select("tier").eq("id", user.id).single().execute()
        return (profile.data or {}).get("tier") or "free"
    except Exception:
        return "free"


def _serialize_brief(brief: "models.Brief", tier: str) -> dict:
    """Render a Brief row for the API, gating content by tier.

    Free / anonymous users see: date, ai_summary, list of tickers covered.
    That's enough to be useful as a teaser and to drive SEO; the full
    per-ticker breakdown stays gated so subscribers get something real.

    Paid (brief/pro/data): full per-ticker data plus the rendered HTML so
    the public page can show exactly what subscribers got by email.
    """
    out = {
        "date": brief.date.date().isoformat(),
        "ai_summary": brief.ai_summary,
        "tickers": (brief.tickers or "").split(",") if brief.tickers else [],
        "sent_count": brief.sent_count,
        "is_paywalled": tier not in _BRIEF_FULL_ACCESS_TIERS,
    }
    if tier in _BRIEF_FULL_ACCESS_TIERS:
        try:
            out["ticker_data"] = json.loads(brief.ticker_data) if brief.ticker_data else []
        except Exception:
            out["ticker_data"] = []
        out["content_html"] = brief.content_html
    return out


@app.get("/brief/archive")
def brief_archive(limit: int = 30, db: Session = Depends(get_db)):
    """Public list of past briefs (date + AI summary preview).  Always fully
    open — this is the SEO funnel and a "see what you're missing" surface
    for free visitors.  No per-ticker data here; that's the paid product."""
    limit = max(1, min(limit, 90))
    briefs = db.query(models.Brief).order_by(models.Brief.date.desc()).limit(limit).all()
    return {
        "briefs": [{
            "date": b.date.date().isoformat(),
            "ai_summary": b.ai_summary,
            "tickers": (b.tickers or "").split(",") if b.tickers else [],
        } for b in briefs],
    }


@app.get("/brief/latest")
def brief_latest(authorization: str | None = Header(None), db: Session = Depends(get_db)):
    """Today's brief, or the most recent one if today's hasn't generated yet.
    Tier-gated content per _serialize_brief.  Optional auth — Bearer JWT
    upgrades the response, no auth = free preview."""
    brief = db.query(models.Brief).order_by(models.Brief.date.desc()).first()
    if not brief:
        raise HTTPException(status_code=404, detail="No briefs yet")
    return _serialize_brief(brief, _resolve_brief_tier(authorization))


@app.get("/brief/{date}")
def brief_by_date(
    date: str,
    authorization: str | None = Header(None),
    db: Session = Depends(get_db),
):
    """Brief for a specific UTC date (YYYY-MM-DD).  Same gating as latest."""
    try:
        target = datetime.strptime(date, "%Y-%m-%d").replace(hour=0, minute=0, second=0, microsecond=0)
    except ValueError:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")
    brief = db.query(models.Brief).filter(models.Brief.date == target).first()
    if not brief:
        raise HTTPException(status_code=404, detail="No brief for that date")
    return _serialize_brief(brief, _resolve_brief_tier(authorization))


@app.post("/api/brief/test")
def test_brief(email: str, db: Session = Depends(get_db), admin=Depends(require_admin)):
    from app.brief import fetch_ticker_data, generate_ai_summary, build_email_html, TICKERS
    import resend as resend_lib
    resend_lib.api_key = os.environ["RESEND_API_KEY"]
    ticker_data = []
    seen_urls = set()
    for ticker in TICKERS:
        data = fetch_ticker_data(db, ticker)
        if data.get("top_headline"):
            url = data["top_headline"]["url"]
            if url in seen_urls:
                data["top_headline"] = None
            else:
                seen_urls.add(url)
        ticker_data.append(data)
    ai_summary = generate_ai_summary(ticker_data)
    html = build_email_html(ticker_data, ai_summary, "https://app.sentimentfx.org/")
    resend_lib.Emails.send({
        "from": "SentimentFX <hello@sentimentfx.org>",
        "to": email,
        "subject": f"[TEST] Morning Brief · {datetime.utcnow().strftime('%d %b')}",
        "html": html,
    })
    return {"message": f"Test brief sent to {email}"}


def _unsubscribe_page(title: str, body: str, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(
        status_code=status_code,
        content=(
            "<!doctype html><html><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{html.escape(title)} · SentimentFX</title></head>"
            "<body style='font-family:system-ui,sans-serif;background:#0b0f17;color:#e6e9ef;"
            "display:flex;min-height:100vh;align-items:center;justify-content:center;margin:0;padding:16px'>"
            "<div style='max-width:420px;text-align:center'>"
            f"<h1 style='font-size:20px'>{html.escape(title)}</h1>"
            f"<p style='color:#8b95a7;line-height:1.5'>{body}</p>"
            "<p><a href='https://app.sentimentfx.org/' style='color:#5aa9ff'>Open SentimentFX</a></p>"
            "</div></body></html>"
        ),
    )


# GET because the brief's UNSUBSCRIBE link is clicked in an email client;
# POST kept for one-click unsubscribe.  This was POST-only, and also called
# create_client without importing it, so every click 405'd and a POST 500'd.
@app.api_route("/api/brief/unsubscribe", methods=["GET", "POST"], response_class=HTMLResponse)
def unsubscribe_brief(user_id: str, token: str | None = None):
    from app.brief import verify_unsubscribe_token
    if not verify_unsubscribe_token(user_id, token):
        # Links sent before tokens existed land here too.
        return _unsubscribe_page(
            "Link expired",
            "This unsubscribe link isn't valid any more. Sign in and switch off the "
            "morning brief under Account settings.",
            status_code=400,
        )
    from supabase import create_client
    sb = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_KEY"])
    sb.from_("profiles").update({"morning_brief_enabled": False}).eq("id", user_id).execute()
    return _unsubscribe_page(
        "You're unsubscribed",
        "You won't get the morning brief any more. You can switch it back on under "
        "Account settings.",
    )


async def _get_user_from_token(authorization: str):
    """Validate Bearer token and return Supabase user."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing authorization token")
    token = authorization.split(" ")[1]
    from supabase import create_client
    supabase_client = create_client(os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_SERVICE_KEY"))
    user_resp = supabase_client.auth.get_user(token)
    user = user_resp.user
    if not user:
        raise HTTPException(status_code=401, detail="Invalid token")
    return user, supabase_client


@app.post("/billing-portal")
async def billing_portal(authorization: str = Header(None)):
    try:
        user, _ = await _get_user_from_token(authorization)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"Auth error: {str(e)}")

    customers = stripe.Customer.list(email=user.email, limit=1)
    if not customers.data:
        raise HTTPException(status_code=404, detail="No billing account found")

    portal = stripe.billing_portal.Session.create(
        customer=customers.data[0].id,
        return_url="https://app.sentimentfx.org",
    )
    return {"url": portal.url}


@app.patch("/profile/brief")
async def update_brief_preference(request: Request, authorization: str = Header(None)):
    try:
        user, supabase_client = await _get_user_from_token(authorization)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"Auth error: {str(e)}")

    body = await request.json()
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        raise HTTPException(status_code=400, detail="'enabled' must be a boolean")

    supabase_client.table("profiles").update({"morning_brief_enabled": enabled}).eq("id", user.id).execute()
    return {"morning_brief_enabled": enabled}


@app.delete("/account")
async def delete_account(authorization: str = Header(None), db: Session = Depends(get_db)):
    try:
        user, supabase_client = await _get_user_from_token(authorization)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"Auth error: {str(e)}")

    # Cancel active Stripe subscription
    try:
        customers = stripe.Customer.list(email=user.email, limit=1)
        if customers.data:
            subs = stripe.Subscription.list(customer=customers.data[0].id, status="active", limit=10)
            for sub in subs.data:
                stripe.Subscription.cancel(sub.id)
    except Exception as e:
        print(f"Stripe cancel error during account deletion: {e}")

    # Delete alerts from DB
    db.query(models.Alert).filter(models.Alert.user_id == user.id).delete()

    # Deactivate API key
    api_key_row = db.query(models.APIKey).filter(models.APIKey.email == user.email).first()
    if api_key_row:
        api_key_row.active = False

    db.commit()

    # Delete Supabase auth user
    supabase_client.auth.admin.delete_user(user.id)

    return {"message": "Account deleted"}


# ---------------------------------------------------------------------------
# MCP server mount
# ---------------------------------------------------------------------------
# The MCP server exposes the same read endpoints as /v1/* but as Model Context
# Protocol tools, so partners can wire SentimentFX straight into Claude Code /
# Claude.ai desktop / Claude API apps / Cursor / Cline as native functions.
#
# Mounted at /mcp on the existing FastAPI app so it shares TLS, DNS, and the
# Railway deploy — no separate service.  Auth reuses the X-API-Key header +
# APIKey table + track_usage() billing hook (see mcp_server.py for detail),
# so partner usage bills identically whether they call /v1/* over HTTP or
# invoke the MCP tools through Claude.
#
# Late import: mcp_server imports back into main.py for `_hash_key` +
# `track_usage`, so this line has to sit at the end of main.py — after every
# name mcp_server dereferences at call-time has been defined.
from .mcp_server import mcp as _mcp_server  # noqa: E402

# streamable-http is the modern MCP transport (superseded SSE mid-2025).  The
# returned Starlette sub-app handles the POST endpoint clients hit for every
# tool call; FastMCP takes care of the JSON-RPC framing internally.
#
# TWO mounting gotchas, both of which silently broke this endpoint in prod:
#
# 1. PATH.  FastMCP's sub-app serves at settings.streamable_http_path, which
#    defaults to "/mcp".  Mounting THAT at "/mcp" put the real endpoint on
#    /mcp/mcp, while every doc, the landing page and the portal's copy-paste
#    client config all said /mcp -- which 404'd.  Set the inner path to "/"
#    so the mount point alone determines the URL.
#
# 2. LIFESPAN.  Starlette does not run a mounted sub-app's lifespan -- only
#    the top-level app's.  FastMCP's session manager is started by that
#    lifespan, so without it every request died on "Task group is not
#    initialized. Make sure to use run()." (a 500).  We therefore run the
#    session manager from the parent app's own lifespan below.
_mcp_server.settings.streamable_http_path = "/"
_mcp_streamable_app = _mcp_server.streamable_http_app()


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    # Starts FastMCP's StreamableHTTPSessionManager task group.  Without this
    # the mounted sub-app accepts connections but 500s on every call.
    async with _mcp_server.session_manager.run():
        yield


app.router.lifespan_context = _lifespan
app.mount("/mcp", _mcp_streamable_app)


# 3. TRAILING SLASH.  Starlette compiles a Mount at "/mcp" to the regex
#    ^/mcp/(?P<path>.*)$ -- so a request to bare "/mcp" doesn't match it, falls
#    through to Router.redirect_slashes, and comes back 307 -> "/mcp/".
#    Everything advertises the bare URL: server.json (the MCP registry
#    manifest), the developer portal's copy-paste client configs, the landing
#    page, and CLAUDE.md.
#
#    A 307 preserves method and body, so clients that follow redirects survive
#    it -- TypeScript clients use fetch(), which follows by default, which is
#    why Claude Desktop/Code never surfaced this.  The Python MCP SDK is built
#    on httpx, which does NOT follow redirects by default (unlike requests), so
#    those clients fail on the documented URL.  The registry's own reachability
#    check may likewise not follow the redirect.
#
#    Rewriting the scope path is preferred over a second Mount/Route because it
#    keeps ONE mounted app (so the session manager, lifespan and auth all stay
#    on a single code path).  It's raw ASGI rather than @app.middleware("http")
#    deliberately: that decorator installs BaseHTTPMiddleware, which is known to
#    interfere with streaming responses, and this endpoint streams SSE.
class _MCPBarePathFix:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http" and scope.get("path") == "/mcp":
            scope = dict(scope)
            scope["path"] = "/mcp/"
            if scope.get("raw_path"):
                scope["raw_path"] = b"/mcp/"
        await self.app(scope, receive, send)


app.add_middleware(_MCPBarePathFix)