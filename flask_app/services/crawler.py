"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Same-host BFS crawler used by Huey consumer. The frontier lives in
    SQLite so a dense link graph does not grow a Python deque or a JSON
    blob in MariaDB. Also extracts plain text from HTML pages.
"""
# Imports
import hashlib
import logging
import os
import sqlite3
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime
from html.parser import HTMLParser

import requests

# Module logger. Defined before Globals so it is available everywhere below
logger = logging.getLogger(__name__)

# Globals

# Hard cap on queued (discovered but not fetched) rows per target in SQLite.
# A densely cross-linked corpus enqueues links faster than max_urls retires
# them. Rows past this cap are not inserted this run; an incremental run
# continues from remaining queued rows.
_MAX_FRONTIER_URLS = 20000

# Per-page cap on <img> sources recorded for image indexing. A page with a
# thumbnail grid can list hundreds of images; 20 keeps the image document
# volume tied to the page budget instead of to the markup.
_MAX_IMAGES_PER_PAGE = 20

# Queued rows claimed per transaction. One SELECT plus one executemany per
# batch instead of two statements and a commit per page.
_POP_BATCH = 32

# Transient statuses get a retry with exponential backoff before the row is
# counted as a failure. Attempts persist in SQLite so a resume does not loop
# on the same dead URL forever.
_RETRY_STATUS = (429, 503)
_MAX_ATTEMPTS = 3
_RETRY_BACKOFF = 2.0

# One pooled session per process. A same-host BFS reopens no connections.
_HTTP_SESSION = None


def _get(url, **kwargs):
    """
    Input: url, kwargs for Session.get
    Output: requests.Response
    Details:
        Lazily builds a pooled Session so every page fetch reuses TCP and TLS
        state. Tests patch this function.
    """
    global _HTTP_SESSION
    if _HTTP_SESSION is None:
        session = requests.Session()
        adapter = requests.adapters.HTTPAdapter(pool_connections=8, pool_maxsize=8)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        _HTTP_SESSION = session
    return _HTTP_SESSION.get(url, **kwargs)

class _TextExtractor(HTMLParser):
    """Tag-stripping HTMLParser that skips scripts, styles, and nav blocks."""
    def __init__(self):
        super().__init__()
        self._parts = []
        self._skip = False
        self._skip_tags = {"script", "style", "nav", "header", "footer", "noscript"}

    def handle_starttag(self, tag, attrs):
        if tag in self._skip_tags:
            self._skip = True

    def handle_endtag(self, tag):
        if tag in self._skip_tags:
            self._skip = False

    def handle_data(self, data):
        if not self._skip:
            stripped = data.strip()
            if stripped:
                self._parts.append(stripped)

    def get_text(self):
        return " ".join(self._parts)


class _TitleExtractor(HTMLParser):
    """HTMLParser that captures the text content of the <title> tag."""
    def __init__(self):
        super().__init__()
        self._in_title = False
        self._parts = []

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self._in_title = True

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self._parts.append(data)

    def get_title(self):
        return " ".join(" ".join(self._parts).split())


class _TextTitleExtractor(HTMLParser):
    """
    One HTMLParser pass yielding text, title, images, and links.
    Separate extractors would decode and scan the same body twice.
    """
    def __init__(self):
        super().__init__()
        self._skip = False
        self._skip_tags = {"script", "style", "nav", "header", "footer", "noscript"}
        self._text_parts = []
        self._in_title = False
        self._title_parts = []
        self._images = []
        self._links = []

    def handle_starttag(self, tag, attrs):
        if tag in self._skip_tags:
            self._skip = True
        if tag == "title":
            self._in_title = True
        if tag == "img":
            self._images.append(_img_src_alt(attrs))
        if tag == "a":
            for name, value in attrs:
                if name == "href" and value and not value.startswith(
                    ("#", "javascript:", "mailto:", "data:")
                ):
                    self._links.append(value)

    def handle_endtag(self, tag):
        if tag in self._skip_tags:
            self._skip = False
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self._title_parts.append(data)
        if not self._skip:
            stripped = data.strip()
            if stripped:
                self._text_parts.append(stripped)

    def get_text(self):
        return " ".join(self._text_parts)

    def get_title(self):
        return " ".join(" ".join(self._title_parts).split())

    def get_images(self):
        return list(self._images)

    def get_links(self):
        return list(self._links)


def _img_src_alt(attrs):
    """
    Input: attrs - list of (name, value) attribute pairs from an <img> tag
    Output: tuple (src, alt), both str; either may be empty
    Details:
        Normalizes None values and whitespace so callers can filter on src and
        treat alt as optional text.
    """
    found = {"src": "", "alt": ""}
    for name, value in attrs:
        key = (name or "").lower()
        if key in found and value:
            found[key] = value.strip()
    return found["src"], found["alt"]

# Functions
def _extract_text(resp, fallback_url):
    """
    Input:
        resp         - requests.Response, already fetched with status checked
        fallback_url - str returned when the body has no extractable text
    Output:
        str - visible plain text, or fallback_url for non-markup/empty bodies
    Details:
        Tag-stripping extraction shared by _fetch_page_text and iter_discovered_pages so
        a page fetched once during discovery does not need a second fetch just to
        extract its text. Only HTML/XML bodies are parsed. Anything else returns
        the fallback URL.
    """
    content_type = resp.headers.get("Content-Type", "")
    if "html" not in content_type and "xml" not in content_type:
        return fallback_url
    extractor = _TextExtractor()
    extractor.feed(resp.text)
    text = extractor.get_text()
    return text if text.strip() else fallback_url


def _extract_title(resp, fallback_url):
    """
    Input:
        resp         - requests.Response, already fetched with status checked
        fallback_url - str returned when no <title> tag is present or empty
    Output:
        str - the page <title> tag content (whitespace-collapsed), or
        fallback_url when the body has no title or is not markup
    Details:
        Shares one response body with _extract_text so discovery still fetches
        each page exactly once.
    """
    content_type = resp.headers.get("Content-Type", "")
    if "html" not in content_type and "xml" not in content_type:
        return fallback_url
    extractor = _TitleExtractor()
    extractor.feed(resp.text)
    title = extractor.get_title()
    return title if title.strip() else fallback_url


def _fetch_page_text(url, tls_verify=True, timeout=10):
    """
    Input:
        url        - str, fully-qualified URL to fetch
        tls_verify - bool, whether to verify TLS certificates
        timeout    - int, request timeout in seconds
    Output:
        str - visible plain text extracted from the HTML response body,
              or the URL itself when fetching or parsing fails
    Details:
        Uses requests.get() to fetch the page and stdlib html.parser to strip
        tags. Falls back to the URL string on any error (network, timeout,
        encoding) so callers always receive a non-empty string to index.
    """
    try:
        resp = requests.get(url, timeout=timeout, verify=tls_verify)
        resp.raise_for_status()
        return _extract_text(resp, url)
    except Exception:
        logger.warning("_fetch_page_text failed for %s — indexing URL only", url, exc_info=True)
        return url


def _absolute_images(image_pairs, page_url, base_host, cap=_MAX_IMAGES_PER_PAGE):
    """
    Input:
        image_pairs - list of (src, alt) pulled from _TextTitleExtractor
        page_url    - str, the page the images were found on
        base_host   - str, netloc every image URL must stay on
        cap         - int, maximum images returned (default 20)
    Output: list[(absolute_url, alt)] deduplicated, in document order
    Details:
        Resolves relative sources against the page URL, drops data: and
        javascript: sources, drops off-host and non-http(s) URLs, strips
        fragments, and stops at cap. Alt text may be empty.
    """
    out = []
    seen = set()
    for src, alt in image_pairs:
        if len(out) >= cap:
            break
        low = src.lower()
        if not src or low.startswith(("data:", "javascript:")):
            continue
        abs_url = urllib.parse.urljoin(page_url, src).split("#")[0]
        parsed = urllib.parse.urlparse(abs_url)
        if parsed.scheme not in ("http", "https") or parsed.netloc != base_host:
            continue
        if abs_url in seen:
            continue
        seen.add(abs_url)
        out.append((abs_url, alt))
    return out


def _normalize_url(url):
    """
    Input: url - absolute http(s) URL, fragment allowed
    Output: str - canonical URL used as the frontier key
    Details:
        Lowercases scheme and host, drops a default port, keeps an empty path
        as /, strips the fragment, and preserves the query. Two spellings of
        the same page collapse to one row, so the crawler fetches it once.
        Returns "" for URLs with a non-numeric port.
    """
    parsed = urllib.parse.urlparse(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port
    except ValueError:
        # Malformed links such as a DOI path pasted into the authority give a
        # non-numeric port. They are not crawlable URLs; the caller drops them.
        logger.warning("crawler: unusable port in %r", url)
        return ""
    if port and ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        port = None
    netloc = host if port is None else f"{host}:{port}"
    path = parsed.path or "/"
    return urllib.parse.urlunparse((scheme, netloc, path, "", parsed.query, ""))


def _fetch(url, headers, tls_verify, timeout):
    """
    Input: url; headers - conditional request headers; tls_verify; timeout
    Output: requests.Response, or None when every attempt failed with a
            transient status
    Details:
        Retries 429 and 503 with exponential backoff, honouring Retry-After
        when the server sends one. Other statuses return at once so the
        caller's raise_for_status decides.
    """
    last = None
    for attempt in range(_MAX_ATTEMPTS):
        last = _get(url, headers=headers, timeout=timeout,
                    verify=tls_verify, allow_redirects=True)
        if last.status_code not in _RETRY_STATUS:
            return last
        if attempt + 1 == _MAX_ATTEMPTS:
            break
        wait = _RETRY_BACKOFF * (2 ** attempt)
        retry_after = (last.headers or {}).get("Retry-After")
        try:
            wait = max(wait, float(retry_after))
        except (TypeError, ValueError):
            pass
        logger.info("crawler: %s answered %s; retrying in %.1fs",
                    url, last.status_code, wait)
        time.sleep(wait)
    return last


def _load_validator(conn, target_key, url):
    """
    Input: conn, target_key, url
    Output: tuple (etag, last_modified), each str or None
    """
    row = conn.execute(
        "SELECT etag, last_modified FROM validators"
        " WHERE target_key=? AND url=?",
        (target_key, url),
    ).fetchone()
    return row if row else (None, None)


def _save_validator(conn, target_key, url, etag, last_modified):
    """
    Input: conn, target_key, url, ETag, Last-Modified
    Output: None
    """
    conn.execute(
        "INSERT INTO validators (target_key, url, etag, last_modified)"
        " VALUES (?,?,?,?)"
        " ON CONFLICT(target_key, url) DO UPDATE SET"
        " etag=excluded.etag, last_modified=excluded.last_modified",
        (target_key, url, etag, last_modified),
    )


def _robots_rules(seed_url, tls_verify, timeout):
    """
    Input: seed_url, tls_verify, timeout
    Output: list[(path_prefix, allow_bool)] for the User-agent: * group
    Details:
        Fetches /robots.txt once per run. An absent or unreadable file yields
        no rules, which means everything is allowed. Only prefix matching is
        supported; wildcard and regex rules are ignored.
    """
    parsed = urllib.parse.urlparse(_normalize_url(seed_url))
    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    try:
        resp = _get(robots_url, timeout=timeout, verify=tls_verify)
        if resp.status_code != 200:
            return []
        body = resp.text
    except Exception:
        logger.info("crawler: no robots.txt at %s", robots_url, exc_info=True)
        return []

    rules = []
    in_star = False
    for raw in body.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        field, value = line.split(":", 1)
        field = field.strip().lower()
        value = value.strip()
        if field == "user-agent":
            in_star = value == "*"
            continue
        if not in_star or field not in ("allow", "disallow") or not value:
            continue
        rules.append((value, field == "allow"))
    return rules


def _allowed(rules, url):
    """
    Input: rules from _robots_rules; url to test
    Output: bool - longest matching prefix wins; ties favour Allow; no match
            means allowed
    """
    if not rules:
        return True
    path = urllib.parse.urlparse(url).path or "/"
    best = None
    for prefix, allow in rules:
        if path.startswith(prefix):
            if best is None or len(prefix) > len(best[0]):
                best = (prefix, allow)
            elif len(prefix) == len(best[0]) and allow and not best[1]:
                best = (prefix, allow)
    return True if best is None else best[1]


def _sitemap_urls(seed_url, tls_verify, timeout, base_host, cap):
    """
    Input: seed_url, tls_verify, timeout, base_host, cap
    Output: list[str] canonical same-host URLs from /sitemap.xml
    Details:
        One request replaces hundreds of discovery hops on sites that publish
        a sitemap. Missing, malformed, or cross-host entries are dropped.
    """
    parsed = urllib.parse.urlparse(_normalize_url(seed_url))
    sitemap_url = f"{parsed.scheme}://{parsed.netloc}/sitemap.xml"
    try:
        resp = _get(sitemap_url, timeout=timeout, verify=tls_verify)
        if resp.status_code != 200:
            return []
        root = ET.fromstring(resp.content)
    except Exception:
        logger.info("crawler: no usable sitemap at %s", sitemap_url, exc_info=True)
        return []

    urls = []
    seen = set()
    for node in root.iter():
        if not node.tag.endswith("loc") or not (node.text or "").strip():
            continue
        url = _normalize_url(node.text.strip())
        parsed_url = urllib.parse.urlparse(url)
        if parsed_url.scheme not in ("http", "https") or parsed_url.netloc != base_host:
            continue
        if url in seen:
            continue
        seen.add(url)
        urls.append(url)
        if len(urls) >= cap:
            break
    return urls


def _site_meta(seed_url, tls_verify, timeout, base_host, cap):
    """
    Input: seed_url, tls_verify, timeout, base_host, cap
    Output: (robots_rules, sitemap_urls)
    Details:
        One seam for the two site-level documents a run reads before BFS.
        Tests replace this function instead of exercising robots and sitemap
        parsing on every crawl case.
    """
    return (
        _robots_rules(seed_url, tls_verify, timeout),
        _sitemap_urls(seed_url, tls_verify, timeout, base_host, cap),
    )


def _crawler_connect(db_path):
    """
    Input: db_path - str, SQLite file path
    Output: sqlite3.Connection with pages table ready
    """
    directory = os.path.dirname(db_path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS pages ("
        " target_key TEXT NOT NULL,"
        " url TEXT NOT NULL,"
        " depth INTEGER NOT NULL,"
        " state TEXT NOT NULL,"
        " PRIMARY KEY (target_key, url)"
        ")"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS pages_queued"
        " ON pages(target_key, state, depth, url)"
    )
    columns = {row[1] for row in conn.execute("PRAGMA table_info(pages)")}
    extra = {
        "attempts": "INTEGER NOT NULL DEFAULT 0",
        "title": "TEXT",
        "text": "TEXT",
        "content_type": "TEXT",
        "content_hash": "TEXT",
        "page_url": "TEXT",
        "fetched_at": "TEXT",
        "description": "TEXT",
        "described_at": "TEXT",
    }
    for name, decl in extra.items():
        if name not in columns:
            conn.execute(f"ALTER TABLE pages ADD COLUMN {name} {decl}")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS validators ("
        " target_key TEXT NOT NULL,"
        " url TEXT NOT NULL,"
        " etag TEXT,"
        " last_modified TEXT,"
        " PRIMARY KEY (target_key, url)"
        ")"
    )
    return conn


def _record_failure(conn, target_key, url):
    """
    Input: conn, target_key, url that failed this attempt
    Output: str - new state, "queued" while attempts remain, else "failed"
    Details:
        Attempts persist so a resume stops retrying a dead URL after
        _MAX_ATTEMPTS runs.
    """
    row = conn.execute(
        "SELECT attempts FROM pages WHERE target_key=? AND url=?",
        (target_key, url),
    ).fetchone()
    attempts = (row[0] if row else 0) + 1
    state = "failed" if attempts >= _MAX_ATTEMPTS else "queued"
    conn.execute(
        "UPDATE pages SET state=?, attempts=? WHERE target_key=? AND url=?",
        (state, attempts, target_key, url),
    )
    return state


def _queued_count(conn, target_key):
    row = conn.execute(
        "SELECT COUNT(*) FROM pages WHERE target_key=? AND state='queued'",
        (target_key,),
    ).fetchone()
    return int(row[0]) if row else 0

def claim_fetched(conn, target_key, limit):
    """
    Input: conn, target_key, limit
    Output: list of (url, depth, title, text, content_type, page_url,
            fetched_at) tuples for rows ready to index
    Details:
        Rows in state "fetched" hold the page text and rows in "titled" hold
        only the title from a links-only pass. Claiming moves them to
        "indexing". The SELECT and UPDATE are separate statements, so two
        concurrent passes can claim the same row.
    """
    rows = conn.execute(
        "SELECT url, depth, title, text, content_type, page_url, fetched_at"
        " FROM pages WHERE target_key=? AND state IN ('fetched','titled')"
        " ORDER BY rowid ASC LIMIT ?",
        (target_key, limit),
    ).fetchall()
    conn.executemany(
        "UPDATE pages SET state='indexing' WHERE target_key=? AND url=?",
        [(target_key, row[0]) for row in rows],
    )
    conn.commit()
    return rows


def finish_index(conn, target_key, url, ok):
    """
    Input: conn, target_key, url, ok - True when the index write succeeded
    Output: str - new state
    Details:
        A failed write keeps the row and its attempts counter. The same pass
        claims it again; after _MAX_ATTEMPTS it becomes "index_failed", later
        passes skip it, and the crawl result is untouched.
    """
    if ok:
        conn.execute(
            "UPDATE pages SET state='indexed', attempts=0"
            " WHERE target_key=? AND url=?",
            (target_key, url),
        )
        return "indexed"
    row = conn.execute(
        "SELECT attempts FROM pages WHERE target_key=? AND url=?",
        (target_key, url),
    ).fetchone()
    attempts = (row[0] if row else 0) + 1
    state = "index_failed" if attempts >= _MAX_ATTEMPTS else "fetched"
    conn.execute(
        "UPDATE pages SET state=?, attempts=? WHERE target_key=? AND url=?",
        (state, attempts, target_key, url),
    )
    return state


def row_count(db_path, target_key):
    """
    Input: db_path, target_key
    Output: int - total frontier rows for the target, any state
    """
    conn = _crawler_connect(db_path)
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM pages WHERE target_key=?", (target_key,)
        ).fetchone()
        return int(row[0]) if row else 0
    finally:
        conn.close()


def gone_urls(db_path, target_key):
    """
    Input: db_path, target_key
    Output: list of str - URLs recorded gone for this target: pages that
            answered 404/410, plus image rows whose page is gone
    Details:
        Only these URLs are safe to drop from the index. A page that was not
        re-fetched this run (304, unchanged body, or never queued) is not gone.
    """
    conn = _crawler_connect(db_path)
    try:
        return [
            row[0] for row in conn.execute(
                "SELECT url FROM pages WHERE target_key=? AND state='gone'",
                (target_key,),
            )
        ]
    finally:
        conn.close()


def queued_urls(db_path, target_key):
    """
    Input: db_path, target_key
    Output: int queued row count for the target
    """
    conn = _crawler_connect(db_path)
    try:
        return _queued_count(conn, target_key)
    except Exception:
        logger.exception("queued_urls failed for %s", target_key)
        raise
    finally:
        conn.close()



def iter_discovered_pages(seed_url, tls_verify=True, max_depth=2, max_urls=500,
                           timeout=10, resume=False,
                           max_frontier=_MAX_FRONTIER_URLS,
                           db_path=None, target_key="default",
                           links_only=False):
    """
    Input:
        seed_url   - str, starting URL and same-host filter
        tls_verify - bool, SSL verification
        max_depth  - int, link hops from the seed. 0 is the seed only.
                     Negative means no hop cap.
        max_urls   - int, pages fetched this run. 0 or less means no limit.
        timeout    - int, per-request timeout in seconds
        resume     - bool, keep existing SQLite rows and pop queued URLs.
                     False deletes this target_key and inserts the seed.
        max_frontier - int, max queued rows for this target. 0 or less means
                       no limit, so every discovered URL is kept.
        db_path    - str, SQLite file. Required.
        target_key - str, partition key (usually CrawlerTarget id)
        links_only - bool. Store the title and follow links, but never store
                     the body or queue images. The row enters state "titled"
                     and the index gets title-only text.
    Output:
        Generator yielding (url, title, text, images) per fetched page.
        Return value is leftover queued (url, depth) pairs, at most
        max_frontier rows. Resume uses the SQLite file, not this list.
    """
    if not db_path:
        raise ValueError("iter_discovered_pages requires db_path")
    parsed_seed = urllib.parse.urlparse(_normalize_url(seed_url))
    base_host = parsed_seed.netloc
    seed_norm = _normalize_url(seed_url)

    sitemap_cap = max_frontier if max_frontier > 0 else 1_000_000
    conn = _crawler_connect(db_path)
    try:
        rules, sitemap_seeds = _site_meta(
            seed_url, tls_verify, timeout, base_host, sitemap_cap
        )
        if not resume:
            # Full pass: re-verify every indexed URL. Rows still waiting to be
            # indexed stay "fetched" so an offline search backend cannot lose
            # their content; the index stage picks them up unchanged.
            conn.execute(
                "UPDATE pages SET state='queued', attempts=0"
                " WHERE target_key=? AND state='indexed'",
                (target_key,),
            )
            conn.execute(
                "UPDATE pages SET state='queued', attempts=0"
                " WHERE target_key=? AND state IN ('failed','gone','skipped')",
                (target_key,),
            )
            conn.execute(
                "INSERT OR IGNORE INTO pages (target_key, url, depth, state)"
                " VALUES (?,?,?,?)",
                (target_key, seed_norm, 0, "queued"),
            )
            conn.commit()
            if max_depth == 0:
                sitemap_seeds = []
            for url in sitemap_seeds:
                if _allowed(rules, url):
                    conn.execute(
                        "INSERT OR IGNORE INTO pages"
                        " (target_key, url, depth, state) VALUES (?,?,?,?)",
                        (target_key, url, 0, "queued"),
                    )
            conn.commit()
        elif conn.execute(
            "SELECT 1 FROM pages WHERE target_key=? LIMIT 1", (target_key,)
        ).fetchone() is None:
            conn.execute(
                "INSERT INTO pages (target_key, url, depth, state) VALUES (?,?,?,?)",
                (target_key, seed_norm, 0, "queued"),
            )
            conn.commit()
        else:
            # A killed worker leaves rows in_flight. Requeue them so resume
            # does not strand URLs that were never fetched.
            conn.execute(
                "UPDATE pages SET state='queued'"
                " WHERE target_key=? AND state='in_flight'",
                (target_key,),
            )
            conn.commit()

        fetched = 0
        queued_n = _queued_count(conn, target_key)
        while max_urls <= 0 or fetched < max_urls:
            limit = _POP_BATCH if max_urls <= 0 else min(_POP_BATCH, max_urls - fetched)
            rows = conn.execute(
                "SELECT url, depth FROM pages"
                " WHERE target_key=? AND state='queued'"
                " ORDER BY depth ASC, url ASC LIMIT ?",
                (target_key, limit),
            ).fetchall()
            if not rows:
                break
            conn.executemany(
                "UPDATE pages SET state='in_flight' WHERE target_key=? AND url=?",
                [(target_key, url) for url, _ in rows],
            )
            conn.commit()
            queued_n -= len(rows)

            for url, depth in rows:
                if not _allowed(rules, url):
                    logger.info("crawler: robots.txt disallows %s", url)
                    conn.execute(
                        "UPDATE pages SET state='skipped' WHERE target_key=? AND url=?",
                        (target_key, url),
                    )
                    conn.commit()
                    continue

                etag, last_modified = _load_validator(conn, target_key, url)
                headers = {}
                # A full pass must read the body: its links feed discovery, and a
                # 304 would return no links to follow. Validators are used only
                # when resuming a frontier that already holds the link graph.
                if resume:
                    if etag:
                        headers["If-None-Match"] = etag
                    if last_modified:
                        headers["If-Modified-Since"] = last_modified

                try:
                    resp = _fetch(url, headers, tls_verify, timeout)
                    if resp is None:
                        raise RuntimeError("no response")
                    if resp.status_code == 304:
                        conn.execute(
                            "UPDATE pages SET state='indexed'"
                            " WHERE target_key=? AND url=?",
                            (target_key, url),
                        )
                        conn.commit()
                        continue
                    if resp.status_code in (404, 410):
                        conn.execute(
                            "UPDATE pages SET state='gone'"
                            " WHERE target_key=? AND url=?",
                            (target_key, url),
                        )
                        # The indexer writes each image as its own document
                        # and never re-fetches it, so it leaves with its page.
                        conn.execute(
                            "UPDATE pages SET state='gone'"
                            " WHERE target_key=? AND page_url=?",
                            (target_key, url),
                        )
                        conn.commit()
                        continue
                    resp.raise_for_status()
                except Exception:
                    logger.warning("iter_discovered_pages: retry/fail %s", url, exc_info=True)
                    _record_failure(conn, target_key, url)
                    conn.commit()
                    continue

                final_url = _normalize_url(resp.url)
                if urllib.parse.urlparse(final_url).netloc != base_host:
                    _record_failure(conn, target_key, url)
                    conn.commit()
                    continue

                content_type = resp.headers.get("Content-Type", "")
                if "html" in content_type or "xml" in content_type:
                    extractor = _TextTitleExtractor()
                    extractor.feed(resp.text)
                    title = extractor.get_title().strip() or final_url
                    links = extractor.get_links()
                    if links_only:
                        text = None
                        images = []
                    else:
                        text = extractor.get_text().strip() or final_url
                        images = _absolute_images(extractor.get_images(), final_url, base_host)
                else:
                    text = final_url
                    title = final_url
                    images = []
                    links = []

                _save_validator(
                    conn, target_key, url,
                    resp.headers.get("ETag"),
                    resp.headers.get("Last-Modified"),
                )

                content_hash = (
                    None if links_only
                    else hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
                )
                prior = conn.execute(
                    "SELECT content_hash FROM pages WHERE target_key=? AND url=?",
                    (target_key, url),
                ).fetchone()
                unchanged = bool(prior and prior[0] == content_hash) and not links_only
                if links_only:
                    state = "titled"
                else:
                    state = "indexed" if unchanged else "fetched"

                conn.execute(
                    "UPDATE pages SET state=?, attempts=0, title=?, text=?,"
                    " content_type=?, content_hash=?, fetched_at=?"
                    " WHERE target_key=? AND url=?",
                    (state, title, text,
                     "text/html" if "html" in content_type else content_type,
                     content_hash, datetime.utcnow().isoformat(),
                     target_key, url),
                )
                if final_url != url:
                    alias_state = "titled" if links_only else "indexed"
                    conn.execute(
                        "INSERT OR IGNORE INTO pages"
                        " (target_key, url, depth, state, title, content_type)"
                        " VALUES (?,?,?,?,?,?)",
                        (target_key, final_url, depth, alias_state, title,
                         "text/html"),
                    )

                if not unchanged:
                    # Images are indexed beside their page, never crawled.
                    for image_url, alt in images:
                        conn.execute(
                            "INSERT OR IGNORE INTO pages"
                            " (target_key, url, depth, state, title, text,"
                            " content_type, page_url, fetched_at)"
                            " VALUES (?,?,?,?,?,?,?,?,?)",
                            (target_key, image_url, depth, "fetched",
                             alt or image_url, alt or image_url, "image/*",
                             final_url, datetime.utcnow().isoformat()),
                        )

                follow = max_depth < 0 or depth < max_depth
                if follow and links:
                    if max_frontier > 0 and queued_n >= max_frontier:
                        logger.info(
                            "iter_discovered_pages: frontier hit the %d-URL cap for %s",
                            max_frontier, seed_url,
                        )
                    else:
                        for href in links:
                            if max_frontier > 0 and queued_n >= max_frontier:
                                break
                            abs_url = _normalize_url(
                                urllib.parse.urljoin(final_url, href)
                            )
                            parsed = urllib.parse.urlparse(abs_url)
                            if (
                                parsed.netloc != base_host
                                or parsed.scheme not in ("http", "https")
                            ):
                                continue
                            cur = conn.execute(
                                "INSERT OR IGNORE INTO pages"
                                " (target_key, url, depth, state) VALUES (?,?,?,?)",
                                (target_key, abs_url, depth + 1, "queued"),
                            )
                            if cur.rowcount:
                                queued_n += 1

                conn.commit()
                fetched += 1
                yield final_url, title, text, images

        leftover = conn.execute(
            "SELECT url, depth FROM pages WHERE target_key=? AND state='queued'"
            " ORDER BY depth ASC, url ASC LIMIT ?",
            (target_key, max_frontier),
        ).fetchall()
        return leftover
    except Exception:
        logger.exception("iter_discovered_pages failed for %s", seed_url)
        raise
    finally:
        conn.close()


def main():
    """
    Input: None
    Output: None
    Details:
        Placeholder entry point.
    """
    pass


if __name__ == "__main__":
    main()
