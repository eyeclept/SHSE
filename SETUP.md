# SHSE setup

This file is the install and deploy guide. Read [README.md](README.md) for what SHSE does.

## 1. What you need

- Docker Engine 24 or newer. Check with `docker --version`.
- Docker Compose plugin v2. Check with `docker compose version`.
- Git.
- About 10 GB free disk.
- About 4 GB free RAM for BM25 only. Add GPU VRAM if you want LLM features.

Use `docker compose`, not the old `docker-compose` binary.

## 2. Config files

SHSE uses two files.

| File | Holds | Tracked in git |
|---|---|---|
| `.env` | Secrets only | No |
| `config.ini` | Hosts, ports, models, flags | No. Copy `config.ini.example`. |

Environment variables override `config.ini`. Compose `environment:` blocks also override.

### 2.1 Create `.env`

1. Copy the template.

```bash
cp .env.example .env
```

2. Set these required keys.

| Key | Rule |
|---|---|
| `SECRET_KEY` | Long random string. Placeholders refuse to boot. |
| `MARIADB_PASSWORD` | App database user password |
| `MARIADB_ROOT_PASSWORD` | MariaDB root password |
| `OPENSEARCH_INITIAL_ADMIN_PASSWORD` | 8+ chars, one uppercase, one number, one special |

Generate a secret key:

```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

3. Set optional keys only if you use the feature.

| Key | Use |
|---|---|
| `REDIS_PASSWORD` | Required when Redis is not on loopback |
| `SSO_CLIENT_SECRET` | OIDC client secret |
| `SMTP_PASSWORD` | Outbound mail |
| `HA_URL`, `HA_TOKEN`, `HA_WEATHER_ENTITY` | Home Assistant weather |
| `INFLUXDB_URL`, `INFLUXDB_TOKEN`, `INFLUXDB_ORG`, `INFLUXDB_BUCKET` | InfluxDB weather |
| `LAT`, `LON` | Open-Meteo / NWS weather |
| `NTP_SERVER` | Date/time card clock |

The app refuses to start when `SECRET_KEY` is empty, `change-me`, or `change-me-to-a-long-random-string`.

The app refuses to start when Redis is not loopback and `REDIS_PASSWORD` is empty.

### 2.2 Create `config.ini`

1. Copy the template.

```bash
cp config.ini.example config.ini
```

2. Replace `YOUR_SERVICES_HOST`, `YOUR_LLM_HOST`, `YOUR_DOMAIN_OR_IP`, and `YOUR_SMTP_HOST`.

Single-machine Compose sets hosts in `environment:` (`mariadb`, `redis`, `opensearch`, `nutch`). That file does not mount `config.ini`. Host-side `cli.py` still reads `config.ini` on the host. For host CLI, set those hosts to `localhost`.

Two-VM Compose mounts `config.ini` into Flask and Celery. Point every `[mariadb]`, `[opensearch]`, `[redis]`, `[nutch]`, and `[smtp]` host at the Services VM.

`[llm] api_base` is an OpenAI-compatible root such as `http://HOST:11434/v1`. Leave it blank to disable LLM features.

`[laya] enabled` defaults to `false`. Cards work without Laya. Laya only orders cards when two extractors match.

`[ratelimit] login` default is `10 per minute`. Raise it only on a private test host.

## 3. TLS certificates

Nginx will not start without `nginx/certs/cert.pem` and `nginx/certs/key.pem`. Git ignores those files.

Create a development cert:

```bash
openssl req -x509 -newkey rsa:4096 -keyout nginx/certs/key.pem \
    -out nginx/certs/cert.pem -days 365 -nodes \
    -subj "/CN=localhost"
```

For a real cert, copy the PEM files into `nginx/certs/` and restart Nginx.

```bash
docker compose restart nginx
```

`nginx/nginx.conf` uses TLS 1.2 and TLS 1.3 only.

## 4. Single-machine stack

This is the path for a fresh clone. File: `docker-compose.yml`.

1. Create `.env` as in section 2.1.
2. Create the TLS certs as in section 3.
3. Start the stack.

```bash
docker compose up -d
```

4. Wait for OpenSearch. First boot often takes 30 to 60 seconds.

```bash
docker compose ps
docker compose logs opensearch --tail=50
```

5. Open `https://localhost:8443`. Accept the self-signed warning.
6. An empty user table redirects `/login` to `/setup`. Create the first admin.
7. Use a password of at least 8 characters.

There is no default `admin` / `admin` account.

The Flask image runs `flask db upgrade` before it serves. You do not run migrations by hand on this path.

