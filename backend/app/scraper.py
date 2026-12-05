import requests
import feedparser
import html
import time
from datetime import datetime, timedelta, timezone
import os

BASE_URL = "https://gnews.io/api/v4/search"
HN_ALGOLIA_URL = "https://hn.algolia.com/api/v1/search_by_date"

# Earliest plausible published_at from a LIVE RSS/social feed. Not a claim about
# when the product started — HN backfill and ai_sources.py both set dates their
# own way and don't call this. Only guards feedparser's published_parsed, which
# is trusted blindly at every call site below with no bounds check: a malformed
# <pubDate> in the source XML (seen in production as an RFC822 2-digit year —
# feedparser/email.utils reads "00" as 2000, not 2020) parses into a
# structurally valid but nonsensical datetime, and nothing catches it. Found via
# a dataset sweep before the archive's first bulk-licence sale: one Investing.com
# RSS entry landed as 2000-12-31, one Gadgets 360 entry as 2019-08-16, both
# scraped in 2026 by the live RSS job and stored with no other symptom.
_MIN_PLAUSIBLE_PUBLISHED_AT = datetime(2015, 1, 1, tzinfo=timezone.utc)


def _safe_published_at(published_struct) -> datetime:
    """feedparser's published_parsed/updated_parsed -> a sane published_at.

    Falls back to "now" (matching this codebase's existing behaviour when the
    field is simply absent) for anything missing, unparseable, implausibly old,
    or more than a day in the future — clock skew and timezone slop are normal
    on RSS timestamps, an actual future date is not.
    """
    now = datetime.now(timezone.utc)
    if not published_struct:
        return now
    try:
        candidate = datetime(*published_struct[:6], tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return now
    if candidate < _MIN_PLAUSIBLE_PUBLISHED_AT or candidate > now + timedelta(days=1):
        print(f"[SCRAPER] implausible published_at {candidate.isoformat()} from feed, using now() instead")
        return now
    return candidate

TICKERS = {
    "BTC":    "bitcoin BTC",
    "ETH":    "ethereum ETH",
    "SOL":    "solana SOL",
    "XRP":    "ripple XRP",
    "DOGE":   "dogecoin DOGE",
    "EURUSD": "euro dollar EUR USD forex",
    "GBPUSD": "pound dollar GBP USD forex",
    "USDJPY": "dollar yen USD JPY forex",
    "AUDUSD": "australian dollar AUD USD forex",
    "USDCAD": "canadian dollar CAD USD forex",
    "USDCHF": "swiss franc CHF USD forex",
    "NZDUSD": "new zealand dollar NZD USD forex",
}

# Keywords used to filter general RSS feeds (e.g. cryptoslate, decrypt) so that
# articles are only saved under a ticker if the title actually mentions it.
# Tag-specific feeds (e.g. cointelegraph.com/rss/tag/solana) are always included.
TICKER_KEYWORDS = {
    "BTC":    ["bitcoin", "btc"],
    "ETH":    ["ethereum", "eth"],
    "SOL":    ["solana", "sol"],
    "XRP":    ["ripple", "xrp"],
    "DOGE":   ["dogecoin", "doge"],
    "EURUSD": ["eur/usd", "eurusd", "euro dollar", "euro ", "ecb", "european central bank"],
    "GBPUSD": ["gbp/usd", "gbpusd", "pound dollar", "british pound", "pound sterling", "sterling", "bank of england"],
    "USDJPY": ["usd/jpy", "usdjpy", "dollar yen", "japanese yen", " yen ", "bank of japan", "boj"],
    "AUDUSD": ["aud/usd", "audusd", "australian dollar", "aussie dollar", "reserve bank of australia", "rba"],
    "USDCAD": ["usd/cad", "usdcad", "canadian dollar", "loonie", "bank of canada"],
    "USDCHF": ["usd/chf", "usdchf", "swiss franc", "swissie", "swiss national bank", "snb"],
    "NZDUSD": ["nzd/usd", "nzdusd", "new zealand dollar", "kiwi dollar", "reserve bank of new zealand", "rbnz"],
}

# Feeds that are general (not ticker-specific) and need keyword filtering
GENERAL_FEEDS = {
    "https://coindesk.com/arc/outboundfeeds/rss/?outputType=xml",
    "https://decrypt.co/feed",
    "https://www.theblock.co/rss.xml",
    "https://cryptoslate.com/feed/",
    "https://blockworks.co/feed/",
    "https://beincrypto.com/feed/",
    "https://www.newsbtc.com/feed/",
    "https://bitcoinist.com/feed/",
    "https://thedefiant.io/feed",
    "https://www.fxstreet.com/rss/news",
    "https://www.forexlive.com/feed/",
    "https://www.actionforex.com/feed/",
}

RSS_FEEDS = {
    "BTC": [
        "https://cointelegraph.com/rss/tag/bitcoin",
        "https://coindesk.com/arc/outboundfeeds/rss/?outputType=xml",
        "https://bitcoinmagazine.com/feed",
        "https://decrypt.co/feed",
        "https://www.theblock.co/rss.xml",
        "https://cryptoslate.com/feed/",
        "https://blockworks.co/feed/",
        "https://beincrypto.com/feed/",
        "https://www.newsbtc.com/feed/",
        "https://bitcoinist.com/feed/",
    ],
    "ETH": [
        "https://cointelegraph.com/rss/tag/ethereum",
        "https://decrypt.co/feed",
        "https://cryptoslate.com/feed/",
        "https://blockworks.co/feed/",
        "https://beincrypto.com/feed/",
        "https://www.newsbtc.com/feed/",
        "https://thedefiant.io/feed",
    ],
    "SOL": [
        "https://cointelegraph.com/rss/tag/solana",
        "https://cryptoslate.com/feed/",
        "https://blockworks.co/feed/",
        "https://beincrypto.com/feed/",
        "https://thedefiant.io/feed",
    ],
    "XRP": [
        "https://cointelegraph.com/rss/tag/xrp",
        "https://cryptoslate.com/feed/",
        "https://beincrypto.com/feed/",
    ],
    "DOGE": [
        "https://cointelegraph.com/rss/tag/dogecoin",
        "https://cryptoslate.com/feed/",
        "https://beincrypto.com/feed/",
    ],
    "EURUSD": [
        "https://www.fxstreet.com/rss/news",
        "https://www.forexlive.com/feed/",
        "https://www.actionforex.com/feed/",
    ],
    "GBPUSD": [
        "https://www.fxstreet.com/rss/news",
        "https://www.forexlive.com/feed/",
        "https://www.actionforex.com/feed/",
    ],
    "USDJPY": [
        "https://www.fxstreet.com/rss/news",
        "https://www.forexlive.com/feed/",
        "https://www.actionforex.com/feed/",
    ],
    "AUDUSD": [
        "https://www.fxstreet.com/rss/news",
        "https://www.forexlive.com/feed/",
        "https://www.actionforex.com/feed/",
    ],
    "USDCAD": [
        "https://www.fxstreet.com/rss/news",
        "https://www.forexlive.com/feed/",
        "https://www.actionforex.com/feed/",
    ],
    "USDCHF": [
        "https://www.fxstreet.com/rss/news",
        "https://www.forexlive.com/feed/",
        "https://www.actionforex.com/feed/",
    ],
    "NZDUSD": [
        "https://www.fxstreet.com/rss/news",
        "https://www.forexlive.com/feed/",
        "https://www.actionforex.com/feed/",
    ],
}

BACKGROUND_TICKERS = [
    # Stocks
    "AAPL", "MSFT", "GOOGL", "AMZN", "META", "NVDA", "TSLA",
    "JPM", "BAC", "GS", "V", "MA",
    "XOM", "JNJ", "AMD", "NFLX", "WMT", "UBER", "CRM", "PLTR",
    # ETFs
    "SPY", "QQQ", "GLD", "SLV", "USO", "ARKK",
    # Commodities (futures)
    "GC=F", "SI=F", "CL=F", "NG=F",
]

# Yahoo's per-ticker feeds pass along other sites' articles: about half the
# links point off Yahoo, to the site that wrote the piece.  An item carries no
# publisher field (only title, link, description, guid and pubDate), so the
# link's domain is the only clue.  Links to Yahoo's own pages stay "Yahoo
# Finance", although many of those are republished wire copy or /m/ partner
# pieces too: telling them apart would mean fetching every article page.
YAHOO_RSS_URL = "https://finance.yahoo.com/rss/headline?s={}"
YAHOO_SOURCE_TYPE = "yahoo_rss"   # Headline.source_type: how the row arrived

# Display names for the sites Yahoo links to most (94% of its off-Yahoo links
# by Dec 2026).  A link to any other site stores its bare domain, the
# form the HN backfill already uses, so a youtube.com or x.com link is still
# caught by sources.social_headline_filter.  Matched on the domain itself or
# any subdomain of it, most specific first.
PUBLISHER_NAMES = {
    "yahoo.com": "Yahoo Finance",
    "fool.com": "The Motley Fool",
    "247wallst.com": "24/7 Wall St.",
    "stocktwits.com": "Stocktwits",
    "trefis.com": "Trefis",
    "thestreet.com": "TheStreet",
    "barchart.com": "Barchart",
    "tikr.com": "TIKR",
    "moby.co": "Moby",
    "proactiveinvestors.com": "Proactive Investors",
    "investorshub.advfn.com": "InvestorsHub",
    "marketbeat.com": "MarketBeat",
    "beincrypto.com": "BeInCrypto",
    "qz.com": "Quartz",
    "benzinga.com": "Benzinga",
    "investopedia.com": "Investopedia",
    "euronews.com": "Euronews",
    "axios.com": "Axios",
    "kiplinger.com": "Kiplinger",
    "decrypt.co": "Decrypt",
    "coindesk.com": "CoinDesk",
    "usatoday.com": "USA Today",
    "financialpost.com": "Financial Post",
    "marketwatch.com": "MarketWatch",
    "thedailyupside.com": "The Daily Upside",
    "cnn.com": "CNN",
    "wwd.com": "WWD",
    "ibtimes.com": "International Business Times",
    "telegraph.co.uk": "The Telegraph",
    "wsj.com": "The Wall Street Journal",
    "cbsnews.com": "CBS News",
    "entrepreneur.com": "Entrepreneur",
    "foxbusiness.com": "Fox Business",
    "independent.co.uk": "The Independent",
    "forbes.com": "Forbes",
    "businessinsider.com": "Business Insider",
}


def publisher_from_url(url: str) -> str:
    """Who published a Yahoo feed item, from its link.

    A name from PUBLISHER_NAMES, else the host without "www.".  A link with no
    usable host can only be one of Yahoo's own pages (feedparser resolves
    relative links against the feed URL), so it counts as Yahoo Finance.
    """
    from urllib.parse import urlparse
    try:
        host = (urlparse(url or "").hostname or "").lower()
    except ValueError:
        host = ""
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return PUBLISHER_NAMES["yahoo.com"]
    parts = host.split(".")
    for i in range(len(parts) - 1):
        name = PUBLISHER_NAMES.get(".".join(parts[i:]))
        if name:
            return name
    return host


def fetch_background_headlines(ticker: str) -> list:
    from urllib.parse import quote
    url = YAHOO_RSS_URL.format(quote(ticker, safe=''))
    headlines = []
    try:
        feed = feedparser.parse(url, request_headers={"User-Agent": "SentimentFX/1.0"})
        print(f"[BACKGROUND] {ticker}: {len(feed.entries)} entries")
        for entry in feed.entries[:25]:
            try:
                published = entry.get("published_parsed") or entry.get("updated_parsed")
                pub_date = _safe_published_at(published)
                headlines.append({
                    "ticker": ticker.upper(),
                    "title": entry.title,
                    "source": publisher_from_url(entry.link),
                    "source_type": YAHOO_SOURCE_TYPE,
                    # Not stored: labels the ingest metric per feed, not per site.
                    "feed": feed.feed.get("title", "Yahoo Finance"),
                    "url": entry.link,
                    "published_at": pub_date,
                })
            except Exception as e:
                print(f"[BACKGROUND] {ticker}: entry parse error={e}")
                continue
    except Exception as e:
        print(f"[BACKGROUND] {ticker}: feed error={e}")
    return headlines


def fetch_headlines(ticker: str) -> list:
    # GNews is off by default — the free tier (100 calls/day) can't cover 42
    # tickers hourly, and RSS already over-covers the same publishers.  Code is
    # kept intact so we can flip it back on with a single env var if a paid tier
    # ever makes sense.  Set GNEWS_ENABLED=true to re-enable.
    if os.getenv("GNEWS_ENABLED", "").lower() not in ("1", "true", "yes"):
        return []

    query = TICKERS.get(ticker)
    if not query:
        print(f"[GNEWS] Unknown ticker: {ticker}")
        return []

    api_key = os.getenv("GNEWS_API_KEY")
    if not api_key:
        print(f"[GNEWS] ERROR: GNEWS_API_KEY not set")
        return []

    params = {
        "q": query,
        "lang": "en",
        "max": 25,
        "apikey": api_key
    }

    try:
        response = requests.get(BASE_URL, params=params, timeout=10)
        articles = response.json().get("articles", [])
        print(f"[GNEWS] {ticker}: status={response.status_code} articles={len(articles)}")

        if response.status_code != 200:
            print(f"[GNEWS] {ticker}: error={response.text}")
            return []

    except Exception as e:
        print(f"[GNEWS] {ticker}: exception={e}")
        return []

    headlines = []
    for article in articles:
        try:
            headlines.append({
                "ticker": ticker,
                "title": article["title"],
                "source": article["source"]["name"],
                "url": article["url"],
                "published_at": datetime.strptime(article["publishedAt"], "%Y-%m-%dT%H:%M:%SZ")
            })
        except Exception as e:
            print(f"[GNEWS] {ticker}: parse error={e}")
            continue

    return headlines


def _feed_headlines(feed, url: str, ticker: str, entries) -> list:
    """Turn parsed feed entries into headline dicts for `ticker`, keyword-
    filtering general feeds so an article only lands under a ticker its
    title actually mentions."""
    keywords = TICKER_KEYWORDS.get(ticker.upper(), [])
    is_general = url in GENERAL_FEEDS
    headlines = []
    for entry in entries:
        try:
            title_lower = entry.title.lower()
            if is_general and not any(kw in title_lower for kw in keywords):
                continue

            published = entry.get("published_parsed") or entry.get("updated_parsed")
            pub_date = _safe_published_at(published)

            headlines.append({
                "ticker": ticker.upper(),
                "title": entry.title,
                "source": feed.feed.get("title", url),
                "url": entry.link,
                "published_at": pub_date
            })
        except Exception as e:
            print(f"[RSS] {ticker}: entry parse error={e}")
            continue
    return headlines


def fetch_rss_headlines(ticker: str) -> list:
    """News RSS for one ticker.

    Reddit used to be collected too, until 2026-11-14: Reddit shut down
    public RSS on 2026-11-13, and its terms don't allow its content to be
    used commercially without a licence.  Don't add reddit.com feeds back.
    """
    feeds = RSS_FEEDS.get(ticker.upper(), [])
    headlines = []

    for url in feeds:
        try:
            browser_ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            ua = browser_ua if "fxstreet.com" in url else "SentimentFX/1.0"
            feed = feedparser.parse(url, request_headers={"User-Agent": ua})
            print(f"[RSS] {ticker}: {url} entries={len(feed.entries)} general={url in GENERAL_FEEDS}")
            headlines.extend(_feed_headlines(feed, url, ticker, feed.entries[:10]))
        except Exception as e:
            print(f"[RSS] {ticker}: feed error ({url})={e}")
            continue

    return headlines


# ---------------------------------------------------------------------------
# Hacker News Algolia search — free, no auth, generous rate limit, indexed
# back to 2007.  Replaces GDELT as the backfill source: GDELT's hard 1-req/5s
# rate limit plus multi-minute IP penalties made a 42-ticker historical sweep
# take days and frequently abort mid-run.  HN Algolia returns a 1000-hit JSON
# page per request with no auth — we can backfill a year of 42 tickers in
# ~10 minutes.
#
# Coverage trade-off vs GDELT: HN is excellent for crypto and tech stocks
# (where the front page is heavy financial discussion), moderate for FX and
# commodities, light for non-tech stocks.  Live RSS continues to fill the
# gaps going forward.
# ---------------------------------------------------------------------------

# Pre-filter queries sent to HN Algolia.  Each ticker maps to a LIST of search
# strings — Algolia's `query` parameter treats "Foo OR Bar" as a literal phrase,
# not a boolean, so to get OR semantics we run multiple queries and merge by URL.
# Keep each entry short (1-2 words) — Algolia full-text matches title and body,
# so a single noun casts a wide enough net; HN_KEYWORDS handles relevance.
HN_QUERIES = {
    # Crypto
    "BTC":  ["Bitcoin"],
    "ETH":  ["Ethereum", "ETH"],
    "SOL":  ["Solana"],
    "XRP":  ["XRP", "Ripple"],
    "DOGE": ["Dogecoin"],

    # FX — slashes get tokenized away by Algolia, so query bare currency names
    "EURUSD": ["ECB", "euro dollar", "eurozone"],
    "GBPUSD": ["sterling", "pound dollar", "Bank of England"],
    "USDJPY": ["yen", "Bank of Japan"],
    "AUDUSD": ["Aussie dollar", "RBA"],
    "USDCAD": ["Canadian dollar", "Bank of Canada"],
    "USDCHF": ["Swiss franc"],
    "NZDUSD": ["kiwi dollar", "RBNZ"],

    # Stocks — broad on purpose; HN_KEYWORDS handles the relevance filter
    "AAPL":  ["Apple"],
    "MSFT":  ["Microsoft"],
    "GOOGL": ["Google", "Alphabet"],
    "AMZN":  ["Amazon"],
    "META":  ["Meta", "Facebook"],
    "NVDA":  ["Nvidia"],
    "TSLA":  ["Tesla"],
    "JPM":   ["JPMorgan"],
    "BAC":   ["Bank of America"],
    "GS":    ["Goldman Sachs"],
    "V":     ["Visa"],
    "MA":    ["Mastercard"],
    "XOM":   ["Exxon"],
    "JNJ":   ["Johnson and Johnson"],
    "AMD":   ["AMD"],
    "NFLX":  ["Netflix"],
    "WMT":   ["Walmart"],
    "UBER":  ["Uber"],
    "CRM":   ["Salesforce"],
    "PLTR":  ["Palantir"],

    # ETFs
    "SPY":  ["S&P 500", "SPY ETF"],
    "QQQ":  ["Nasdaq 100", "QQQ"],
    "GLD":  ["SPDR Gold", "GLD ETF"],
    "SLV":  ["iShares Silver", "SLV ETF"],
    "USO":  ["US Oil Fund", "USO ETF"],
    "ARKK": ["ARK Innovation", "ARKK"],

    # Commodities (futures)
    "GC=F": ["gold price", "gold futures"],
    "SI=F": ["silver price", "silver futures"],
    "CL=F": ["crude oil", "WTI"],
    "NG=F": ["natural gas"],
}


# Title-level relevance filter applied AFTER HN returns hits.  HN Algolia's
# full-text search matches the story body too, so "Apple" can hit a story
# titled "How I quit my job" if the comments mention Apple — we drop those.
# Substring match against lowercased title.  Whitespace-padded variants ("eth ",
# " eth") avoid matching the suffix in "method"/"breath" etc.
HN_KEYWORDS = {
    "BTC":  ["bitcoin", "btc"],
    "ETH":  ["ethereum", "eth ", " eth", "ether "],
    "SOL":  ["solana"],
    "XRP":  ["xrp", "ripple"],
    "DOGE": ["dogecoin", "doge"],

    "EURUSD": ["eur/usd", "eurusd", "euro dollar", "ecb"],
    "GBPUSD": ["gbp/usd", "gbpusd", "pound sterling", "british pound", "bank of england"],
    "USDJPY": ["usd/jpy", "usdjpy", "japanese yen", " yen ", "boj"],
    "AUDUSD": ["aud/usd", "audusd", "aussie dollar", "rba"],
    "USDCAD": ["usd/cad", "usdcad", "canadian dollar", "bank of canada"],
    "USDCHF": ["usd/chf", "usdchf", "swiss franc"],
    "NZDUSD": ["nzd/usd", "nzdusd", "kiwi dollar", "rbnz"],

    "AAPL":  ["apple", "aapl", "iphone", "macbook", "ios "],
    "MSFT":  ["microsoft", "msft", "azure", "windows 11", "satya"],
    "GOOGL": ["google", "alphabet", "googl", "youtube", "android", "pixel"],
    "AMZN":  ["amazon", "amzn", "aws ", "bezos"],
    "META":  ["meta ", "facebook", "instagram", "whatsapp", "zuckerberg"],
    "NVDA":  ["nvidia", "nvda", "h100", "h200", "blackwell"],
    "TSLA":  ["tesla", "tsla", "elon", "model y", "model 3"],
    "JPM":   ["jpmorgan", "jp morgan", "dimon"],
    "BAC":   ["bank of america"],
    "GS":    ["goldman sachs"],
    "V":     ["visa inc", "visa card", "visa network"],
    "MA":    ["mastercard"],
    "XOM":   ["exxon", "exxonmobil"],
    "JNJ":   ["johnson and johnson", "j&j"],
    "AMD":   [" amd ", "amd ryzen", "ryzen", "radeon"],
    "NFLX":  ["netflix", "nflx"],
    "WMT":   ["walmart", "wmt"],
    "UBER":  ["uber "],
    "CRM":   ["salesforce", "benioff"],
    "PLTR":  ["palantir", "pltr"],

    "SPY":  ["s&p 500", "sp500", "spy etf"],
    "QQQ":  ["nasdaq 100", "qqq"],
    "GLD":  ["gold etf", "spdr gold", "gld etf"],
    "SLV":  ["silver etf", "ishares silver", "slv etf"],
    "USO":  ["us oil fund", "uso etf"],
    "ARKK": ["ark innovation", "cathie wood", "arkk"],

    "GC=F": ["gold price", "gold futures", "gold market"],
    "SI=F": ["silver price", "silver futures"],
    "CL=F": ["crude oil", "wti crude", "oil price"],
    "NG=F": ["natural gas"],
}


# HN Algolia pacing.  Official rate limit is ~10k req/h per IP; we pace at
# 0.3s between calls (~12k/h burst, ~3k/h sustained) to stay polite.  When
# Algolia does throttle it sends a clean 429 with a `Retry-After` header.
_HN_BASE_DELAY     = 0.3
_HN_MAX_RETRIES    = 5
_HN_BACKOFF_BASE   = 5
_HN_BACKOFF_CAP    = 60
_HN_HITS_PER_PAGE  = 1000   # Algolia hard cap per request


def _hn_get(params: dict, label: str) -> dict | None:
    """Single HN Algolia call with retry + exponential backoff on 429 / timeout."""
    delay = _HN_BACKOFF_BASE
    for attempt in range(_HN_MAX_RETRIES):
        try:
            res = requests.get(
                HN_ALGOLIA_URL,
                params=params,
                timeout=20,
                headers={"User-Agent": "SentimentFX/1.0 (+https://sentimentfx.org)"},
            )
            if res.status_code == 200:
                try:
                    return res.json()
                except ValueError:
                    print(f"[HN] {label}: invalid JSON")
                    return None
            if res.status_code == 429:
                wait = int(res.headers.get("Retry-After") or delay)
                print(f"[HN] {label}: 429 throttled, sleeping {wait}s (attempt {attempt + 1}/{_HN_MAX_RETRIES})")
                time.sleep(wait)
                delay = min(delay * 2, _HN_BACKOFF_CAP)
                continue
            print(f"[HN] {label}: HTTP {res.status_code}")
            return None
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
            kind = "timeout" if isinstance(e, requests.exceptions.Timeout) else "connection error"
            print(f"[HN] {label}: {kind}, sleeping {delay}s (attempt {attempt + 1}/{_HN_MAX_RETRIES})")
            time.sleep(delay)
            delay = min(delay * 2, _HN_BACKOFF_CAP)
            continue
        except Exception as e:
            print(f"[HN] {label} error: {e}")
            return None
    print(f"[HN] {label}: giving up after {_HN_MAX_RETRIES} retries")
    return None


def _hn_extract_source(url: str) -> str:
    """Strip url down to a publisher-style source string (e.g. 'coindesk.com').

    Algolia hits without a URL are HN-native posts (Ask HN, self-text); for
    those we fall back to 'news.ycombinator.com' so they still group under one
    source in the headlines table.
    """
    from urllib.parse import urlparse
    try:
        host = (urlparse(url).hostname or "news.ycombinator.com").lower()
        return host[4:] if host.startswith("www.") else host
    except Exception:
        return "news.ycombinator.com"


def fetch_hn_headlines(
    ticker: str,
    days: int = 365,
    start_days_ago: int = 0,
    chunk_days: int = 14,
    max_per_chunk: int = _HN_HITS_PER_PAGE,
) -> list:
    """Pull historical headlines for ``ticker`` from Hacker News Algolia.

    Algolia returns up to 1000 hits per request, ordered by ``created_at_i``
    descending.  For high-volume keywords (Bitcoin, Apple) a single 1-year
    query would silently truncate at 1000, so we walk in ``chunk_days`` sized
    time windows and accumulate.  Hits are filtered post-hoc against
    HN_KEYWORDS so the title actually mentions the ticker — Algolia full-text
    matches the comment body too, which is too noisy without the filter.

    ``start_days_ago`` skips the most recent N days.  Use it to fill a
    historical gap without re-fetching what we already have: e.g.
    ``days=180, start_days_ago=180`` covers 180→360 days ago.

    Headlines come back in the same shape as the other fetchers so they slot
    straight into the existing ingestion pipeline.
    """
    queries = HN_QUERIES.get(ticker.upper())
    if not queries:
        print(f"[HN] no query configured for {ticker}")
        return []
    keywords = HN_KEYWORDS.get(ticker.upper(), [])

    now = datetime.now(timezone.utc)
    end = now - timedelta(days=start_days_ago)
    start = end - timedelta(days=days)

    headlines = []
    seen_urls = set()
    consecutive_failures = 0
    aborted = False

    cur_end = end
    while cur_end > start and not aborted:
        cur_start = max(cur_end - timedelta(days=chunk_days), start)
        any_capped = False
        chunk_kept = 0
        chunk_raw  = 0

        # Run each query for this time chunk and merge by URL.  Algolia rejects
        # boolean OR inside the `query` param ("Foo OR Bar" → 0 hits, treated
        # as literal phrase), so we fan out per keyword instead.  Cost is
        # ~len(queries) requests per chunk; we accept that for clean semantics.
        for q in queries:
            label = f"{ticker} {cur_start.date()}..{cur_end.date()} q={q!r}"
            params = {
                "query": q,
                "tags": "story",
                "numericFilters": (
                    f"created_at_i>{int(cur_start.timestamp())},"
                    f"created_at_i<={int(cur_end.timestamp())}"
                ),
                "hitsPerPage": max_per_chunk,
            }

            data = _hn_get(params, label)
            if data is None:
                consecutive_failures += 1
                if consecutive_failures >= 5:
                    print(f"[HN] {ticker}: 5 consecutive failures, aborting backfill")
                    aborted = True
                    break
                time.sleep(_HN_BASE_DELAY)
                continue
            consecutive_failures = 0

            hits = data.get("hits", []) or []
            chunk_raw += len(hits)
            if len(hits) >= max_per_chunk:
                any_capped = True

            for hit in hits:
                title = (hit.get("title") or hit.get("story_title") or "").strip()
                if not title:
                    continue
                title_lower = title.lower()
                # Drop HN meta-posts that pollute sentiment regardless of keyword match
                if title_lower.startswith(("show hn", "ask hn", "tell hn")):
                    continue
                if keywords and not any(kw in title_lower for kw in keywords):
                    continue

                url = hit.get("url") or f"https://news.ycombinator.com/item?id={hit.get('objectID')}"
                if url in seen_urls:
                    continue
                seen_urls.add(url)

                created_i = hit.get("created_at_i")
                pub_dt = (
                    datetime.fromtimestamp(created_i, tz=timezone.utc)
                    if isinstance(created_i, (int, float)) else cur_start
                )

                headlines.append({
                    "ticker": ticker.upper(),
                    "title": title,
                    "source": _hn_extract_source(hit.get("url") or ""),
                    "url": url,
                    "published_at": pub_dt,
                })
                chunk_kept += 1

            time.sleep(_HN_BASE_DELAY)

        if aborted:
            break

        print(f"[HN] {ticker} {cur_start.date()}..{cur_end.date()}: "
              f"{chunk_raw} hits, {chunk_kept} kept (across {len(queries)} queries)")

        # Algolia caps at 1000 hits/request.  If any per-query response hit the
        # cap, we're silently missing older articles in this window — halve the
        # chunk and re-cover the same range.  Floor at 1 day to avoid loops.
        if any_capped and (cur_end - cur_start) > timedelta(days=1):
            chunk_days = max(1, chunk_days // 2)
            print(f"[HN] {ticker}: chunk hit Algolia 1000-cap, shrinking to {chunk_days}d windows")
            continue

        cur_end = cur_start

    print(f"[HN] {ticker}: fetched {len(headlines)} headlines over {days} days")
    return headlines


# ---------------------------------------------------------------------------
# No social sources.  StockTwits (public JSON API) and X (Nitter RSS) fetchers
# were removed on 2026-11-14, as Reddit was: StockTwits' terms forbid
# extracting content by automated means without written approval and forbid
# selling or licensing any part of the service, and X's terms forbid scraping.
# Don't add a social fetcher back without a licence.
# ---------------------------------------------------------------------------
