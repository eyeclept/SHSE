# Self-Hosted Search Engine (SHSE)

SHSE indexes and searches pages on your private network. It does not search the public web.

The stack is Flask, Huey, an index backend (OpenSearch by default), MariaDB, Redis, and Nginx. An optional OpenAI-compatible LLM gateway (LiteLLM) adds embeddings, AI summaries, query rewrite, translation, and card ranking.

Admins define crawl targets in YAML or the admin UI. The Huey consumer runs scheduled crawls on crontab entries read from the target rows. Users search from the web UI, the JSON API, or the `shse` remote CLI.

See [SETUP.md](SETUP.md) for install steps. See [STATE_OF_THE_PROGRAM.md](STATE_OF_THE_PROGRAM.md) for done work and remaining work.

## Search

- BM25 multi-field retrieval. The backend boosts the title field. Fuzziness is `AUTO`.
- Hybrid search fuses BM25 and vector hits with Reciprocal Rank Fusion (k=60).
- BM25 results render first. Vector hits and keyword chips load over HTMX.
- Optional query rewriter turns long questions into short search terms.
- Dork operators: `site:`, `inurl:`, `intitle:`, `filetype:`, `"exact phrase"`, `-exclude`.
- Filters: service name and content type. Sort: relevance, newest, oldest.
- Query prep: preamble strip, normalize, stopwords, synonym expand from `config/synonyms.yaml`.
- Image tab: embed the text query and k-NN over `image/*` docs.
- Reverse image: `GET /search?image_url=` or POST a file field named `image` (max 5 MiB).

If the LLM endpoint is down, text search falls back to BM25. No error page.

Set `[search] backend` in `config.ini` (`opensearch` or `meilisearch`). Callers use `flask_app.services.index_backend.get_backend()`. Both backends are implemented over plain HTTP; Meilisearch needs its `[meilisearch]` host/port and `MEILI_MASTER_KEY` in `.env`.

## Answer cards

A matching card can appear above BM25 results. Card text is also sent to the AI summary as extra context.

| Card | Trigger examples | Backend |
|---|---|---|
| Dictionary | `define ephemeral` | StarDict files under `dicts/` |
| Date and time | `what time is it`, `days until 2026-08-01` | NTP or system clock |
| Weather | `weather`, `forecast` | Home Assistant, then InfluxDB, then Open-Meteo, then NWS |
| Calculator | `2^10 + 4`, `12 factorial` | AST whitelist evaluator |
| Unit converter | `25 km to miles` | Built-in factor table |
| Translation | `translate dog to French` | LLM translate model |

Each card has a deterministic extractor in `flask_app/services/card_extractors.py`. A card shows only when its extractor reads every part of the query. When two extractors match, the judge model (`[llm] judge_model`, default `d1-mini`) orders them. Without the judge, the dispatcher uses a fixed order.

## Crawling

The Huey consumer runs a same-host BFS in `flask_app/services/crawler.py`. It fetches HTML with `requests`. The Apache Nutch container and its REST server are retired, so no JVM runs.

The design rule is public content only. SHSE indexes pages an unauthenticated visitor can see. It does not crawl authenticated or private surfaces.

Same-host `<img>` tags become index docs (`content_type` `image/*`, `page_url` is the HTML page). Cap is 20 images per page. They are not BFS nodes.

Other ingest types:

- `network`: CIDR sweep, then the same BFS
- `oai-pmh`: OAI-PMH harvest
- `feed`: RSS, Atom, or ActivityPub
- `api-push`: a Python adapter under `flask_app/adapters/`

Text is split into chunks of about 800 words. The indexer skips unchanged chunks by content hash. After a crawl, it deletes docs for that nickname whose `crawled_at` is older than the run start. A vectorize job then backfills embeddings when an LLM is configured. Incremental crawl resumes queued URLs in SQLite (`data/crawler.sqlite`).

Default depth is 2 hops. Default URL cap is 500 per run (`config.ini [crawler]`). Depth `-1` means no hop cap; `max_urls` still applies. See [STATE_OF_THE_PROGRAM.md](STATE_OF_THE_PROGRAM.md) for coverage limits.

## Auth and roles

| Role | Access |
|---|---|
| `admin` | Search, history, settings, all `/admin` pages |
| `user` | Search, own history, settings |

Local auth uses bcrypt. There is no seeded `admin`/`admin` account. An empty user table sends you to `/setup`. Password minimum is 8 characters.

Optional:

- TOTP and FIDO2/WebAuthn, independent of each other
- Email password reset when `[smtp] host` is set (tokens last 1 hour)
- OIDC SSO (Authentik, Keycloak, Authelia). Role comes from the `groups` claim.

Login is rate limited. Default is 10 requests per minute per IP.

## Admin and CLI

Admin UI: health, targets, YAML import, jobs, index ops, users, API tokens.

Two CLIs:

