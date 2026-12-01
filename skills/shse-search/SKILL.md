---
name: shse-search
description: "Use when a task needs to query the SHSE homelab search index. Call the HTTP JSON API. Do not start or use the MCP server on port 8765."
---

# SHSE search API

Optional omp skill. Copy this directory into an agent skills folder if you want it loaded automatically. This repo does not install it into omp.

SHSE indexes private-network pages. It does not search the public web.

Base URL on the App VM (nginx): `https://<shse-host>` (or the host the user named). Local flask: `http://127.0.0.1:5000`.

Do not call `http://HOST:8765/mcp`. That MCP process is retired.

## Public search (no token)

`GET /api/v1/search?q=<query>&page=1&limit=10`

`limit` max is 50. Empty `q` returns `{ok:true, hits:[], total:0}`.

200 body:

```json
{"ok": true, "hits": [{"id": "", "score": 0.0, "url": "", "title": "", "service": "", "snippet": ""}], "total": 0, "took_ms": 0}
```

503 means the index backend is down. 200 with empty hits can mean no match or a missing index.

Dorks that the UI accepts also work on the web search page: `site:`, `inurl:`, `intitle:`, `filetype:`, `"phrase"`, `-term`.

Image search is HTML-only for now: `GET /search?q=...&tab=images` or `GET /search?image_url=https://...`.

## Browser JSON (session cookie)

`GET /api/search?q=&page=1&tab=all` returns BM25 rows plus vector hits. Use this only when you already have a logged-in session. Agents should prefer `/api/v1/search`.

## Stats

`GET /api/stats` and `GET /api/v1/search` are public. Stats: document count, service names, last crawl.

## Admin API (Bearer token)

Create a token in Admin or:

```bash
python cli.py
```

Header: `Authorization: Bearer <token>`

| Method | Path | Use |
|---|---|---|
| GET | `/api/v1/me` | Who the token is |
| GET | `/api/v1/targets` | Crawl targets |
| POST | `/api/v1/targets` | Add a target (admin) |
| DELETE | `/api/v1/targets/<id>` | Remove target (admin) |
| POST | `/api/v1/targets/<id>/crawl` | Start crawl (admin) |
| GET | `/api/v1/jobs` | Crawl jobs |
| GET | `/api/v1/jobs/<id>` | One job |

Example:

```bash
curl -fsS -H "Authorization: Bearer $SHSE_TOKEN" \
  "https://<shse-host>/api/v1/search?q=nginx&limit=5"
```

## Index backend

`[search] backend` is `opensearch` or `meilisearch`. The JSON shape of `/api/v1/search` does not change.

## When this skill does not apply

Crawlers, YAML upload, and wipe-index stay on `python cli.py` on a host that has `config.ini` and `.env`. Do not invent MCP tools for those.
