"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Unit tests for flask_app/services/nutch.py.
    All tests use a mock requests.Session; no live Nutch container required.
"""
# Imports
from unittest.mock import MagicMock, patch


# Functions
def test_fetch_page_text_returns_stripped_text():
    """
    Input: mock HTTP response returning HTML
    Output: visible text with tags stripped, scripts excluded
    """
    from flask_app.services.nutch import _fetch_page_text

    html = ("<html><head><title>Test</title></head><body>"
            "<script>var x = 1;</script><nav>Menu</nav>"
            "<h1>Hello World</h1><p>This is a paragraph.</p>"
            "</body></html>")
    mock_resp = MagicMock()
    mock_resp.raise_for_status.return_value = None
    mock_resp.headers = {"Content-Type": "text/html"}
    mock_resp.text = html

    with patch("flask_app.services.nutch.requests.get", return_value=mock_resp):
        text = _fetch_page_text("http://example.com/page")

    assert "Hello World" in text
    assert "This is a paragraph" in text
    assert "var x = 1" not in text
    assert "<" not in text


def test_fetch_page_text_falls_back_to_url_on_error():
    """
    Input: network error when fetching page
    Output: returns the URL string
    """
    from flask_app.services.nutch import _fetch_page_text

    with patch("flask_app.services.nutch.requests.get", side_effect=ConnectionError("refused")):
        result = _fetch_page_text("http://example.com/page")

    assert result == "http://example.com/page"


def test_discover_urls_with_text_fetches_each_page_once():
    """
    Input: seed page linking to one same-host page; _discover_urls(with_text=True)
    Output: [(url, title, text), ...] with title/text from the SAME fetch —
            each page is requested exactly once (no second GET to extract text)
    Details:
        Regression test for efficiency finding #3 (every discovered URL was
        fetched twice: once in discovery for links, once again for text).
    """
    from flask_app.services import nutch

    seed = "http://site.local/"
    page2 = "http://site.local/page2"
    bodies = {
        seed: '<html><head><title>Home Page</title></head><body><h1>Home</h1><a href="/page2">next</a></body></html>',
        page2: "<html><head><title>Page Two</title></head><body><p>Second page body.</p></body></html>",
    }
    calls = []

    def fake_get(url, **_kw):
        calls.append(url)
        r = MagicMock()
        r.raise_for_status.return_value = None
        r.headers = {"Content-Type": "text/html"}
        r.text = bodies[url]
        r.url = url
        return r

    with patch("flask_app.services.nutch.requests.get", side_effect=fake_get):
        pages, leftover = nutch._discover_urls(seed, max_depth=1, with_text=True)

    assert [u for u, _, _ in pages] == [seed, page2]
    by_url = {u: (title, text) for u, title, text in pages}
    assert by_url[seed][0] == "Home Page"
    assert by_url[page2][0] == "Page Two"
    assert "Home" in by_url[seed][1]
    assert "Second page body" in by_url[page2][1]
    # Each page fetched exactly once — the double-fetch is gone.
    assert calls == [seed, page2]
    # BFS exhausted (no more links to follow) — nothing left in the frontier.
    assert leftover == []


def test_discover_urls_title_falls_back_to_url_when_missing():
    """
    Input: page with no <title> tag
    Output: title falls back to the page's own URL
    """
    from flask_app.services import nutch

    seed = "http://site.local/"

    def fake_get(url, **_kw):
        r = MagicMock()
        r.raise_for_status.return_value = None
        r.headers = {"Content-Type": "text/html"}
        r.text = "<html><body><p>No title here.</p></body></html>"
        r.url = url
        return r

    with patch("flask_app.services.nutch.requests.get", side_effect=fake_get):
        pages, leftover = nutch._discover_urls(seed, max_depth=0, with_text=True)

    assert pages == [(seed, seed, "No title here.")]
    assert leftover == []


def test_discover_urls_with_text_skips_script_and_nav_content():
    """
    Input: seed page with <title>, <script>, <nav>, and real body content
    Output: title captured correctly; script/nav text excluded from the
            extracted body text
    Details:
        Regression test for efficiency finding #2 (03-crawl-indexing-pipeline):
        _discover_urls(with_text=True) now parses the page body once via a
        combined extractor instead of running separate title/text parser
        passes — this confirms the merge preserved both behaviors together,
        not just each one in isolation.
    """
    from flask_app.services import nutch

    seed = "http://site.local/"

    def fake_get(url, **_kw):
        r = MagicMock()
        r.raise_for_status.return_value = None
        r.headers = {"Content-Type": "text/html"}
        r.text = (
            "<html><head><title>Site Home</title>"
            "<script>var x = 1;</script></head>"
            "<body><nav>Menu Link</nav><p>Real body content.</p></body></html>"
        )
        r.url = url
        return r

    with patch("flask_app.services.nutch.requests.get", side_effect=fake_get):
        pages, leftover = nutch._discover_urls(seed, max_depth=0, with_text=True)

    # Neither the old separate _TextExtractor nor the combined extractor skips
    # <title> content from the body text (title isn't in _skip_tags) — this
    # matches _extract_text()'s own pre-existing behavior, not a regression.
    assert pages == [(seed, "Site Home", "Site Home Real body content.")]
    assert "var x = 1" not in pages[0][2]
    assert "Menu Link" not in pages[0][2]
    assert leftover == []


def test_discover_urls_returns_leftover_queue_when_max_urls_hit():
    """
    Input: seed linking to two pages, max_urls=1 (only the seed itself fits)
    Output: leftover frontier contains the undiscovered pages so a later call
            can resume without re-fetching the seed
    """
    from flask_app.services import nutch

    seed = "http://site.local/"
    bodies = {
        seed: ('<html><body><a href="/page2">a</a>'
               '<a href="/page3">b</a></body></html>'),
    }

    def fake_get(url, **_kw):
        r = MagicMock()
        r.raise_for_status.return_value = None
        r.headers = {"Content-Type": "text/html"}
        r.text = bodies[url]
        r.url = url
        return r

    with patch("flask_app.services.nutch.requests.get", side_effect=fake_get):
        pages, leftover = nutch._discover_urls(seed, max_depth=1, max_urls=1, with_text=True)

    assert [u for u, _, _ in pages] == [seed]
    assert sorted(leftover) == [
        ("http://site.local/page2", 1),
        ("http://site.local/page3", 1),
    ]


def test_discover_urls_resume_queue_skips_already_processed_pages():
    """
    Input: resume_queue seeded with a page that was never fetched, seed
           deliberately absent from resume_queue
    Output: discovery starts from the resumed frontier, not the seed —
            only the resumed URL is fetched
    """
    from flask_app.services import nutch

    seed = "http://site.local/"
    page2 = "http://site.local/page2"
    calls = []

    def fake_get(url, **_kw):
        calls.append(url)
        r = MagicMock()
        r.raise_for_status.return_value = None
        r.headers = {"Content-Type": "text/html"}
        r.text = "<html><body><p>Resumed page.</p></body></html>"
        r.url = url
        return r

    with patch("flask_app.services.nutch.requests.get", side_effect=fake_get):
        pages, leftover = nutch._discover_urls(
            seed, max_depth=0, with_text=True, resume_queue=[(page2, 0)],
        )

    assert calls == [page2]
    assert [u for u, _, _ in pages] == [page2]
    assert leftover == []


def test_discover_urls_resume_queue_empty_list_is_a_noop():
    """
    Input: resume_queue=[] (previous run's frontier was fully exhausted)
    Output: no requests made, empty pages and leftover
    """
    from flask_app.services import nutch

    with patch("flask_app.services.nutch.requests.get") as mock_get:
        pages, leftover = nutch._discover_urls(
            "http://site.local/", with_text=True, resume_queue=[],
        )

    mock_get.assert_not_called()
    assert pages == []
    assert leftover == []
