# State of the program

SHSE is a working homelab search engine. Feature tracking in `feature_list.json` has 377 of 378 items passing. The one fail is systemd not installed on this host.

Latest commit on `main` is `908eeca` (2026-08, point service hosts at the Services VM). The working tree also has an in-progress STE comment pass on source files. That pass is not a product change.

Dev stage: complete-dev-with-todo. The next numbered epic in `Assist/TODO.md` is 39. Epics 1 through 36 and the shipped parts of 38 are in the tree.

This working copy has no `git remote`. The public GitHub clone is a separate tree. Sync is `Assist/sync_to_public.sh`. Only the user pushes that clone.

## What works

Core loop:

- Flask search UI and JSON API
- Huey consumer (one process, `-w 1`), Redis broker, periodic-task schedules
- MariaDB users, history, targets, jobs, settings, API tokens
- OpenSearch index `shse_pages` with BM25, chunk upsert, deferred vectors
- Same-host BFS crawl, OAI-PMH, feeds, api-push adapters
- Incremental crawl from a saved frontier
- Hybrid BM25 + vector search with RRF
- Query preprocessor and optional LLM rewriter
- Dork operators and service filters
- Six regex answer cards
- AI summaries with admin global toggle and per-user toggle
- First-run `/setup` (no seeded admin)
- TOTP and WebAuthn
- Optional OIDC SSO
- Email password reset
- Nginx TLS plus `/admin` `auth_request`
- CSRF, login rate limit, 24-hour sessions, `HttpOnly` / `SameSite=Lax` / `Secure`
- Boot guards for weak `SECRET_KEY` and passwordless non-loopback Redis
- Host admin CLI (`cli.py`) and remote API CLI (`shse_cli`)
- Optional MCP `search_lab` on compose profile `mcp`
- Card-ranking judge client and `[llm] judge_*` config. The judge is `d1-mini` on the LiteLLM gateway (`POST /v1/systemone`)
- Two-VM compose files and systemd unit files
- Large pytest suite under `tests/`

A 2026-05-16 security review listed 20 open findings. Epic 20b implemented the high items that review named. Those items were rate limit, CSRF, cookie flags, TLS protocols, localhost binds on the all-in-one compose file, login logging, and the listed dependency floors.

`requirements.txt` now has Flask 3.1.3+, authlib 1.6.11+, PyMySQL 1.1.1+, Werkzeug 3.1.6+, requests 2.33.0+.

Answer cards use deterministic extractors (`card_extractors.py`). The judge model orders cards when two extractors match. The Needle client, its config, and its container are gone. On a query set written without access to the extractor code, the first extractor draft routed 141/157 queries correctly with 0 false positives on 67 negatives. After phrasing fixes it routes 154/157. The old regex detectors scored 92/157 with 13 false positives.

Efficiency work in epics 36.4 through 36.11 landed. That includes MCP off-loop OpenSearch, calculator dispatch, a shared Flask singleton, crawl_jobs indexes, batched embeddings, and concurrent BM25 plus semantic search.

## What is left

Open items in `Assist/TODO.md` and `Assist/TODO_Sec38.md`. None of these is complete.

### Search quality

- **QUAL-001.** Crawl misses a lot of a real site. Default depth is 2. Default URL cap is 500. Same-host only. No `robots.txt`. No sitemap. No retry on 429/503. 10 s timeout. No JS render. Only HTML/XML text is extracted.
- **QUAL-002.** Chunks store `vectorized` but not `embedding_model`. A model swap leaves old vectors in place. `get_unvectorized()` will not re-embed them.
- **QUAL-003.** Snippets come from raw extracted `text`. The HTML parser only skips script, style, nav, header, footer, noscript. Boilerplate and encoding junk show up in results.

### Ranking and index shape

- **SEARCH-002.** `INDEX_BODY` maps `embedding` as `knn_vector` with no `method` / `space_type`. Comments say cosine. The live mapping does not set it. A mapping fix needs a delete and recrawl.
- **PERF-002.** Each chunk copies page metadata. Parent-child or nested is undecided.
- **PERF-001.** Search queries are not cached. Redis cache exists for admin stats only.
- **PERF-003.** Harvest loops call `index_document()` per page. Batching vs crash window is undecided.

### Ops

- **OP-003.** Set `REDIS_PASSWORD` on both VMs for the LAN Redis bind. The boot guard is in code. The operator action is still open.
- **OP-004.** Pin OpenSearch and Mailpit away from `:latest`. The Huey consumer exposes no HTTP probe; its liveness shows in the admin health grid via the Redis storage ping.
- **OP-005.** Documented as "migrations not in compose". `Dockerfile.flask` already runs `flask db upgrade` in `CMD`. Revisit the ticket before doing more work.

### Epics not started or unfinished

- **32.** HashiCorp Vault for secrets. All steps unchecked. `.env` is still the secret source.
- **37.** Functional-set security audit (`Assist/TODO_Sec37.md`). All 11 sets unchecked.
- **38.** Closed. Needle replaced by deterministic extractors plus a judge tie-break.
- **39.** Not written yet.

`feature_list.json` still claims `reset_sh` passes. There is no `reset.sh` in the tree. Wipe is `docker compose down` plus delete `./data/*`.

## Known limits

- Crawl is Python BFS. The Nutch container is health-checked and unused by crawl code.
- Nutch image must stay on the pinned digest. `:latest` after 2026-05-03 dropped `startserver`.
- Single-machine `docker-compose.yml` does not mount `config.ini`. Hosts come from Compose `environment:`.
- That file publishes Flask on `5000` and OpenSearch on `9200`. MariaDB and Redis are loopback only.
- Two-VM services compose publishes Redis on the VM LAN address. Use a password.
- Flask health on the all-in-one file probes `/` with `curl -s`. The app file probes `/api/healthz`.
- MCP search is BM25 only. Design text once asked for BM25 plus vector. The server does not do that.
- `api-push` ships `flask_app/adapters/example.py` only. You write the real adapter.
- StarDict files are not in git. Put them in `dicts/`.
- Vector cosine is not set on the index mapping (SEARCH-002).
- Result snippets are noisy (QUAL-003).
- systemd units exist. They are not enabled here. `shse.service` hardcodes a local `WorkingDirectory`.
- `config.ini` and `.env` are gitignored. Git also ignores `docker-compose.app.yml` and `docker-compose.services.yml` because they hold private IPs.

Older design text claimed Apache Tika on Nutch, Metha as the primary OAI path, Nutch REST crawl jobs, and MCP as a non-goal. The code does not match those claims.

## Design non-goals

These decisions still stand:

- No public-internet search
- No full AI chat. Use a separate chat UI if you need that.
- No network-diagram import
- Admin-managed crawler config only. No per-user crawl lists.
- No crawl of authenticated or private content

Deferred stretch from the original design, still not built:

- Forgejo, PeerTube, Jellyfin, Discourse, and LMS API extractors
- Outline, Zulip, and Matrix service-account pipelines
- Whisper transcripts for public audio
- Rendertron (or similar) for JS-only public SPAs
- PDF/DOCX extraction (Tika is not in this stack)

## How to verify

```bash
.venv/bin/pytest tests/ -q
docker compose ps
curl -sk https://localhost:8443/api/healthz
```

Playwright and Kiwix tests need a running stack. See [SETUP.md](SETUP.md).
