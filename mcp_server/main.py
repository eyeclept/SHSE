"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    SHSE MCP Server. Exposes the homelab search index as a Model Context
    Protocol (MCP) tool server using FastMCP over streamable HTTP transport.

    Tool: search_lab(query: str) -> list[str]
        Runs a BM25 query against the OpenSearch index and returns the top-k
        text chunks as plain strings, suitable for use as LLM context.

    Transport: streamable HTTP at /mcp (MCP 1.x standard).
    Start with: uvicorn mcp_server.main:app --host 0.0.0.0 --port 8765

    Environment variables read at call time (not import time):
        OPENSEARCH_HOST, OPENSEARCH_PORT, OPENSEARCH_USER,
        OPENSEARCH_INITIAL_ADMIN_PASSWORD
        MCP_RESULT_K  — number of chunks to return (default 10)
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
    # FastMCP only auto-enables its DNS-rebinding-protection Host allowlist
    # when it thinks it's bound to loopback (host in 127.0.0.1/localhost/::1);
    # otherwise it leaves Host validation disabled. Passing the real bind host
    # here (MCP_HOST=0.0.0.0 in docker-compose, for LAN reachability) keeps
    # that decision correct — without this, the default host="127.0.0.1"
    # would auto-enable a localhost-only allowlist that rejects every real
    # request once the server is actually served on 0.0.0.0.
    host=os.environ.get("MCP_HOST", "127.0.0.1"),
)

_DEFAULT_K = 10


# Functions
def _run_bm25(query: str, k: int, client=None) -> list[str]:
    """
    Input: query — search string; k — result count; client — optional OS client
    Output: list of text chunk strings (may be empty if OpenSearch unreachable)
    Details:
        Imports the opensearch service at call time so the module can be
        imported without a live OpenSearch connection.
    """
    try:
        from flask_app.services.opensearch import bm25_search
        hits = bm25_search(query, k=k, client=client)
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
    Input: query — plain-text search query
    Output: list of text chunks from the SHSE homelab index
    Details:
        Runs a BM25 multi-field search (title + text) across the index.
        Returns up to MCP_RESULT_K chunks formatted as 'title\\nurl\\ntext'.
        Returns an empty list when OpenSearch is unreachable (silent fallback).
        _run_bm25 makes a blocking (requests-based) OpenSearch call; offload
        it to a thread so it doesn't stall the ASGI server's single event
        loop — otherwise every concurrent search_lab call and /health poll
        queues behind whichever OpenSearch query is currently in flight.
    """
    k = int(os.environ.get("MCP_RESULT_K", _DEFAULT_K))
    return await asyncio.to_thread(_run_bm25, query, k)


@_web.get("/health")
async def health():
    """
    Input: none
    Output: {"status": "ok"} (200) if the mounted MCP transport actually
            answers a real protocol handshake; {"status": "error"} (503)
            otherwise
    Details:
        Deliberately does NOT call search_lab or touch OpenSearch: search_lab
        is designed to return [] (not raise) when OpenSearch is down, so a
        tool call here couldn't distinguish "down" from "no results" anyway.
        What this DOES catch is MCP-001-class regressions — the mounted
        /mcp sub-app's lifespan/session-manager task group failing to start
        — by actually completing a session handshake against the live,
        already-running app (no extra network hop; ASGITransport dispatches
        directly in-process, reusing the app's already-started lifespan
        state). A plain "is the process up" check like the old
        `return {"status": "ok"}` can't see that class of failure at all —
        it's exactly how MCP-001 shipped without the healthcheck noticing.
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


# Mount the MCP streamable-HTTP handler under /mcp; expose the FastAPI app
# so /health and /mcp both work under one uvicorn process.
# FastMCP's own streamable_http_app() already serves its route at
# streamable_http_path (default "/mcp"), so mounting that whole sub-app under
# "/mcp" too would resolve to "/mcp/mcp". Point it at "/" so the outer mount
# is the only "/mcp" segment, matching the documented endpoint (docs/mcp.md).
_mcp.settings.streamable_http_path = "/"
_mcp_starlette = _mcp.streamable_http_app()
_web.mount("/mcp", _mcp_starlette)

# FastAPI does not run a mounted sub-app's lifespan automatically. The
# streamable-HTTP session manager's task group is only started inside
# _mcp_starlette's own lifespan, so it must be wired into the parent app —
# otherwise every tool call fails with "Task group is not initialized."
_web.router.lifespan_context = _mcp_starlette.router.lifespan_context

app = _web


if __name__ == "__main__":
    import uvicorn
    host = os.environ.get("MCP_HOST", "127.0.0.1")
    port = int(os.environ.get("MCP_PORT", 8765))
    uvicorn.run("mcp_server.main:app", host=host, port=port, reload=False)
