"""Yahoo feed items are stored under the site that wrote them, not the feed.

Yahoo's per-ticker feeds pass along other sites' articles, and every item used
to be stored as "Yahoo! Finance: NVDA News".  The fetcher now takes the
publisher from the link, and POST /admin/headlines/relabel-yahoo rewrites the
rows stored the old way.

Imports app.main, so this needs a reachable DATABASE_URL.  Never the
production one: the relabel test applies to every old-form Yahoo row in the
database, not just the rows it seeds.
"""
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from app import main, models, scraper
from app.database import SessionLocal
from app.scraper import publisher_from_url
from app.sources import classify_source

client = TestClient(main.app)


@pytest.mark.parametrize("url, expected", [
    ("https://finance.yahoo.com/markets/stocks/articles/a-130622104.html?.tsrc=rss", "Yahoo Finance"),
    ("https://uk.finance.yahoo.com/news/tankers-130000954.html?.tsrc=rss", "Yahoo Finance"),
    # Partner pieces hosted on Yahoo: the link doesn't say whose they are.
    ("https://finance.yahoo.com/m/2a4af5f2/dow-jones-futures.html?.tsrc=rss", "Yahoo Finance"),
    ("https://www.fool.com/investing/2026/12/05/a/?.tsrc=rss", "The Motley Fool"),
    ("https://app.moby.co/home/research/a?utm_source=yahoo_finance", "Moby"),
    ("https://videos.coindesk.com/a", "CoinDesk"),
    # The most specific entry wins over a parent domain.
    ("https://investorshub.advfn.com/market-news/article/1/a", "InvestorsHub"),
    # Unnamed sites keep their bare domain, as the HN backfill stores them.
    ("https://www.cryptoprowl.com/releases/a", "cryptoprowl.com"),
    ("https://myfirstmillion.videonest.co/a", "myfirstmillion.videonest.co"),
    # Suffix matching stops at a dot: notfool.com is not fool.com.
    ("https://notfool.com/a", "notfool.com"),
    ("", "Yahoo Finance"),
    (None, "Yahoo Finance"),
    ("http://[::1", "Yahoo Finance"),
])
def test_publisher_from_url(url, expected):
    assert publisher_from_url(url) == expected


def test_relayed_social_links_are_still_hidden_and_news_is_not():
    assert classify_source(publisher_from_url("https://www.youtube.com/watch?v=a"),
                           scraper.YAHOO_SOURCE_TYPE) == "youtube"
    assert classify_source(publisher_from_url("https://stocktwits.com/news-articles/a"),
                           scraper.YAHOO_SOURCE_TYPE) == "news"


# --- the fetcher, against a local stand-in for Yahoo ---------------------------

