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

# Module logger. Defined before Globals so it is available everywhere below
logger = logging.getLogger(__name__)

# Globals

# Hard cap on the BFS frontier (URLs discovered but not yet fetched) held in
# memory and persisted to CrawlerTarget.frontier_state. A densely cross-linked
# corpus enqueues links far faster than max_urls retires them: a 4,000-page
# crawl of the Kiwix Wikipedia mirror at depth 16 left ~1.6M queued URLs, which
# serialized to a 148MB JSON frontier and was rejected by MariaDB. The frontier
# is only a resume hint - `visited` is deliberately not persisted, so anything
# dropped here is simply rediscovered on a later run.
_MAX_FRONTIER_URLS = 20000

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


def iter_discovered_pages(seed_url, tls_verify=True, max_depth=2, max_urls=500,
                           timeout=10, resume_queue=None,
                           max_frontier=_MAX_FRONTIER_URLS):
    """
    Input:
        seed_url     - str, starting URL (also used for base-host validation
                       and as the fallback queue when resume_queue is None)
        tls_verify   - bool, SSL verification
        max_depth    - int, how many link-hops to follow (0 = seed page only)
        max_urls     - int, cap on total pages fetched/yielded this run
        timeout      - int, per-request timeout in seconds
        resume_queue - optional list[(url, depth)] to seed the BFS queue with
                       instead of starting fresh at [(seed_url, 0)] - lets an
                       incremental crawl continue from a previous run's
                       leftover frontier. An explicit [] means "nothing left
                       to discover" and the generator ends immediately.
        max_frontier - int, hard cap on the queue of discovered-but-unfetched
                       URLs. Once reached, already-queued URLs are still
                       fetched but no new links are enqueued.
    Output:
        Generator yielding (url, title, text) per fetched page - title and
        text come from the same single fetch, so no page is fetched twice.
        The generator's RETURN value (available as StopIteration.value, or
        via `yield from` in a wrapper) is the leftover frontier:
        list[(url, depth)] of URLs discovered but not fetched this run.
        Pass it back in as resume_queue to continue where this run stopped.
    Details:
        BFS staying on the same host as seed_url. Follows redirects
        transparently (the final URL after redirect is recorded). Links are
        only extracted from HTML responses. CSS/JS/images are recorded but
        not followed. Fragment identifiers and off-host hrefs are ignored.
        A failed fetch of any URL (including the seed) is skipped and logged.
        `visited` is scoped to a single call, not persisted. An occasional
        re-fetch of a URL from an older run is harmless since index_document
        is an idempotent upsert. Not persisting visited keeps frontier_state
        from growing unboundedly across runs.

        Streams rather than accumulating: pages are yielded one at a time so
        the caller can index and discard each one. Holding every page's full
        text in a list is what OOM-killed a 20,000-URL Wikipedia crawl on a
        3.6GiB host (measured 3.27GB RSS before the kernel killed it).
        max_frontier bounds the other half of that growth - on a densely
        cross-linked corpus the discovered-but-unfetched queue outruns
        max_urls by orders of magnitude (a 4,000-page crawl at depth 16 left
        ~1.6M queued URLs, which serialized to a 148MB frontier_state).
    """
    parsed_seed = urllib.parse.urlparse(seed_url)
    base_host = parsed_seed.netloc

    visited = set()
    queue = deque(resume_queue) if resume_queue is not None else deque([(seed_url, 0)])
    fetched = 0
    frontier_capped = False

    while queue and fetched < max_urls:
        url, depth = queue.popleft()
        norm = url.split("#")[0]
        if norm in visited:
            continue
        visited.add(norm)

        try:
            resp = requests.get(norm, timeout=timeout, verify=tls_verify, allow_redirects=True)
            resp.raise_for_status()
        except Exception:
            logger.warning("iter_discovered_pages: skipping %s", norm, exc_info=True)
            continue

        final_url = resp.url.split("#")[0]
        if urllib.parse.urlparse(final_url).netloc != base_host:
            continue
        if final_url not in visited:
            visited.add(final_url)

        content_type = resp.headers.get("Content-Type", "")
        # Reuse the response we just fetched. No second GET for title or text.
        # Parse the body once via _TextTitleExtractor instead of running
        # _extract_text and _extract_title as two separate parser passes.
        if "html" in content_type or "xml" in content_type:
            extractor = _TextTitleExtractor()
            extractor.feed(resp.text)
            text = extractor.get_text().strip() or final_url
            title = extractor.get_title().strip() or final_url
        else:
            text = final_url
            title = final_url

        fetched += 1
        yield final_url, title, text

        if depth < max_depth and "html" in content_type:
            if len(queue) >= max_frontier:
                if not frontier_capped:
                    logger.info(
                        "iter_discovered_pages: frontier hit the %d-URL cap for %s — "
                        "still fetching queued URLs, but no longer enqueuing new links "
                        "this run; the next incremental run resumes from the saved frontier",
                        max_frontier, seed_url,
                    )
                    frontier_capped = True
            else:
                link_extractor = _LinkExtractor()
                link_extractor.feed(resp.text)
                for href in link_extractor.links:
                    abs_url = urllib.parse.urljoin(final_url, href).split("#")[0]
                    parsed = urllib.parse.urlparse(abs_url)
                    if (
                        parsed.netloc == base_host
                        and parsed.scheme in ("http", "https")
                        and abs_url not in visited
                    ):
                        queue.append((abs_url, depth + 1))
                        if len(queue) >= max_frontier:
                            break

    return list(queue)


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
