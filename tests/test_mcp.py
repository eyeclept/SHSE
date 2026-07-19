"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Tests for Epic 15 (MCP Server): search_lab tool, server startup,
    docker-compose optional service syntax. No live stack required —
    all OpenSearch calls are mocked.
"""
# Imports
import asyncio
import os
import subprocess
import time
from unittest.mock import MagicMock, patch

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

# Globals
# Resolve the repo root from this file's location so the compose tests work from
# any checkout (local dev, the app VM's ~/shse, CI) — not just one developer's path.
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# Functions
def _make_hit(title="Test Title", url="http://example.com", text="Some content here."):
    return {"_source": {"title": title, "url": url, "text": text}, "_score": 1.0}


# ── search_lab tool ───────────────────────────────────────────────────────

def test_search_lab_returns_list_of_strings():
    """
    Input: search_lab called with a query; bm25_search mocked to return two hits
    Output: list of non-empty strings, one per hit
    """
    from mcp_server.main import _mcp

    mock_hits = [
        _make_hit("Alpha", "http://a.test", "Alpha body text."),
        _make_hit("Beta", "http://b.test", "Beta body text."),
    ]
    with patch("mcp_server.main._run_bm25", return_value=["Alpha\nhttp://a.test\nAlpha body text.",
                                                           "Beta\nhttp://b.test\nBeta body text."]):
        result, _meta = asyncio.run(
            _mcp.call_tool("search_lab", {"query": "test query"})
        )

    texts = [item.text for item in result]
    assert isinstance(texts, list)
    assert len(texts) == 2
    assert any("Alpha" in t for t in texts)
    assert any("Beta" in t for t in texts)


def test_search_lab_empty_when_opensearch_down():
    """
    Input: bm25_search raises an exception (OpenSearch unreachable)
    Output: empty list returned; no exception propagates
    """
    from mcp_server.main import _run_bm25

    with patch("flask_app.services.opensearch.bm25_search", side_effect=ConnectionError("down")):
        result = _run_bm25("test", k=5)

    assert result == []


def test_run_bm25_formats_chunks_correctly():
    """
    Input: bm25_search returns two raw hits
    Output: each chunk contains title, url, and text separated by newlines
    """
    from mcp_server.main import _run_bm25

    mock_hits = [
        _make_hit("Doc Title", "http://host/page", "Main paragraph text."),
    ]
    with patch("flask_app.services.opensearch.bm25_search", return_value=mock_hits):
        chunks = _run_bm25("query", k=10)

    assert len(chunks) == 1
    assert "Doc Title" in chunks[0]
    assert "http://host/page" in chunks[0]
    assert "Main paragraph text." in chunks[0]


def test_search_lab_does_not_block_event_loop():
    """
    Input: _run_bm25 patched to block synchronously for 0.3s (time.sleep);
           run search_lab concurrently with a coroutine that ticks every
           20ms for 0.3s
    Output: total wall time is close to max(0.3, 0.3) ~= 0.3s, not their sum
            ~= 0.6s — proving the blocking OpenSearch call runs off the
            event loop thread (via asyncio.to_thread) instead of blocking it
    """
    from mcp_server.main import _mcp

    def _slow_bm25(query, k):
        time.sleep(0.3)
        return ["result"]

    async def _tick():
        for _ in range(15):
            await asyncio.sleep(0.02)

    async def _run():
        with patch("mcp_server.main._run_bm25", side_effect=_slow_bm25):
            start = time.monotonic()
            await asyncio.gather(
                _mcp.call_tool("search_lab", {"query": "test"}),
                _tick(),
            )
            return time.monotonic() - start

    elapsed = asyncio.run(_run())
    assert elapsed < 0.5


# ── Server starts and responds ────────────────────────────────────────────

def test_mcp_app_is_asgi_callable():
    """
    Input: import mcp_server.main
    Output: app attribute exists and is an ASGI callable (Starlette/FastAPI)
    """
    from mcp_server.main import app
    assert callable(app)
    assert hasattr(app, "routes") or hasattr(app, "__call__")


def test_mcp_server_lists_search_lab_tool():
    """
    Input: list_tools called on the FastMCP instance
    Output: 'search_lab' appears in the tool list
    """
    from mcp_server.main import _mcp

    tools = asyncio.run(_mcp.list_tools())
    names = [t.name for t in tools]
    assert "search_lab" in names


# ── Real HTTP/ASGI transport ──────────────────────────────────────────────
#
# The tests above call _mcp.call_tool()/_run_bm25() directly, in-process —
# they never route a request through the mounted ASGI app the way a real MCP
# client does, so they cannot catch bugs in how the app is wired together
# (e.g. a sub-app lifespan never starting its session manager, or the mount
# path not matching what's documented). This test drives the actual `app`
# object through httpx's ASGITransport, exercising the full streamable-HTTP
# protocol stack: lifespan startup, session negotiation, and the documented
# endpoint path.

def test_search_lab_via_real_asgi_transport():
    """
    Input: search_lab called through the real mounted ASGI app (mcp_server.main.app)
           via the actual streamable-HTTP client/session protocol, at the
           documented endpoint path (http://<host>/mcp); /health also checked
           in the same lifespan scope (see note below)
    Output: search_lab returns the mocked chunk; no transport-level error;
            /health reports 200 {"status": "ok"}
    Details:
        Regression test for the lifespan-wiring and mount-path bugs the
        in-process tests above cannot see. Manually drives the app's lifespan
        (ASGITransport does not start lifespan on its own) the same way a
        real ASGI server does at boot.

        The /health assertion lives in this test, not a standalone one,
        because FastMCP's StreamableHTTPSessionManager.run() may only be
        entered once per process ("can only be called once per instance") —
        a second independent `async with mcp_app.router.lifespan_context(...)`
        elsewhere in this module would collide with this one. The negative
        case (test_health_reports_error_when_mcp_lifespan_not_wired below)
        doesn't hit this, since it monkeypatches the lifespan to a no-op
        instead of using the real singleton.
    """
    from mcp_server.main import app as mcp_app

    mock_hits = [_make_hit("Alpha", "http://a.test", "Alpha body text.")]

    async def _run():
        with patch("flask_app.services.opensearch.bm25_search", return_value=mock_hits):
            async with mcp_app.router.lifespan_context(mcp_app):
                http_client = httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=mcp_app),
                    # A non-default port is required: the MCP server's
                    # DNS-rebinding protection only allows Host headers
                    # matching "localhost:<port>", and httpx omits the port
                    # entirely for the default :80.
                    base_url="http://localhost:8123",
                    follow_redirects=True,
                )
                async with http_client, streamable_http_client(
                    "http://localhost:8123/mcp", http_client=http_client,
                ) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        result = await session.call_tool("search_lab", {"query": "test"})
                        texts = [item.text for item in result.content]

                    health_response = await http_client.get("/health")
                    return texts, health_response

    texts, health_response = asyncio.run(_run())
    assert any("Alpha" in t for t in texts)
    assert health_response.status_code == 200
    assert health_response.json()["status"] == "ok"


# ── /health as a real regression detector ─────────────────────────────────
#
# The original /health handler was `return {"status": "ok"}` unconditionally
# — it proved the process was up but nothing about the mounted MCP transport,
# which is exactly how MCP-001 (lifespan never wired, every real tool call
# 500ing) shipped without the container healthcheck ever noticing. /health
# now performs a real (lightweight — no OpenSearch/search_lab involved)
# session handshake against the mounted app. The "ok" case is asserted
# above (inside test_search_lab_via_real_asgi_transport's lifespan scope —
# see that test's docstring for why); this test proves the other side: it
# actually reports failure when the wiring is broken.

def test_health_reports_error_when_mcp_lifespan_not_wired():
    """
    Input: GET /health with the outer app's lifespan monkeypatched to a
           no-op — simulating the exact MCP-001 regression (the mounted
           sub-app's session manager never starts) without needing to edit
           source
    Output: 503 {"status": "error"}, not the old unconditional "ok"
    """
    import mcp_server.main as mcp_main
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _noop_lifespan(app):
        yield

    original = mcp_main._web.router.lifespan_context
    mcp_main._web.router.lifespan_context = _noop_lifespan
    try:
        async def _run():
            async with mcp_main.app.router.lifespan_context(mcp_main.app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=mcp_main.app),
                    base_url="http://localhost:8123",
                ) as client:
                    return await client.get("/health")

        response = asyncio.run(_run())
    finally:
        mcp_main._web.router.lifespan_context = original

    assert response.status_code == 503
    assert response.json()["status"] == "error"


# ── Optional docker-compose service ──────────────────────────────────────

def test_compose_config_valid_without_mcp_profile():
    """
    Input: docker compose config (no --profile mcp)
    Output: exits 0; mcp_server absent from default services
    """
    result = subprocess.run(
        ["docker", "compose", "-f", "docker-compose.yml", "config", "--services"],
        capture_output=True, text=True, cwd=_PROJECT_ROOT,
    )
    assert result.returncode == 0, result.stderr
    services = result.stdout.splitlines()
    assert "mcp_server" not in services


def test_compose_config_valid_with_mcp_profile():
    """
    Input: docker compose config --profile mcp
    Output: exits 0; mcp_server present in service list
    """
    result = subprocess.run(
        ["docker", "compose", "-f", "docker-compose.yml", "--profile", "mcp",
         "config", "--services"],
        capture_output=True, text=True, cwd=_PROJECT_ROOT,
    )
    assert result.returncode == 0, result.stderr
    services = result.stdout.splitlines()
    assert "mcp_server" in services


def test_app_vm_compose_config_valid_without_mcp_profile():
    """
    Input: docker compose -f docker-compose.app.yml config (no --profile mcp)
    Output: exits 0; mcp_server absent from default services
    Details:
        docker-compose.app.yml is the actual App VM deployment file (see
        Assist/vm_layout.md) — separate from the single-host docker-compose.yml
        covered above. mcp_server must stay opt-in there too.
    """
    result = subprocess.run(
        ["docker", "compose", "-f", "docker-compose.app.yml", "config", "--services"],
        capture_output=True, text=True, cwd=_PROJECT_ROOT,
    )
    assert result.returncode == 0, result.stderr
    services = result.stdout.splitlines()
    assert "mcp_server" not in services


def test_app_vm_compose_config_valid_with_mcp_profile():
    """
    Input: docker compose -f docker-compose.app.yml --profile mcp config
    Output: exits 0; mcp_server present in service list
    """
    result = subprocess.run(
        ["docker", "compose", "-f", "docker-compose.app.yml", "--profile", "mcp",
         "config", "--services"],
        capture_output=True, text=True, cwd=_PROJECT_ROOT,
    )
    assert result.returncode == 0, result.stderr
    services = result.stdout.splitlines()
    assert "mcp_server" in services
