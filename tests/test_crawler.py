"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Unit tests for flask_app/services/crawler.py.
    HTTP is mocked. The frontier is a temp SQLite file.
"""
# Imports
from unittest.mock import MagicMock, patch


# Functions
import pytest


@pytest.fixture(autouse=True)
def _no_site_meta(monkeypatch):
    """Keep BFS tests on page fetches: no robots.txt or sitemap probe."""
    from flask_app.services import crawler
    monkeypatch.setattr(crawler, "_site_meta", lambda *a, **k: ([], []))


def test_fetch_page_text_returns_stripped_text():
    """
    Input: mock HTTP response returning HTML
    Output: visible text with tags stripped, scripts excluded
    """
    from flask_app.services.crawler import _fetch_page_text

    html = ("<html><head><title>Test</title></head><body>"
            "<script>var x = 1;</script><nav>Menu</nav>"
            "<h1>Hello World</h1><p>This is a paragraph.</p>"
            "</body></html>")
    mock_resp = MagicMock()
    mock_resp.raise_for_status.return_value = None
    mock_resp.headers = {"Content-Type": "text/html"}
    mock_resp.text = html

    with patch("flask_app.services.crawler.requests.get", return_value=mock_resp):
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
    from flask_app.services.crawler import _fetch_page_text

    with patch("flask_app.services.crawler.requests.get", side_effect=ConnectionError("refused")):
        result = _fetch_page_text("http://example.com/page")

    assert result == "http://example.com/page"


def _drain(gen):
    """
    Input:  gen - an iter_discovered_pages generator
    Output: (pages, leftover)
    """
    pages = []
    while True:
        try:
            pages.append(next(gen))
        except StopIteration as stop:
            return pages, stop.value or []


def _db(tmp_path):
    return str(tmp_path / "crawler.sqlite")


def test_gone_page_marks_its_images_gone(tmp_path):
    """
    Input: a resumed run whose only queued URL answers 404, with an image row
    Output: the page and its image are recorded gone; the image is not fetched
    Details:
        A resume pass does not requeue indexed rows, so the image cannot reach
        the normal 404 branch. That isolates the cascade under test.
    """
    from flask_app.services import crawler

    seed = "http://site.local/"
    db = _db(tmp_path)
    conn = crawler._crawler_connect(db)
    conn.execute(
        "INSERT INTO pages (target_key, url, depth, state) VALUES ('t',?,0,'queued')",
        (seed,),
    )
    conn.execute(
        "INSERT INTO pages (target_key, url, depth, state, page_url)"
        " VALUES ('t','http://site.local/a.png',0,'indexed',?)",
        (seed,),
    )
    conn.commit()
    conn.close()

    fetched = []

    def fake_get(url, **_kw):
        fetched.append(url)
        r = MagicMock()
        r.status_code = 404
        r.url = url
        return r

    with patch("flask_app.services.crawler._get", side_effect=fake_get):
        _drain(crawler.iter_discovered_pages(seed, max_depth=2, db_path=db,
                                             target_key="t", resume=True))

    assert fetched == [seed]
    assert crawler.gone_urls(db, "t") == [seed, "http://site.local/a.png"]


def test_robots_skip_is_not_a_deletion(tmp_path):
    """
    Input: a known URL that robots.txt now disallows
    Output: state "skipped" and no gone row, so the index stage keeps its doc
    """
    from flask_app.services import crawler

    seed = "http://site.local/"
    db = _db(tmp_path)
    conn = crawler._crawler_connect(db)
    for url, state in ((seed, "queued"), ("http://site.local/private", "queued")):
        conn.execute(
            "INSERT INTO pages (target_key, url, depth, state) VALUES ('t',?,0,?)",
            (url, state),
        )
    conn.commit()
    conn.close()

    def fake_get(url, **_kw):
        r = MagicMock()
        r.raise_for_status.return_value = None
        r.headers = {"Content-Type": "text/html"}
        r.text = '<html><body><a href="/private">x</a></body></html>'
        r.url = url
        return r

    rules = [("/private", False)]
    with patch("flask_app.services.crawler._get", side_effect=fake_get), \
         patch("flask_app.services.crawler._site_meta", return_value=(rules, [])), \
         patch("flask_app.services.crawler._robots_rules", return_value=rules):
        _drain(crawler.iter_discovered_pages(seed, max_depth=2, db_path=db,
                                             target_key="t"))

    assert crawler.gone_urls(db, "t") == []
    conn = crawler._crawler_connect(db)
    states = dict(conn.execute("SELECT url, state FROM pages WHERE target_key='t'"))
    conn.close()
    assert states["http://site.local/private"] == "skipped"


def test_unvisited_row_survives_a_resumed_run(tmp_path):
    """
    Input: a resumed run with one queued URL and two known indexed rows
    Output: the known rows are never requested, stay indexed, and are not gone
    """
    from flask_app.services import crawler

    seed = "http://site.local/"
    db = _db(tmp_path)
    conn = crawler._crawler_connect(db)
    for url in (seed, "http://site.local/known", "http://site.local/untouched"):
        conn.execute(
            "INSERT INTO pages (target_key, url, depth, state) VALUES ('t',?,0,'indexed')",
            (url,),
        )
    # Only the seed is queued, so the other rows stay out of this run.
    conn.execute("UPDATE pages SET state='queued' WHERE target_key='t' AND url=?", (seed,))
    conn.commit()
    conn.close()

    fetched = []

    def fake_get(url, **_kw):
        fetched.append(url)
        r = MagicMock()
        r.raise_for_status.return_value = None
        r.headers = {"Content-Type": "text/html"}
        r.text = "<html><body>seed</body></html>"
        r.url = url
        return r

    with patch("flask_app.services.crawler._get", side_effect=fake_get):
        _drain(crawler.iter_discovered_pages(seed, max_depth=0, db_path=db,
                                             target_key="t", resume=True))

    assert fetched == [seed]
    assert crawler.gone_urls(db, "t") == []
    conn = crawler._crawler_connect(db)
    states = dict(conn.execute("SELECT url, state FROM pages WHERE target_key='t'"))
    conn.close()
    assert states["http://site.local/known"] == "indexed"
    assert states["http://site.local/untouched"] == "indexed"


def test_claim_fetched_hands_each_row_out_once(tmp_path):
    """
    Input: two fetched rows and two connections
    Output: each row is claimed exactly once, never by both connections
    """
    from flask_app.services import crawler

    db = _db(tmp_path)
    conn = crawler._crawler_connect(db)
    for url in ("http://site.local/a", "http://site.local/b"):
        conn.execute(
            "INSERT INTO pages (target_key, url, depth, state, text)"
            " VALUES ('t',?,0,'fetched','body')",
            (url,),
        )
    conn.commit()

    first = crawler.claim_fetched(conn, "t", 10)
    other = crawler._crawler_connect(db)
    second = crawler.claim_fetched(other, "t", 10)
    third = crawler.claim_fetched(conn, "t", 10)
    other.close()
    conn.close()

    claimed = [row[0] for row in first]
    assert sorted(claimed) == ["http://site.local/a", "http://site.local/b"]
    assert len(set(claimed)) == 2
    assert second == []
    assert third == []


def test_discover_urls_with_text_fetches_each_page_once(tmp_path):
    """
    Input: seed page linking to one same-host page
    Output: each page requested once
    """
    from flask_app.services import crawler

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

    with patch("flask_app.services.crawler._get", side_effect=fake_get):
        pages, leftover = _drain(crawler.iter_discovered_pages(
            seed, max_depth=1, db_path=_db(tmp_path),
        ))

    assert [u for u, _, _, _ in pages] == [seed, page2]
    by_url = {u: (title, text) for u, title, text, _ in pages}
    assert by_url[seed][0] == "Home Page"
    assert by_url[page2][0] == "Page Two"
    assert "Home" in by_url[seed][1]
    assert "Second page body" in by_url[page2][1]
    assert calls == [seed, page2]
    assert leftover == []


def test_discover_urls_title_falls_back_to_url_when_missing(tmp_path):
    """
    Input: page with no title tag
    Output: title falls back to the page URL
    """
    from flask_app.services import crawler

    seed = "http://site.local/"

    def fake_get(url, **_kw):
        r = MagicMock()
        r.raise_for_status.return_value = None
        r.headers = {"Content-Type": "text/html"}
        r.text = "<html><body><p>No title here.</p></body></html>"
        r.url = url
        return r

    with patch("flask_app.services.crawler._get", side_effect=fake_get):
        pages, leftover = _drain(crawler.iter_discovered_pages(
            seed, max_depth=0, db_path=_db(tmp_path),
        ))

    assert pages == [(seed, seed, "No title here.", [])]
    assert leftover == []


def test_discover_urls_with_text_skips_script_and_nav_content(tmp_path):
    """
    Input: seed page with title, script, nav, and body
    Output: script and nav text excluded
    """
    from flask_app.services import crawler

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

    with patch("flask_app.services.crawler._get", side_effect=fake_get):
        pages, leftover = _drain(crawler.iter_discovered_pages(
            seed, max_depth=0, db_path=_db(tmp_path),
        ))

    assert pages == [(seed, "Site Home", "Site Home Real body content.", [])]
    assert "var x = 1" not in pages[0][2]
    assert "Menu Link" not in pages[0][2]
    assert leftover == []


def test_discover_urls_returns_leftover_queue_when_max_urls_hit(tmp_path):
    """
    Input: seed linking to two pages, max_urls=1
    Output: leftover frontier contains the unfetched pages
    """
    from flask_app.services import crawler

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

    with patch("flask_app.services.crawler._get", side_effect=fake_get):
        pages, leftover = _drain(crawler.iter_discovered_pages(
            seed, max_depth=1, max_urls=1, db_path=_db(tmp_path),
        ))

    assert [u for u, _, _, _ in pages] == [seed]
    assert sorted(leftover) == [
        ("http://site.local/page2", 1),
        ("http://site.local/page3", 1),
    ]


def test_discover_urls_resume_skips_already_fetched_pages(tmp_path):
    """
    Input: first run fetches the seed only; second run resume=True
    Output: second run fetches leftover URLs, not the seed
    """
    from flask_app.services import crawler

    seed = "http://site.local/"
    page2 = "http://site.local/page2"
    db = _db(tmp_path)
    bodies = {
        seed: '<html><body><a href="/page2">next</a></body></html>',
        page2: "<html><body><p>Resumed page.</p></body></html>",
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

    with patch("flask_app.services.crawler._get", side_effect=fake_get):
        _drain(crawler.iter_discovered_pages(
            seed, max_depth=1, max_urls=1, db_path=db,
        ))
        pages, leftover = _drain(crawler.iter_discovered_pages(
            seed, max_depth=1, resume=True, db_path=db,
        ))

    assert calls == [seed, page2]
    assert [u for u, _, _, _ in pages] == [page2]
    assert leftover == []


def test_discover_urls_resume_with_empty_queue_is_a_noop(tmp_path):
    """
    Input: a finished crawl then resume=True
    Output: no further HTTP calls
    """
    from flask_app.services import crawler

    seed = "http://site.local/"
    db = _db(tmp_path)

    def fake_get(url, **_kw):
        r = MagicMock()
        r.raise_for_status.return_value = None
        r.headers = {"Content-Type": "text/html"}
        r.text = "<html><body><p>done</p></body></html>"
        r.url = url
        return r

    with patch("flask_app.services.crawler._get", side_effect=fake_get) as mock_get:
        _drain(crawler.iter_discovered_pages(seed, max_depth=0, db_path=db))
        mock_get.reset_mock()
        pages, leftover = _drain(crawler.iter_discovered_pages(
            seed, max_depth=0, resume=True, db_path=db,
        ))

    mock_get.assert_not_called()
    assert pages == []
    assert leftover == []


def test_iter_discovered_pages_caps_the_frontier(tmp_path):
    """
    Input: a page whose links would enqueue more URLs than max_frontier
    Output: leftover frontier never exceeds max_frontier
    """
    from flask_app.services import crawler

    seed = "http://site.local/"
    links = "".join(f'<a href="/p{i}">l</a>' for i in range(50))

    def fake_get(url, **_kw):
        r = MagicMock()
        r.raise_for_status.return_value = None
        r.headers = {"Content-Type": "text/html"}
        r.text = f"<html><body>{links}</body></html>"
        r.url = url
        return r

    with patch("flask_app.services.crawler._get", side_effect=fake_get):
        pages, leftover = _drain(crawler.iter_discovered_pages(
            seed, max_depth=5, max_urls=3, max_frontier=10, db_path=_db(tmp_path),
        ))

    assert len(leftover) <= 10
    assert len(pages) == 3


def test_discovered_pages_collects_same_host_images(tmp_path):
    """
    Input: page with relative, off-host, data, javascript, and duplicate imgs
    Output: only same-host http(s) images
    """
    from flask_app.services import crawler

    seed = "http://site.local/gallery"
    markup = (
        '<html><body>'
        '<img src="/a.png" alt="Alpha">'
        '<img src="http://other.local/x.png" alt="Off host">'
        '<img src="data:image/png;base64,AAA">'
        '<img src="javascript:void(0)">'
        '<img src="b.png" alt="">'
        '<img src="/a.png" alt="duplicate">'
        '</body></html>'
    )

    def fake_get(url, **_kw):
        r = MagicMock()
        r.raise_for_status.return_value = None
        r.headers = {"Content-Type": "text/html"}
        r.text = markup
        r.url = url
        return r

    with patch("flask_app.services.crawler._get", side_effect=fake_get):
        pages, _ = _drain(crawler.iter_discovered_pages(
            seed, max_depth=0, db_path=_db(tmp_path),
        ))

    assert pages[0][3] == [
        ("http://site.local/a.png", "Alpha"),
        ("http://site.local/b.png", ""),
    ]


def test_discovered_pages_caps_images_per_page(tmp_path):
    """
    Input: page with 25 same-host imgs
    Output: at most 20 images recorded
    """
    from flask_app.services import crawler

    seed = "http://site.local/"
    markup = "<html><body>" + "".join(
        f'<img src="/i{n}.png" alt="img {n}">' for n in range(25)
    ) + "</body></html>"

    def fake_get(url, **_kw):
        r = MagicMock()
        r.raise_for_status.return_value = None
        r.headers = {"Content-Type": "text/html"}
        r.text = markup
        r.url = url
        return r

    with patch("flask_app.services.crawler._get", side_effect=fake_get):
        pages, _ = _drain(crawler.iter_discovered_pages(
            seed, max_depth=0, db_path=_db(tmp_path),
        ))

    images = pages[0][3]
    assert len(images) == 20
    assert images[0] == ("http://site.local/i0.png", "img 0")
    assert images[-1] == ("http://site.local/i19.png", "img 19")


def test_discovered_pages_non_markup_has_no_images(tmp_path):
    """
    Input: a non-HTML body
    Output: images list is empty
    """
    from flask_app.services import crawler

    seed = "http://site.local/doc.pdf"

    def fake_get(url, **_kw):
        r = MagicMock()
        r.raise_for_status.return_value = None
        r.headers = {"Content-Type": "application/pdf"}
        r.text = ""
        r.url = url
        return r

    with patch("flask_app.services.crawler._get", side_effect=fake_get):
        pages, _ = _drain(crawler.iter_discovered_pages(
            seed, max_depth=0, db_path=_db(tmp_path),
        ))

    assert pages[0][3] == []


def test_normalize_url_collapses_spelling_variants():
    """
    Input: the same page written four ways
    Output: one canonical form
    """
    from flask_app.services.crawler import _normalize_url

    assert _normalize_url("HTTP://Site.Local:80") == "http://site.local/"
    assert _normalize_url("http://site.local/A#frag") == "http://site.local/A"
    assert _normalize_url("https://site.local:443/x?b=2") == "https://site.local/x?b=2"
    assert _normalize_url("https://site.local:8443/x") == "https://site.local:8443/x"


def test_crawl_fetches_one_url_per_normalized_variant(tmp_path):
    """
    Input: page linking to mixed-case host, default port, and fragment forms
    Output: the target page is fetched once
    """
    from flask_app.services import crawler

    seed = "http://site.local/"
    bodies = {
        seed: ('<html><body>'
               '<a href="HTTP://SITE.LOCAL:80/page2">a</a>'
               '<a href="/page2#top">b</a>'
               '</body></html>'),
        "http://site.local/page2": "<html><body><p>one</p></body></html>",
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

    with patch("flask_app.services.crawler._get", side_effect=fake_get):
        pages, _ = _drain(crawler.iter_discovered_pages(
            seed, max_depth=1, db_path=_db(tmp_path),
        ))

    assert [u for u, _, _, _ in pages] == [seed, "http://site.local/page2"]
    assert calls.count("http://site.local/page2") == 1


def _resp(status=200, text="", url="http://site.local/", headers=None):
    r = MagicMock()
    r.status_code = status
    r.text = text
    r.content = text.encode()
    r.url = url
    r.headers = headers if headers is not None else {"Content-Type": "text/html"}
    r.raise_for_status.return_value = None
    return r


def test_robots_rules_and_prefix_matching(monkeypatch):
    """
    Input: robots.txt with a * group and an override for one path
    Output: longest matching prefix decides; unrelated paths stay allowed
    """
    from flask_app.services import crawler

    body = "User-agent: *\nDisallow: /private\nAllow: /private/open\n"
    monkeypatch.setattr(crawler, "_get", lambda *a, **k: _resp(text=body))

    rules = crawler._robots_rules("http://site.local/", True, 10)

    assert crawler._allowed(rules, "http://site.local/private/x") is False
    assert crawler._allowed(rules, "http://site.local/private/open/x") is True
    assert crawler._allowed(rules, "http://site.local/public") is True


def test_robots_absent_allows_everything(monkeypatch):
    """
    Input: robots.txt answers 404
    Output: no rules, so every path is allowed
    """
    from flask_app.services import crawler

    resp = MagicMock()
    resp.status_code = 404
    monkeypatch.setattr(crawler, "_get", lambda *a, **k: resp)

    rules = crawler._robots_rules("http://site.local/", True, 10)

    assert rules == []
    assert crawler._allowed(rules, "http://site.local/anything") is True


def test_robots_equal_prefix_prefers_allow():
    """
    Input: Allow and Disallow on the same prefix
    Output: allowed, matching the documented tie rule
    """
    from flask_app.services import crawler

    assert crawler._allowed(
        [("/private", False), ("/private", True)],
        "http://site.local/private/x",
    ) is True


def test_sitemap_urls_keeps_same_host_only(monkeypatch):
    """
    Input: sitemap with two same-host URLs and one off-host URL
    Output: same-host URLs, normalized, deduplicated, cap respected
    """
    from flask_app.services import crawler

    xml = ("<urlset>"
           "<url><loc>http://SITE.local:80/a</loc></url>"
           "<url><loc>http://site.local/b#x</loc></url>"
           "<url><loc>http://other.local/c</loc></url>"
           "<url><loc>http://site.local/a</loc></url>"
           "</urlset>")
    monkeypatch.setattr(crawler, "_get", lambda *a, **k: _resp(text=xml))

    urls = crawler._sitemap_urls("http://site.local/", True, 10, "site.local", 10)

    assert urls == ["http://site.local/a", "http://site.local/b"]


def test_fetch_retries_503_then_succeeds(monkeypatch):
    """
    Input: first response 503, second 200
    Output: fetch returns the 200 and sleeps once
    """
    from flask_app.services import crawler

    calls = []
    sleeps = []

    def fake_get(url, **_kw):
        calls.append(url)
        return _resp(status=503) if len(calls) == 1 else _resp(text="ok")

    monkeypatch.setattr(crawler, "_get", fake_get)
    monkeypatch.setattr(crawler.time, "sleep", lambda s: sleeps.append(s))

    resp = crawler._fetch("http://site.local/", {}, True, 10)

    assert resp.status_code == 200
    assert len(calls) == 2
    assert sleeps and sleeps[0] > 0


def test_failure_requeues_then_marks_failed(tmp_path):
    """
    Input: the same URL failing _MAX_ATTEMPTS times
    Output: queued after the first failure, failed after the last
    """
    from flask_app.services import crawler

    conn = crawler._crawler_connect(_db(tmp_path))
    try:
        conn.execute(
            "INSERT INTO pages (target_key, url, depth, state) VALUES (?,?,?,?)",
            ("k", "http://site.local/x", 0, "in_flight"),
        )
        conn.commit()
        states = [
            crawler._record_failure(conn, "k", "http://site.local/x")
            for _ in range(crawler._MAX_ATTEMPTS)
        ]
    finally:
        conn.close()

    assert states[0] == "queued"
    assert states[-1] == "failed"


def test_resumed_run_sends_validators_and_skips_unchanged_body(tmp_path, monkeypatch):
    """
    Input: a queued page whose validators are already stored
    Output: the resumed request carries If-None-Match and a 304 yields nothing
    """
    from flask_app.services import crawler

    seed = "http://site.local/"
    db = _db(tmp_path)
    seen_headers = []

    def first_get(url, **kw):
        return _resp(text="<html><title>T</title><body>same body</body></html>",
                     url=url, headers={"Content-Type": "text/html", "ETag": '"v1"'})

    def second_get(url, **kw):
        seen_headers.append(kw.get("headers"))
        return _resp(status=304, url=url)

    monkeypatch.setattr(crawler, "_get", first_get)
    _drain(crawler.iter_discovered_pages(seed, max_depth=0, db_path=db))

    # The index stage marks the row indexed; a later incremental crawl
    # requeues it and revalidates the stored body.
    conn = crawler._crawler_connect(db)
    conn.execute("UPDATE pages SET state='queued'")
    conn.commit()
    conn.close()

    monkeypatch.setattr(crawler, "_get", second_get)
    pages, _ = _drain(crawler.iter_discovered_pages(
        seed, max_depth=0, db_path=db, resume=True))
    assert pages == []
    assert seen_headers[0].get("If-None-Match") == '"v1"'
    assert crawler.gone_urls(db, "default") == []


def test_full_pass_requests_the_body_even_with_validators(tmp_path, monkeypatch):
    """
    Input: validators stored, then a full pass over the same page
    Output: no conditional headers, so the body and its links are read
    Details:
        A 304 returns no body and therefore no links. A full pass that skipped
        the body could never discover new pages from an unchanged one.
    """
    from flask_app.services import crawler

    seed = "http://site.local/"
    db = _db(tmp_path)
    seen_headers = []

    def first_get(url, **kw):
        return _resp(text="<html><body>same body</body></html>", url=url,
                     headers={"Content-Type": "text/html", "ETag": '"v1"'})

    def second_get(url, **kw):
        seen_headers.append(kw.get("headers"))
        return _resp(text="<html><body>same body</body></html>", url=url,
                     headers={"Content-Type": "text/html"})

    monkeypatch.setattr(crawler, "_get", first_get)
    _drain(crawler.iter_discovered_pages(seed, max_depth=0, db_path=db))

    conn = crawler._crawler_connect(db)
    conn.execute("UPDATE pages SET state='indexed'")
    conn.commit()
    conn.close()

    monkeypatch.setattr(crawler, "_get", second_get)
    _drain(crawler.iter_discovered_pages(seed, max_depth=0, db_path=db))

    assert "If-None-Match" not in seen_headers[0]
def test_crawl_seeds_sitemap_urls(monkeypatch, tmp_path):
    """
    Input: a sitemap listing one extra same-host page
    Output: both the seed and the sitemap page are fetched
    """
    from flask_app.services import crawler

    seed = "http://site.local/"
    extra = "http://site.local/extra"
    monkeypatch.setattr(crawler, "_site_meta", lambda *a, **k: ([], [extra]))

    def fake_get(url, **_kw):
        return _resp(text="<html><body>body</body></html>", url=url)

    monkeypatch.setattr(crawler, "_get", fake_get)
    pages, _ = _drain(crawler.iter_discovered_pages(
        seed, max_depth=1, db_path=_db(tmp_path),
    ))

    assert sorted(u for u, _, _, _ in pages) == [seed, extra]


def test_crawl_ignores_sitemap_at_depth_zero(monkeypatch, tmp_path):
    """
    Input: depth 0 (seed only) with a sitemap available
    Output: only the seed is fetched
    """
    from flask_app.services import crawler

    seed = "http://site.local/"
    monkeypatch.setattr(crawler, "_site_meta",
                        lambda *a, **k: ([], ["http://site.local/extra"]))
    monkeypatch.setattr(
        crawler, "_get",
        lambda url, **_kw: _resp(text="<html><body>b</body></html>", url=url),
    )

    pages, _ = _drain(crawler.iter_discovered_pages(
        seed, max_depth=0, db_path=_db(tmp_path),
    ))

    assert [u for u, _, _, _ in pages] == [seed]


def test_unbounded_crawl_terminates_on_visited_urls(tmp_path):
    """
    Input: a link cycle A->B->C->A with no depth, URL, or frontier cap
    Output: each URL fetched once; nothing is left queued
    """
    from flask_app.services import crawler

    seed = "http://site.local/"
    pages = {
        seed: '<a href="/b">b</a><a href="/c">c</a>',
        "http://site.local/b": '<a href="/">a</a><a href="/c">c</a>',
        "http://site.local/c": '<a href="/">a</a><a href="/b">b</a>',
    }
    calls = []

    def fake_get(url, **_kw):
        calls.append(url)
        r = MagicMock()
        r.raise_for_status.return_value = None
        r.headers = {"Content-Type": "text/html"}
        r.text = f"<html><body>{pages.get(url, '')}</body></html>"
        r.url = url
        return r

    db = _db(tmp_path)
    with patch("flask_app.services.crawler._get", side_effect=fake_get):
        yielded, leftover = _drain(crawler.iter_discovered_pages(
            seed, max_depth=-1, max_urls=0, max_frontier=0, db_path=db,
            target_key="t"))

    assert sorted(calls) == sorted(pages)
    assert leftover == []
    assert len(yielded) == 3


def test_unbounded_frontier_keeps_every_link(tmp_path):
    """
    Input: a page with 40 links, no frontier cap
    Output: all 40 URLs sit in the frontier
    """
    from flask_app.services import crawler

    seed = "http://site.local/"
    links = "".join(f'<a href="/p{i}">l</a>' for i in range(40))
    seen = []

    def fake_get(url, **_kw):
        seen.append(url)
        r = MagicMock()
        r.raise_for_status.return_value = None
        r.headers = {"Content-Type": "text/html"}
        body = links if url == seed else "leaf"
        r.text = f"<html><body>{body}</body></html>"
        r.url = url
        return r

    db = _db(tmp_path)
    with patch("flask_app.services.crawler._get", side_effect=fake_get):
        _drain(crawler.iter_discovered_pages(
            seed, max_depth=-1, max_urls=0, max_frontier=0, db_path=db,
            target_key="t"))

    conn = crawler._crawler_connect(db)
    total = conn.execute("SELECT COUNT(*) FROM pages WHERE target_key='t'").fetchone()[0]
    conn.close()
    assert total == 41


def test_normalize_url_rejects_non_numeric_port():
    """
    Input: a URL whose authority carries a non-numeric port
    Output: empty string, no exception
    """
    from flask_app.services import crawler

    assert crawler._normalize_url("http://example.com:10.1177/x") == ""


def test_crawl_survives_a_malformed_port_link(tmp_path):
    """
    Input: a page linking to an authority with a non-numeric port
    Output: the page is fetched and the bad link is dropped, not fatal
    """
    from flask_app.services import crawler

    seed = "http://site.local/"

    def fake_get(url, **_kw):
        r = MagicMock()
        r.raise_for_status.return_value = None
        r.headers = {"Content-Type": "text/html"}
        r.text = '<html><body><a href="//doi.example:10.1177/abc">x</a>ok</body></html>'
        r.url = url
        return r

    db = _db(tmp_path)
    with patch("flask_app.services.crawler._get", side_effect=fake_get):
        pages, _ = _drain(crawler.iter_discovered_pages(
            seed, max_depth=1, max_urls=0, max_frontier=0, db_path=db))

    assert [u for u, _, _, _ in pages] == [seed]
    conn = crawler._crawler_connect(db)
    assert conn.execute("SELECT COUNT(*) FROM pages").fetchone()[0] == 1
    conn.close()


def test_links_only_stores_titles_without_bodies(tmp_path):
    """
    Input: a page with links and images, crawled in links-only mode
    Output: the row is titled with no body text, no images, and links are queued
    """
    from flask_app.services import crawler

    seed = "http://site.local/"
    html = ('<html><title>Home</title><body>'
            '<p>a long body that must not be stored</p>'
            '<a href="/next">n</a><img src="/pic.png" alt="pic">'
            '</body></html>')

    def fake_get(url, **_kw):
        r = MagicMock()
        r.raise_for_status.return_value = None
        r.headers = {"Content-Type": "text/html"}
        r.text = html
        r.url = url
        return r

    db = _db(tmp_path)
    with patch("flask_app.services.crawler._get", side_effect=fake_get):
        _drain(crawler.iter_discovered_pages(
            seed, max_depth=-1, max_urls=0, max_frontier=0, db_path=db,
            target_key="t", links_only=True))

    conn = crawler._crawler_connect(db)
    row = conn.execute(
        "SELECT state, title, text, content_type FROM pages WHERE url=?", (seed,)
    ).fetchone()
    image_rows = conn.execute(
        "SELECT COUNT(*) FROM pages WHERE content_type LIKE 'image/%'").fetchone()[0]
    linked = conn.execute(
        "SELECT state, text FROM pages WHERE url='http://site.local/next'"
    ).fetchone()
    conn.close()

    assert row[0] == "titled"
    assert row[1] == "Home"
    assert row[2] is None
    assert image_rows == 0
    assert linked[0] == "titled" and linked[1] is None


def test_max_urls_negative_one_means_no_limit(tmp_path):
    """
    Input: max_urls = -1 and a five-hop chain with a back edge
    Output: every reachable URL is fetched once; the queue ends empty
    """
    from flask_app.services import crawler

    seed = "http://site.local/"
    pages = {}
    for i in range(5):
        url = seed if i == 0 else f"http://site.local/p{i}"
        nxt = f"http://site.local/p{i + 1}" if i < 4 else seed
        pages[url] = f'<a href="{nxt}">next</a>'
    calls = []

    def fake_get(url, **_kw):
        calls.append(url)
        r = MagicMock()
        r.raise_for_status.return_value = None
        r.headers = {"Content-Type": "text/html"}
        r.text = f"<html><title>{url}</title><body>{pages[url]}</body></html>"
        r.url = url
        return r

    with patch("flask_app.services.crawler._get", side_effect=fake_get):
        yielded, leftover = _drain(crawler.iter_discovered_pages(
            seed, max_depth=-1, max_urls=-1, max_frontier=-1,
            db_path=_db(tmp_path), target_key="t"))

    assert sorted(calls) == sorted(pages)
    assert len(yielded) == 5
    assert leftover == []
