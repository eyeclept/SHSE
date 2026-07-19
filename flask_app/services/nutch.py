"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Web crawler utilities used by Celery workers. Provides BFS URL discovery
    and plain-text extraction from HTML pages.
"""
# Imports
import logging
import urllib.parse
from collections import deque
from html.parser import HTMLParser

import requests

# Module logger — defined before Globals so it is available everywhere below
logger = logging.getLogger(__name__)

# Globals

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


class _LinkExtractor(HTMLParser):
    """HTMLParser that collects href values from anchor tags."""
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            for name, value in attrs:
                if name == "href" and value and not value.startswith(
                    ("#", "javascript:", "mailto:", "data:")
                ):
                    self.links.append(value)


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
    Combines _TextExtractor and _TitleExtractor's logic in one HTMLParser pass,
    so a page body is parsed once instead of twice when a caller needs both
    the visible text and the <title> tag.
    """
    def __init__(self):
        super().__init__()
        self._skip = False
        self._skip_tags = {"script", "style", "nav", "header", "footer", "noscript"}
        self._text_parts = []
        self._in_title = False
        self._title_parts = []

    def handle_starttag(self, tag, attrs):
        if tag in self._skip_tags:
            self._skip = True
        if tag == "title":
            self._in_title = True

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

# Functions
def _extract_text(resp, fallback_url):
    """
    Input:
        resp         - requests.Response, already fetched with status checked
        fallback_url - str returned when the body has no extractable text
    Output:
        str — visible plain text, or fallback_url for non-markup/empty bodies
    Details:
        Tag-stripping extraction shared by _fetch_page_text and _discover_urls so
        a page fetched once during discovery does not need a second fetch just to
        extract its text. Only HTML/XML bodies are parsed; anything else returns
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
        str — the page's <title> tag content (whitespace-collapsed), or
        fallback_url when the body has no title or isn't markup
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
        str — visible plain text extracted from the HTML response body,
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


def _discover_urls(seed_url, tls_verify=True, max_depth=2, max_urls=500, timeout=10,
                    with_text=False, resume_queue=None):
    """
    Input:
        seed_url     - str, starting URL (still used for base-host validation
                       and as the fallback queue when resume_queue is None)
        tls_verify   - bool, SSL verification
        max_depth    - int, how many link-hops to follow (0 = seed page only)
        max_urls     - int, cap on total URLs returned
        timeout      - int, per-request timeout in seconds
        with_text    - bool, when True return (url, title, text) tuples
                       carrying the title and text extracted from the page
                       already fetched during discovery, so callers need not
                       fetch each page a second time
        resume_queue - optional list[(url, depth)] to seed the BFS queue with
                       instead of starting fresh at [(seed_url, 0)] — lets an
                       incremental crawl continue from a previous run's
                       leftover frontier. An explicit [] means "nothing left
                       to discover" and the call returns immediately.
    Output:
        with_text=False: list[str] (URLs in BFS order)
        with_text=True: (pages, leftover_queue) where pages is
            list[(str, str, str)] of (url, title, extracted_text) — title
            falls back to url when the page has no <title> tag — and
            leftover_queue is list[(str, int)] of (url, depth) pairs still
            unvisited when max_urls was hit (empty once BFS is exhausted).
            Pass leftover_queue back in as resume_queue on the next call to
            continue discovery without re-fetching already-processed pages.
    Details:
        BFS staying on the same host as seed_url. Follows redirects
        transparently (the final URL after redirect is recorded). Links are
        only extracted from HTML responses; CSS/JS/images are recorded but
        not followed. Fragment identifiers and off-host hrefs are ignored.
        Falls back to [seed_url] on any network error fetching the seed.
        `visited` is scoped to a single call, not persisted — an occasional
        re-fetch of a URL from an older run is harmless since index_document
        is an idempotent upsert, and not persisting it keeps frontier_state
        from growing unboundedly across runs.
    """
    parsed_seed = urllib.parse.urlparse(seed_url)
    base_host = parsed_seed.netloc

    visited = set()
    queue = deque(resume_queue) if resume_queue is not None else deque([(seed_url, 0)])
    result = []

    while queue and len(result) < max_urls:
        url, depth = queue.popleft()
        norm = url.split("#")[0]
        if norm in visited:
            continue
        visited.add(norm)

        try:
            resp = requests.get(norm, timeout=timeout, verify=tls_verify, allow_redirects=True)
            resp.raise_for_status()
        except Exception:
            logger.warning("_discover_urls: skipping %s", norm, exc_info=True)
            continue

        final_url = resp.url.split("#")[0]
        if urllib.parse.urlparse(final_url).netloc != base_host:
            continue
        if final_url not in visited:
            visited.add(final_url)

        content_type = resp.headers.get("Content-Type", "")
        if with_text:
            # Reuse the response we just fetched — no second GET for title or text —
            # and parse the body once via _TextTitleExtractor instead of running
            # _extract_text and _extract_title as two separate parser passes.
            if "html" in content_type or "xml" in content_type:
                extractor = _TextTitleExtractor()
                extractor.feed(resp.text)
                text = extractor.get_text().strip() or final_url
                title = extractor.get_title().strip() or final_url
            else:
                text = final_url
                title = final_url
            result.append((final_url, title, text))
        else:
            result.append(final_url)

        if depth < max_depth and "html" in content_type:
            extractor = _LinkExtractor()
            extractor.feed(resp.text)
            for href in extractor.links:
                abs_url = urllib.parse.urljoin(final_url, href).split("#")[0]
                parsed = urllib.parse.urlparse(abs_url)
                if (
                    parsed.netloc == base_host
                    and parsed.scheme in ("http", "https")
                    and abs_url not in visited
                ):
                    queue.append((abs_url, depth + 1))

    if with_text:
        return result, list(queue)
    return result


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