Create the OpenSearch index before the first search, or let the first crawl create it:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python cli.py create-index
```

Host `cli.py` needs `config.ini` with localhost hosts and the same `.env` secrets.

### Ports on `docker-compose.yml`

| Host port | Service |
|---|---|
| 8888 | Nginx HTTP. Redirects to HTTPS. |
| 8443 | Nginx HTTPS. UI and API. |
| 5000 | Flask, published |
| 9200 | OpenSearch HTTPS |
| 127.0.0.1:3306 | MariaDB |
| 127.0.0.1:6379 | Redis |
| 8081 | Nutch REST (health probe only) |

MariaDB and Redis bind to loopback on this file. Redis may run with a blank password here.

Data lives in `./data/` bind mounts. `docker compose down -v` does not delete that data.

### Rebuild app containers

```bash
bash rebuild.sh
```

That rebuilds Flask, the worker, and beat. It then reloads Nginx.

## 5. First crawl

1. Edit `config/crawler.example.yaml` or write your own YAML.
2. Upload it.

```bash
.venv/bin/python cli.py upload-config config/crawler.example.yaml
```

You can also paste YAML on Admin -> Config. An upload replaces every target row. Job rows stay. The app sets their `target_id` to null.

3. Start a crawl.

```bash
.venv/bin/python cli.py crawl myblog
.venv/bin/python cli.py jobs
```

Or use Admin -> Targets.

4. After you change schedules, restart beat.

```bash
docker compose restart celery_beat
```

Beat reads the schedule at start. redbeat stores it in Redis.

## 6. Crawler YAML

Top-level keys: `defaults`, `targets`, `settings`.

A target inherits unset fields from `defaults`. Nested `schedule` keys merge.

Schedule fields:

| Field | Values |
|---|---|
| `frequency` | `hourly`, `daily`, `weekly`, `monthly` |
| `day` | Weekday name, or 1-31 for monthly |
| `time` | `HH:MM` 24-hour |
| `timezone` | IANA name such as `UTC` |

Target types:

| `type` | Required fields |
|---|---|
| `service` | `nickname`, `url`. Optional: `ip`, `port`, `route`, `tls_verify`, `crawl_depth` |
| `network` | `network` (CIDR) |
| `oai-pmh` | `nickname`, `url`, `endpoint` |
| `feed` | `nickname`, `url`, `feed_path` |
| `api-push` | `nickname`, `url`, `adapter` |

`adapter` is a module name under `flask_app/adapters/` without `.py`. Copy `example.py` and implement `fetch(target)`.

`settings.llm` writes `system_settings` on upload. Keys: `embed_model`, `gen_model`, `summary_template`. The template must contain `{context}` and `{query}`. Values apply on the next request.

`tls_verify: false` skips TLS checks for that target only. Use it for a lab self-signed cert.

Default `crawl_depth` is 2. `0` is the seed page only.

## 7. Optional features

### LLM

Set `[llm] api_base` in `config.ini`. Single-machine Compose already sets `LLM_API_BASE=http://host.docker.internal:11434/v1`.

Pull the models you named. Defaults in `config.ini.example`:

- embed: `nomic-embed-text`
- summary: `granite4.1:8b`
- rewrite: `granite4.1:3b`
- translate: `aya-expanse:8b`

Set `query_rewrite = true` to enable the rewriter.

CPU embedding fallback:

```bash
.venv/bin/pip install -r requirements-cpu-fallback.txt
```

Then set `cpu_fallback = true` in `[llm]`. The default Docker image does not include that extra package.

### SSO

1. Set `[sso] enabled = true` in `config.ini`.
2. Set `provider_url` to the issuer base. The app appends `/.well-known/openid-configuration`.
3. Set `client_id` in `config.ini`.
4. Set `SSO_CLIENT_SECRET` in `.env`.
5. Set `admin_group` to the OIDC group that maps to `admin`.
6. Set `local_auth = false` only when you want SSO-only login.

### SMTP

Set `[smtp] host` in `config.ini`. Leave it blank to hide "Forgot password". Mailpit on the services stack listens on 1025 (SMTP) and 8025 (UI).

### StarDict

Place StarDict 2.4.2 trees under `dicts/`. The Flask container mounts `./dicts` at `/app/dicts`. Set `[stardict] dict_path` if you change that path.

### MCP server

The MCP service is behind the `mcp` profile. It is not started by a normal `up`.

```bash
docker compose --profile mcp up -d
curl http://localhost:8765/health
```

Tool: `search_lab`. Transport: `http://localhost:8765/mcp`. BM25 only.

```bash
claude mcp add --transport http shse http://localhost:8765/mcp
```

On two-VM Compose, start it the same way against `docker-compose.app.yml`.

### Kiwix test target

```bash
docker compose --profile test up kiwix -d
```

Kiwix serves `wikipedia_en_100_nopic_2026-04.zim` at `http://localhost:8082`. Add it as a `service` target. Use `tls_verify: false` and a shallow `crawl_depth`.

A separate `docker-compose.kiwix.yml` exists for a dedicated Kiwix VM.

### Laya

Laya is the `laya` model in Ollama. The app reaches it through GpuBroker-Proxy on port 11434.

1. Pull `laya:latest` into Ollama on the GPU host.
2. From the App VM, run `curl http://GPU_HOST:11434/health`. The body must include `"status": "ok"`.
3. Set `[laya] api_base` to `http://GPU_HOST:11434` and set `enabled = true`.

The client sends `POST /v1/systemone` with `"model": "laya"`. GpuBroker-Proxy admits that request. Cards still work if Laya is down. The dispatcher then uses the default card order.


## 8. Two-VM stack

These files exist in this working tree. Git ignores them. A public clone may omit them.

