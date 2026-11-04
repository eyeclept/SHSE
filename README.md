# Self-Hosted Search Engine (SHSE)

SHSE indexes and searches pages on your private network. It does not search the public web.

The stack is Flask, Celery, OpenSearch, MariaDB, Redis, and Nginx. An optional OpenAI-compatible LLM endpoint adds embeddings, AI summaries, query rewrite, and translation.

Admins define crawl targets in YAML or the admin UI. Celery Beat runs scheduled crawls. Users search from the web UI, the JSON API, or the `shse` remote CLI.

See [SETUP.md](SETUP.md) for install steps. See [STATE_OF_THE_PROGRAM.md](STATE_OF_THE_PROGRAM.md) for done work and remaining work.

## Search

- BM25 multi-field retrieval in OpenSearch. OpenSearch boosts the title field. Fuzziness is `AUTO`.
- Hybrid search fuses BM25 and vector hits with Reciprocal Rank Fusion (k=60).
- BM25 results render first. Vector hits and keyword chips load over HTMX.
- Optional query rewriter turns long questions into short search terms.
- Dork operators: `site:`, `inurl:`, `intitle:`, `filetype:`, `"exact phrase"`, `-exclude`.
- Filters: service name and content type. Sort: relevance, newest, oldest.
- Query prep: preamble strip, normalize, stopwords, synonym expand from `config/synonyms.yaml`.

If the LLM endpoint is down, search falls back to BM25. No error page.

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

Each card has a deterministic extractor in `flask_app/services/card_extractors.py`. A card shows only when its extractor reads every part of the query. When two extractors match, the Laya service orders them. Without Laya, the dispatcher uses a fixed order.

## Crawling

Celery workers run a same-host BFS in `flask_app/services/nutch.py`. They fetch HTML with `requests`. They do not drive Nutch REST jobs.

The design rule is public content only. SHSE indexes pages an unauthenticated visitor can see. It does not crawl authenticated or private surfaces.

Other ingest types:

- `network`: CIDR sweep, then the same BFS
- `oai-pmh`: OAI-PMH harvest
- `feed`: RSS, Atom, or ActivityPub
- `api-push`: a Python adapter under `flask_app/adapters/`

Text is split into chunks of about 800 words. The indexer skips unchanged chunks by content hash. After a crawl, it deletes docs for that nickname whose `crawled_at` is older than the run start. A vectorize job then backfills embeddings when an LLM is configured. Incremental crawl resumes from a saved frontier.

Default depth is 2 hops. Default URL cap is 500 per run (`config.ini [nutch]`). See [STATE_OF_THE_PROGRAM.md](STATE_OF_THE_PROGRAM.md) for coverage limits.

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

## JSON API

`GET /api/search` accepts `q`, `page`, `tab`, repeatable `filter_service`, and `sort` (`relevance` / `newest` / `oldest`).

`GET /api/stats` returns document count, service count, and last crawl time.

`GET /api/semantic` feeds the HTMX rail (vector hits, chips, summary).

API tokens authenticate the `/api/v1/*` routes used by `shse_cli`. The search JSON routes are CSRF-exempt.

## Architecture

```mermaid
graph TD
    User([Browser]) -->|HTTPS 8443| Nginx
    Nginx -->|proxy| Flask["Flask UI + API"]
    Flask --> MariaDB[(MariaDB)]
    Flask --> OpenSearch[(OpenSearch)]
    Flask --> Redis[(Redis broker)]
    Redis --> Worker[Celery worker]
    Redis --> Beat[Celery Beat]
    Worker -->|BFS fetch| Targets[HTTP targets]
    Worker --> OpenSearch
    Flask -->|optional| LLM[OpenAI-compatible LLM]
    Worker -->|embed| LLM
```

| Service | Role | Required |
|---|---|---|
| OpenSearch | BM25 index and vectors | Yes |
| MariaDB | Users, history, targets, jobs | Yes |
| Redis | Celery broker and redbeat state | Yes |
| Flask + Celery | UI, API, crawls, schedules | Yes |
| Nginx | TLS and `/admin` auth_request | Recommended |
| LLM API | Embeddings, summaries, rewrite, translate | No |
| MCP server | `search_lab` tool on port 8765 | No |
| Laya service | Orders answer cards when two match | No |

An Apache Nutch container still starts in Compose and is health-checked. Crawl code does not call it.

## Hardware

Figures below are idle `docker stats` from an earlier deploy. Re-check before you size a host.

| Piece | Idle RAM |
|---|---|
| Flask + worker + beat + Nginx | about 500 MiB |
| OpenSearch (heap `-Xms1g -Xmx1g`) | about 1.7 GiB |
| MariaDB + Redis + Nutch container | about 400 MiB |
| BM25-only total | about 2.6 GiB |

LLM VRAM is one generative model plus `nomic-embed-text` (about 270 MiB). Peak with granite4.1:8b is about 5.5 GiB. Ollama unloads idle models after about 5 minutes.

CPU embedding fallback needs `requirements-cpu-fallback.txt` and `[llm] cpu_fallback = true`. That path pulls sentence-transformers and PyTorch.

You can split the stack across two VMs. App VM: Flask, Celery, Nginx. Services VM: OpenSearch, MariaDB, Redis, Nutch, Mailpit.

## Quick start

1. Follow [SETUP.md](SETUP.md).
2. Open `https://localhost:8443` and create the first admin at `/setup`.
3. Upload `config/crawler.example.yaml` or add a target in Admin.
4. Run a crawl. Search.

## License

MIT
