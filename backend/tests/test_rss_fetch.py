"""RSS fetches must give up on a feed that never answers.

feedparser.parse(url) fetched with no timeout, so one silent feed hung the
15-minute scrape_rss_only job forever.  With max_instances=1 every later run
was skipped too: no headlines from 2026-10-26 to 2026-11-14.  These tests
point the real fetchers at local servers and assert they return in seconds.

Needs no database: app.scraper imports nothing from the app.
"""
import gzip
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

from app import scraper

RSS = """<?xml version="1.0" encoding="windows-1252"?>
<rss version="2.0"><channel><title>Local Feed</title>
<item><title>Bitcoin caf\xe9 opens</title><link>/a/1</link>
<pubDate>Fri, 04 Dec 2026 10:00:00 GMT</pubDate></item>
</channel></rss>""".encode("windows-1252")


@pytest.fixture
def fast_limits(monkeypatch):
    monkeypatch.setattr(scraper, "RSS_TIMEOUT", (1, 1))
    monkeypatch.setattr(scraper, "RSS_DEADLINE", 1)


def _serve(handler_cls):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


@pytest.fixture
def silent_url():
    """Accepts the TCP connection, then never sends a byte."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)
    held, stop = [], threading.Event()

    def accept():
        sock.settimeout(0.2)
        while not stop.is_set():
            try:
                held.append(sock.accept()[0])
            except OSError:
                continue
    threading.Thread(target=accept, daemon=True).start()
    yield f"http://127.0.0.1:{sock.getsockname()[1]}/feed"
    stop.set()
    for c in held:
        c.close()
    sock.close()


@pytest.fixture
def trickle_url():
    """Sends headers, then one byte every 0.2s for as long as it's read."""
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/rss+xml")
            self.end_headers()
            try:
                for _ in range(200):
                    self.wfile.write(b" ")
                    self.wfile.flush()
                    time.sleep(0.2)
            except OSError:
                pass

        def log_message(self, *a):
            pass
    srv, base = _serve(H)
    yield base + "/feed"
    srv.shutdown()


@pytest.fixture
def good_url():
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path not in ("/feed", "/feed.gz"):
                self.send_error(404)
                return
            body = gzip.compress(RSS) if self.path.endswith(".gz") else RSS
            self.send_response(200)
            self.send_header("Content-Type", "application/rss+xml; charset=windows-1252")
            if self.path.endswith(".gz"):
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    srv, base = _serve(H)
    yield base
    srv.shutdown()


def test_silent_feed_times_out(fast_limits, silent_url):
    start = time.monotonic()
    with pytest.raises(requests.exceptions.Timeout):
        scraper._fetch_feed(silent_url)
    assert time.monotonic() - start < 5


def test_trickling_feed_hits_the_deadline(fast_limits, trickle_url):
    start = time.monotonic()
    with pytest.raises(TimeoutError):
        scraper._fetch_feed(trickle_url)
    assert time.monotonic() - start < 5


@pytest.mark.parametrize("path", ["/feed", "/feed.gz"])
def test_good_feed_parses_with_its_charset_and_base_url(good_url, path):
    feed = scraper._fetch_feed(good_url + path)
    assert feed.feed.title == "Local Feed"
    assert feed.entries[0].title == "Bitcoin café opens"
    assert feed.entries[0].link == good_url + "/a/1"


def test_bad_feeds_are_skipped_and_the_rest_still_collected(
        fast_limits, monkeypatch, silent_url, good_url):
    monkeypatch.setitem(scraper.RSS_FEEDS, "BTC",
                        [silent_url, good_url + "/missing", good_url + "/feed"])
    start = time.monotonic()
    headlines = scraper.fetch_rss_headlines("BTC")
    assert time.monotonic() - start < 10
    assert [h["title"] for h in headlines] == ["Bitcoin café opens"]
    assert headlines[0]["source"] == "Local Feed"


def test_background_feed_gives_up_instead_of_hanging(fast_limits, monkeypatch, silent_url):
    # Point the Yahoo per-ticker fetch at the silent server instead of Yahoo.
    real = scraper._fetch_feed
    monkeypatch.setattr(scraper, "_fetch_feed", lambda url, ua: real(silent_url, ua))
    start = time.monotonic()
    assert scraper.fetch_background_headlines("NVDA") == []
    assert time.monotonic() - start < 5