- `python cli.py` on the host. Needs the venv, `.env`, and `config.ini`. Talks to MariaDB, OpenSearch, and Redis directly.
- `python shse_cli/shse.py` talks to the HTTP API with a bearer token.

```bash
python cli.py stats
python cli.py search "nginx reverse proxy"
python cli.py upload-config config/crawler.example.yaml
python cli.py crawl myblog
python cli.py crawl-incremental myblog
python cli.py jobs
python cli.py reset-admin-password admin
```

`cli.py wipe-index --yes` deletes `shse_pages` and recreates it from the current mapping (2048-d k-NN).

## JSON API

`GET /api/search` accepts `q`, `page`, `tab`, repeatable `filter_service`, and `sort` (`relevance` / `newest` / `oldest`).

`GET /api/stats` returns document count, service count, and last crawl time.

`GET /api/semantic` feeds the HTMX rail (vector hits, chips, summary).

API tokens authenticate the `/api/v1/*` routes used by `shse_cli`. The search JSON routes are CSRF-exempt.

## Architecture

```mermaid
graph TD
    User([Browser]) -->|HTTPS| Nginx
    Nginx -->|proxy| Flask["Flask UI + API"]
    Flask --> MariaDB[(MariaDB)]
    Flask --> Index["Index backend"]
    Flask --> Redis[(Redis broker)]
    Redis --> Worker["Huey consumer (-w 1)"]
    Worker -->|BFS fetch| Targets[HTTP targets]
    Worker --> Index
    Flask -->|optional| LLM[LiteLLM]
    Worker -->|embed| LLM
```

| Service | Role | Required |
|---|---|---|
| Index backend | BM25 and 2048-d vectors. OpenSearch or Meilisearch (`[search] backend`) | Yes |
| MariaDB | Users, history, targets, jobs | Yes |
| Redis | Huey broker | Yes |
| Flask + Huey consumer | UI, API, crawls, schedules | Yes |
| Nginx | TLS and `/admin` auth_request | Recommended |
| LiteLLM | Embeddings, summaries, rewrite, translate, judge | No |
| Judge model | Orders answer cards when two match (`[llm] judge_*`) | No |
| Mailpit | Dev SMTP for password-reset tests | No |

Default LLM aliases on LiteLLM (`[llm] api_base`, `LLM_API_KEY`):

| Role | Alias |
|---|---|
| Embed | `qwen3-vl-embedding-2b` (2048-d, text and data-URI images) |
| Chat / rewrite / translate | `lfm3-1.7b` |
| Card judge | `d1-mini` (`POST /v1/systemone`) |

## Hardware

Figures below are idle `docker stats` from an earlier deploy. Re-check before you size a host.

| Piece | Idle RAM |
|---|---|
| Flask + Huey consumer + Nginx | about 500 MiB |
| OpenSearch (heap `-Xms1g -Xmx1g`) | about 1.7 GiB |
| MariaDB + Redis | about 400 MiB |
| BM25-only total | about 2.6 GiB |

LLM VRAM is `lfm3-1.7b` plus `qwen3-vl-embedding-2b` through LiteLLM on port 4000. Set `LLM_API_KEY` in `.env`. The index mapping is 2048-d.

CPU embedding fallback needs `requirements-cpu-fallback.txt` and `[llm] cpu_fallback = true`. That path is nomic 768-d and does not match the 2048-d index.

You can split the stack across two VMs. App VM: Flask, Huey consumer, Nginx. Services VM: OpenSearch, MariaDB, Redis, Mailpit.

## Lighter substitutes

OpenSearch is the large idle process. `get_backend()` is the swap point.

| Current | Lighter option | What you keep | Cost |
|---|---|---|---|
| OpenSearch | Meilisearch hybrid (BM25 + vectors) | One process, often hundreds of MiB RAM | Implemented in `meilisearch.py`. Same 2048-d vectors from LiteLLM. |
| OpenSearch | Typesense | Similar to Meilisearch | New module. Do not let Typesense embed if LiteLLM already does. |
| OpenSearch | Qdrant + Meilisearch | Qdrant for k-NN, Meilisearch for BM25 | Two services. RRF already lives in `search.py`. |
| OpenSearch | MiniSearch (JS) | None of this stack | In-process BM25 for browser/Node. No k-NN. Do not use it as the SHSE index. |
| Mailpit | Remove it | Production SMTP or no password-reset mail | Keep only if you test email locally. |
| MariaDB | SQLite | Single-host only | Breaks the two-VM split. Do not do this on the current deploy. |
| Redis | Keep | Huey broker | Do not replace Redis with MiniSearch. |

Quickwit and ZincSearch target logs. They are a poor fit for this k-NN + BM25 mix.

## Quick start

1. Follow [SETUP.md](SETUP.md).
2. Open `https://localhost:8443` and create the first admin at `/setup`.
3. Upload `config/crawler.example.yaml` or add a target in Admin.
4. Run a crawl. Search.

## License

MIT