FETCH_TICKER = "ZZYAHOOPUB"
FEED = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
<item><title>Yahoo's own story</title>
<link>https://finance.yahoo.com/markets/articles/zz-yahoo-pub-1.html?.tsrc=rss</link>
<pubDate>Sat, 05 Dec 2026 16:27:54 +0000</pubDate></item>
<item><title>A Fool piece</title>
<link>https://www.fool.com/zz-yahoo-pub/2/?.tsrc=rss</link>
<pubDate>Sat, 05 Dec 2026 17:00:00 +0000</pubDate></item>
<item><title>A small site</title>
<link>https://www.cryptoprowl.com/zz-yahoo-pub/3?.tsrc=rss</link>
<pubDate>Sat, 05 Dec 2026 17:30:00 +0000</pubDate></item>
<title>Yahoo! Finance: {FETCH_TICKER} News</title>
</channel></rss>""".encode()


@pytest.fixture
def yahoo_stand_in(monkeypatch):
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/rss+xml; charset=utf-8")
            self.send_header("Content-Length", str(len(FEED)))
            self.end_headers()
            self.wfile.write(FEED)

        def log_message(self, *a):
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(scraper, "YAHOO_RSS_URL",
                        f"http://127.0.0.1:{srv.server_port}/rss/headline?s={{}}")
    yield
    srv.shutdown()


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.rollback()
        session.query(models.Headline).filter(
            models.Headline.ticker.in_([FETCH_TICKER, RELABEL_TICKER])
        ).delete(synchronize_session=False)
        session.commit()
        session.close()


def test_fetched_items_are_stored_under_their_publisher(yahoo_stand_in, db, monkeypatch):
    headlines = scraper.fetch_background_headlines(FETCH_TICKER)
    assert [(h["source"], h["source_type"]) for h in headlines] == [
        ("Yahoo Finance", "yahoo_rss"),
        ("The Motley Fool", "yahoo_rss"),
        ("cryptoprowl.com", "yahoo_rss"),
    ]

    # Ingest as the 15-minute job does, minus the 400 MB model.
    monkeypatch.setattr(main, "analyse_sentiment",
                        lambda title: {"score": 0.0, "label": "neutral"})
    counter = main.HEADLINES_INGESTED.labels(
        source=f"Yahoo! Finance: {FETCH_TICKER} News", ticker=FETCH_TICKER)
    before = counter._value.get()
    assert main._ingest_headlines(db, headlines, "BACKGROUND") == 3
    db.commit()

    stored = (db.query(models.Headline.source, models.Headline.source_type)
              .filter(models.Headline.ticker == FETCH_TICKER)
              .order_by(models.Headline.published_at).all())
    assert [tuple(r) for r in stored] == [
        ("Yahoo Finance", "yahoo_rss"),
        ("The Motley Fool", "yahoo_rss"),
        ("cryptoprowl.com", "yahoo_rss"),
    ]
    # The metric stays one series per feed, however many sites it links to.
    assert counter._value.get() - before == 3


# --- relabelling rows stored the old way ---------------------------------------

RELABEL_TICKER = "ZZRELABEL"
URL = "https://{}/zz-relabel/{}"

# (source as stored, url) -> (source, source_type) after the relabel.
ROWS = [
    (("Yahoo! Finance: NVDA News", URL.format("www.fool.com", 1)), ("The Motley Fool", "yahoo_rss")),
    (("Yahoo! Finance: NVDA News", URL.format("finance.yahoo.com", 2)), ("Yahoo Finance", "yahoo_rss")),
    (("Yahoo! Finance: CL=F News", URL.format("www.barchart.com", 3)), ("Barchart", "yahoo_rss")),
    # GNews named Yahoo as the publisher itself: not a feed title, left alone.
    (("Yahoo Finance", URL.format("finance.yahoo.com", 4)), ("Yahoo Finance", None)),
    # The HN backfill's domain form: left alone.
    (("fool.com", URL.format("www.fool.com", 5)), ("fool.com", None)),
]


def _seed(db):
    for i, ((source, url), _) in enumerate(ROWS):
        db.add(models.Headline(
            ticker=RELABEL_TICKER, title=f"relabel test {i}", source=source, url=url,
            sentiment_score=0.0, sentiment_label="neutral",
            published_at=datetime(2026, 6, 1, 12, i)))
    db.commit()


def _ours(db):
    db.expire_all()
    rows = (db.query(models.Headline.url, models.Headline.source, models.Headline.source_type)
            .filter(models.Headline.ticker == RELABEL_TICKER).all())
    return {url: (source, source_type) for url, source, source_type in rows}


def _relabel(apply=False, secret="test-secret"):
    return client.post("/admin/headlines/relabel-yahoo",
                       params={"secret": secret, "apply": str(apply).lower()})


@pytest.fixture
def admin_secret(monkeypatch):
    monkeypatch.setenv("ADMIN_SECRET", "test-secret")


def test_relabel_needs_the_admin_secret(admin_secret):
    assert _relabel(secret="wrong").status_code == 401


def test_relabel_dry_run_changes_nothing(admin_secret, db):
    _seed(db)
    r = _relabel()
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["dry_run"] is True
    assert body["rows"] >= 3
    assert body["top_sources"]["The Motley Fool"] >= 1
    assert _ours(db) == {url: (source, None) for (source, url), _ in ROWS}


def test_relabel_apply_rewrites_only_feed_titled_rows(admin_secret, db):
    _seed(db)
    r = _relabel(apply=True)
    assert r.status_code == 200, r.text
    assert r.json()["updated"] >= 3
    assert _ours(db) == {url: after for (_, url), after in ROWS}

    # Nothing of ours is left in the old form, so a re-run leaves it as it is.
    assert _relabel(apply=True).status_code == 200
    assert _ours(db) == {url: after for (_, url), after in ROWS}
