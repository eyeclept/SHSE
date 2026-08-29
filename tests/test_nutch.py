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


def _drain(gen):
    """
    Input:  gen - an iter_discovered_pages generator
    Output: (pages, leftover) - list of yielded (url, title, text) tuples, and
            the generator's return value (the leftover frontier)
    Details:
        iter_discovered_pages streams pages instead of building a list, and
        hands back the leftover frontier as the generator's return value, which
        Python surfaces as StopIteration.value. Tests that want the whole batch
        at once drain it through here.
    """
    pages = []
    while True:
        try:
            pages.append(next(gen))
        except StopIteration as stop:
            return pages, stop.value or []


def test_discover_urls_with_text_fetches_each_page_once():
    """
    Input: seed page linking to one same-host page; iter_discovered_pages
    Output: [(url, title, text), ...] with title and text from the same fetch.
            Each page is requested once. There is no second GET for text.
    Details:
        Regression test for efficiency finding #3.
        Discovery used to fetch each URL twice: once for links, once for text.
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
        pages, leftover = _drain(nutch.iter_discovered_pages(seed, max_depth=1))

    assert [u for u, _, _ in pages] == [seed, page2]
    by_url = {u: (title, text) for u, title, text in pages}
    assert by_url[seed][0] == "Home Page"
    assert by_url[page2][0] == "Page Two"
    assert "Home" in by_url[seed][1]
    assert "Second page body" in by_url[page2][1]
    # Each page is fetched once. The double-fetch is gone.
    assert calls == [seed, page2]
    # BFS is exhausted. The frontier has no remaining links.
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
        pages, leftover = _drain(nutch.iter_discovered_pages(seed, max_depth=0))

    assert pages == [(seed, seed, "No title here.")]
    assert leftover == []


def test_discover_urls_with_text_skips_script_and_nav_content():
    """
    Input: seed page with <title>, <script>, <nav>, and real body content
    Output: title captured correctly. Script and nav text are excluded from the body.
    Details:
        Regression test for efficiency finding #2 (03-crawl-indexing-pipeline).
        iter_discovered_pages parses the page body once.
        A combined extractor replaces separate title and text parser passes.
        This test checks that both behaviors still hold together.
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
        pages, leftover = _drain(nutch.iter_discovered_pages(seed, max_depth=0))

    # Neither the old _TextExtractor nor the combined extractor skips <title>
    # content from the body text. Title is not in _skip_tags.
    # This matches _extract_text() behavior. It is not a regression.
    assert pages == [(seed, "Site Home", "Site Home Real body content.")]
    assert "var x = 1" not in pages[0][2]
    assert "Menu Link" not in pages[0][2]
    assert leftover == []


def test_discover_urls_returns_leftover_queue_when_max_urls_hit():
    """
    Input: seed linking to two pages, max_urls=1 (only the seed itself fits)
    Output: leftover frontier contains the undiscovered pages.
            A later call can resume without fetching the seed again.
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
        pages, leftover = _drain(nutch.iter_discovered_pages(seed, max_depth=1, max_urls=1))

    assert [u for u, _, _ in pages] == [seed]
    assert sorted(leftover) == [
        ("http://site.local/page2", 1),
        ("http://site.local/page3", 1),
    ]


def test_discover_urls_resume_queue_skips_already_processed_pages():
    """
    Input: resume_queue seeded with a page that was never fetched, seed
           deliberately absent from resume_queue
    Output: discovery starts from the resumed frontier, not the seed.
            Only the resumed URL is fetched.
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
        pages, leftover = _drain(nutch.iter_discovered_pages(
            seed, max_depth=0, resume_queue=[(page2, 0)],
        ))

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
        pages, leftover = _drain(nutch.iter_discovered_pages(
            "http://site.local/", resume_queue=[],
        ))

    mock_get.assert_not_called()
    assert pages == []
    assert leftover == []


def test_iter_discovered_pages_caps_the_frontier():
    """
    Input:  a page whose links would enqueue far more URLs than max_frontier
    Output: the leftover frontier never exceeds max_frontier
    Details:
        Regression test for the crawl that died persisting a 148MB
        frontier_state: on a densely cross-linked corpus the
        discovered-but-unfetched queue outruns max_urls by orders of
        magnitude. Bounding it keeps both the crawler's memory and the
        persisted frontier finite. Dropped URLs are simply rediscovered
        later, since `visited` is deliberately not persisted.
    """
    from flask_app.services import nutch

    seed = "http://site.local/"
    links = "".join(f'<a href="/p{i}">l</a>' for i in range(50))

    def fake_get(url, **_kw):
        r = MagicMock()
        r.raise_for_status.return_value = None
        r.headers = {"Content-Type": "text/html"}
        r.text = f"<html><body>{links}</body></html>"
        r.url = url
        return r

    with patch("flask_app.services.nutch.requests.get", side_effect=fake_get):
        pages, leftover = _drain(nutch.iter_discovered_pages(
            seed, max_depth=5, max_urls=3, max_frontier=10,
        ))

    assert len(leftover) <= 10
    assert len(pages) == 3
