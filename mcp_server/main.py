"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    SHSE MCP Server. Exposes the homelab search index as a Model Context
    Protocol (MCP) tool server using FastMCP over streamable HTTP.

    Tool: search_lab(query: str) -> list[str]
        Runs a BM25 query against the OpenSearch index and returns the top-k
        text chunks as plain strings for LLM context.

    Transport: streamable HTTP at /mcp (MCP 1.x).
    Start with: uvicorn mcp_server.main:app --host 0.0.0.0 --port 8765

    Environment variables read at call time (not import time):
        OPENSEARCH_HOST, OPENSEARCH_PORT, OPENSEARCH_USER,
        OPENSEARCH_INITIAL_ADMIN_PASSWORD
        MCP_RESULT_K  number of chunks to return (default 10)
"""
# Imports
import asyncio
import logging
import os

from mcp.server.fastmcp import FastMCP

# Globals
logger = logging.getLogger(__name__)

# ── FastAPI wrapper so we can add a /health route alongside the MCP app ──
from fastapi import FastAPI as _FastAPI
from starlette.routing import Mount as _Mount

_web = _FastAPI(title="SHSE MCP Server")

_mcp = FastMCP(
    "shse",
    instructions=(
        "Search the SHSE homelab index. Call search_lab with a plain-text "
        "query; it returns the most relevant text chunks from the index."
    ),
    # FastMCP auto-enables DNS-rebinding Host allowlist only when it thinks
    # it is bound to loopback (127.0.0.1, localhost, or ::1). Otherwise it
    # leaves Host validation off. Pass the real bind host here (MCP_HOST=0.0.0.0
    # in docker-compose). Without this, default host="127.0.0.1" would enable
    # a localhost-only allowlist that rejects real requests on 0.0.0.0.
    host=os.environ.get("MCP_HOST", "127.0.0.1"),
)

_DEFAULT_K = 10


# Functions
def _run_bm25(query: str, k: int, client=None) -> list[str]:
    """
    Input: query - search string; k - result count; client - optional OS client
    Output: list of text chunk strings (may be empty if OpenSearch unreachable)
    Details:
        Imports the search backend at call time so the module can be
        imported without a live index connection.
    """
    try:
        from flask_app.services.index_backend import get_backend
        hits = get_backend().bm25_search(query, k=k, client=client)
        chunks = []
        for hit in hits:
            src = hit.get("_source", {})
            title = src.get("title", "")
            text = src.get("text", "")
            url = src.get("url", "")
            chunk = f"{title}\n{url}\n{text}".strip()
            if chunk:
                chunks.append(chunk)
        return chunks
    except Exception:
        logger.warning("search_lab: OpenSearch query failed", exc_info=True)
        return []


@_mcp.tool()
async def search_lab(query: str) -> list[str]:
    """
    Input: query - plain-text search query
    Output: list of text chunks from the SHSE homelab index
    Details:
        Runs a BM25 multi-field search (title + text) across the index.
        Returns up to MCP_RESULT_K chunks formatted as title, url, and text.
        Returns an empty list when OpenSearch is unreachable.
        _run_bm25 makes a blocking OpenSearch call. Offload it to a thread
        so it does not stall the ASGI event loop.
    """
    k = int(os.environ.get("MCP_RESULT_K", _DEFAULT_K))
    return await asyncio.to_thread(_run_bm25, query, k)


@_web.get("/health")
async def health():
    """
    Input: none
    Output: {"status": "ok"} (200) if the MCP transport completes a handshake.
            {"status": "error"} (503) otherwise.
    Details:
        Does not call search_lab or OpenSearch. search_lab returns [] when
        OpenSearch is down, so a tool call cannot tell down from no results.
        Completes an in-process MCP session handshake via ASGITransport.
        That catches a mounted /mcp lifespan or session-manager failure.
        A process-up check cannot see that class of failure.
    """
    import asyncio

    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    port = os.environ.get("MCP_PORT", "8765")
    try:
        async def _round_trip():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=_web),
                base_url=f"http://localhost:{port}",
                follow_redirects=True,
            ) as http_client:
                async with streamable_http_client(
                    f"http://localhost:{port}/mcp", http_client=http_client,
                ) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        await session.initialize()

        await asyncio.wait_for(_round_trip(), timeout=4)
    except Exception:
        logger.warning("health: MCP round trip failed", exc_info=True)
        from fastapi.responses import JSONResponse
        return JSONResponse({"status": "error"}, status_code=503)

    return {"status": "ok"}


# Mount the MCP streamable-HTTP handler under /mcp. Expose the FastAPI app
# so /health and /mcp both work under one uvicorn process.
# FastMCP streamable_http_app() already serves at streamable_http_path
# (default "/mcp"). Mounting that sub-app under "/mcp" would yield "/mcp/mcp".
# Point it at "/" so the outer mount is the only "/mcp" segment.
# FastAPI does not run a mounted sub-app lifespan automatically. The
# streamable-HTTP session manager starts only inside _mcp_starlette lifespan.
# Wire that lifespan into the parent app. Otherwise every tool call fails
# with "Task group is not initialized."
_mcp.settings.streamable_http_path = "/"
_mcp_starlette = _mcp.streamable_http_app()
_web.mount("/mcp", _mcp_starlette)

_web.router.lifespan_context = _mcp_starlette.router.lifespan_context

app = _web


if __name__ == "__main__":
    import uvicorn
    host = os.environ.get("MCP_HOST", "127.0.0.1")
    port = int(os.environ.get("MCP_PORT", 8765))
    uvicorn.run("mcp_server.main:app", host=host, port=port, reload=False)