| File | VM | Containers |
|---|---|---|
| `docker-compose.app.yml` | App | Flask, Celery worker, Celery beat, Nginx, optional MCP |
| `docker-compose.services.yml` | Services | OpenSearch, MariaDB, Redis, Nutch, Mailpit |

On the Services VM:

1. Copy `.env` with the database and OpenSearch passwords.
2. Set `REDIS_PASSWORD` to a strong value.
3. Bind ports to the static address of that VM, not `0.0.0.0`.
4. Start the file.

```bash
docker compose -f docker-compose.services.yml up -d
```

On the App VM:

1. Use the same `REDIS_PASSWORD` and database password.
2. Point `config.ini` at the Services VM.
3. `docker-compose.app.yml` already mounts `config.ini`.
4. Start the file.

```bash
docker compose -f docker-compose.app.yml up -d
```

App Nginx publishes 80 and 443 on that file. Flask is bound to `127.0.0.1:5000`.

`Assist/deploy.sh` rsyncs this tree to the App VM and rebuilds Flask, worker, and beat. It never overwrites the remote `.env`.

Do not put live VM addresses in a public copy of this file.

## 9. systemd

Unit files live in `systemd/`.

| Unit | Compose file |
|---|---|
| `shse.service` | `docker-compose.yml` |
| `shse-app.service` | `docker-compose.app.yml` |
| `shse-services.service` | `docker-compose.services.yml` |
| `shse-kiwix.service` | `docker-compose.kiwix.yml` |

`shse.service` has a machine-local `WorkingDirectory`. Edit that path before you install it.

Install one unit:

```bash
sudo cp systemd/shse.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now shse
```

Check status:

```bash
systemctl status shse
journalctl -u shse -f
```

The units are Type=oneshot with RemainAfterExit. `systemctl reload` runs `docker compose restart`.

These units are not enabled on the current host. See [STATE_OF_THE_PROGRAM.md](STATE_OF_THE_PROGRAM.md).

## 10. Host CLI

```bash
.venv/bin/python cli.py stats
.venv/bin/python cli.py list-targets
.venv/bin/python cli.py crawl-all
.venv/bin/python cli.py crawl-incremental NICKNAME
.venv/bin/python cli.py vectorize
.venv/bin/python cli.py wipe-index --yes
.venv/bin/python cli.py reindex NICKNAME
.venv/bin/python cli.py reindex-all --yes
.venv/bin/python cli.py setup-db
```

`setup-db` creates the database and app user on an existing MariaDB. Use it when Compose is not creating the schema for you.

Remote API CLI:

```bash
python shse_cli/shse.py config setup
python shse_cli/shse.py search "linux kernel"
python shse_cli/shse.py targets list
```

Credentials go in `~/.config/shse/credentials` mode 0600.

## 11. Tests

```bash
.venv/bin/pip install -r requirements.txt
.venv/bin/playwright install chromium
.venv/bin/pytest tests/ -q
```

Most tests use SQLite and mocks. They do not need Docker.

Live tests need the stack. Playwright talks to `http://localhost:5000`. Kiwix tests need `--profile test`. Mailpit tests use the `mailpit` marker.

```bash
.venv/bin/pytest tests/test_playwright.py -v
.venv/bin/pytest tests/test_kiwix.py -v
```

`tests/test_setup.py` calls `Assist/init.sh`. That script is a private baseline check. It is not part of a public install.

## 12. Upgrade and stop

Upgrade a single-machine clone:

```bash
git pull
docker compose build
docker compose up -d
```

Stop:

```bash
docker compose down
```

Wipe bind-mount data:

```bash
docker compose down
rm -rf data/opensearch data/mariadb data/nutch
```

There is no `reset.sh` in this tree.

## 13. Images and health

| Service | Image |
|---|---|
| OpenSearch | `opensearchproject/opensearch:latest` |
| MariaDB | `mariadb:11` |
| Redis | `redis:7-alpine` |
| Nutch | `apache/nutch` pinned by digest. Do not change it to `:latest`. |
| Nginx | `nginx:1.27-alpine` |
| Flask / MCP | `Dockerfile.flask` (Python 3.11) |
| Celery | `Dockerfile.celery` |
| Mailpit | `axllent/mailpit:latest` (services compose) |
| Kiwix | `ghcr.io/kiwix/kiwix-serve:latest` |

Nutch `:latest` after 2026-05-03 dropped the REST module. Keep the digest pin.

OpenSearch and Mailpit still use `:latest`. Pin them after you record the running version.

On `docker-compose.yml`, Flask and Celery wait for `service_started`, not `service_healthy`. The stack can come up while OpenSearch is still starting. Search returns empty until the index is up.

On `docker-compose.app.yml`, Flask health is `GET /api/healthz`. The all-in-one file still probes `/`.

## 14. Logs

Flask writes `logs/flask.log`. Celery writes `logs/celery.log`. Both rotate at 5 MiB, 3 backups.

`create_app()` creates `logs/` if it is missing. Set `SHSE_LOG_DIR` when the default path is not writable.

Expected external failures log at WARNING and then fall back. Unexpected errors log with `logger.exception`.
