"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    SHSE admin CLI. Provides command-line access to crawl management,
    index operations, crawler config, and job status.

    Requires the Docker stack (MariaDB, Redis, OpenSearch) to be running.
    Huey tasks are dispatched asynchronously; the CLI prints the task ID
    and returns immediately. The Huey consumer processes the task in the background.

Usage:
    python cli.py <command> [args]
    python cli.py --help
"""
# Imports
import argparse
import logging
import os
import sys
import textwrap

logger = logging.getLogger(__name__)

# Globals
_COMMANDS = {}


# Functions
def _load_env():
    """
    Input: None
    Output: None
    Details:
        Loads .env from the project root into the environment.
        Safe to call multiple times; python-dotenv skips already-set vars.
    """
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))


def _get_app():
    """
    Input: None
    Output: (Flask app, db)
    Details:
        Creates and returns a Flask app instance for DB access.
        Called lazily so import-time errors surface only when a command runs.
    """
    from flask_app import create_app, db
    return create_app(), db


def _lookup_target(db_session, nickname):
    """
    Input: db_session, nickname str
    Output: CrawlerTarget ORM object
    Details:
        Exits with an error message if no target with that nickname exists.
    """
    from flask_app.models.crawler_target import CrawlerTarget
    target = db_session.query(CrawlerTarget).filter_by(nickname=nickname).first()
    if target is None:
        print(f"error: no target with nickname '{nickname}'", file=sys.stderr)
        sys.exit(1)
    return target


def cmd_stats(_args):
    """
    Input: parsed args (unused)
    Output: prints index stats to stdout
    Details:
        Queries OpenSearch for document count, service count, and last crawl time.
    """
    _load_env()
    from flask_app.services.index_backend import get_backend
    try:
        client = get_backend().get_client()
        count = client.count(index="shse_pages").get("count", 0)
        agg = client.search(index="shse_pages", body={
            "size": 0,
            "aggs": {"svc": {"cardinality": {"field": "service_nickname"}}},
        })
        svc_count = agg["aggregations"]["svc"]["value"]
        last = client.search(index="shse_pages", body={
            "size": 1, "sort": [{"crawled_at": "desc"}], "_source": ["crawled_at"],
        })
        hits = last["hits"]["hits"]
        last_crawl = hits[0]["_source"].get("crawled_at", "never")[:19] if hits else "never"
        print(f"documents : {count:,}")
        print(f"services  : {svc_count}")
        print(f"last crawl: {last_crawl}")
    except Exception as exc:
        print(f"error: could not reach OpenSearch — {exc}", file=sys.stderr)
        sys.exit(1)


def cmd_list_targets(_args):
    """
    Input: parsed args (unused)
    Output: prints all crawler targets to stdout
    Details:
        Lists each target's id, nickname, type, url/network, and schedule frequency.
    """
    _load_env()
    app, db = _get_app()
    with app.app_context():
        from flask_app.models.crawler_target import CrawlerTarget
        import yaml as _yaml
        targets = db.session.query(CrawlerTarget).order_by(CrawlerTarget.id).all()
        if not targets:
            print("no targets configured")
            return
        fmt = "{:<4}  {:<24}  {:<10}  {:<32}  {}"
        print(fmt.format("id", "nickname", "type", "url / network", "schedule"))
        print("-" * 90)
        for t in targets:
            addr = t.url or t.network or ""
            sched = ""
            if t.schedule_yaml:
                try:
                    s = _yaml.safe_load(t.schedule_yaml)
                    sched = s.get("frequency", "") if s else ""
                except Exception:
                    logger.warning("list-targets: malformed schedule_yaml for target %s", t.id, exc_info=True)
            print(fmt.format(
                t.id,
                (t.nickname or "")[:24],
                t.target_type[:10],
                addr[:32],
                sched,
            ))


def cmd_upload_config(args):
    """
    Input: args.file - path to YAML config file
    Output: prints count of persisted targets
    Details:
        Parses the YAML file and replaces all existing crawler targets in MariaDB.
        Existing CrawlJob rows are preserved with target_id nulled out.
    """
    _load_env()
    path = args.file
    if not os.path.isfile(path):
        print(f"error: file not found: {path}", file=sys.stderr)
        sys.exit(1)
    with open(path) as f:
        yaml_str = f.read()

    from flask_app.config_parser import parse_config, persist_targets
    try:
        parsed = parse_config(yaml_str)
    except Exception as exc:
        print(f"error: YAML parse failed — {exc}", file=sys.stderr)
        sys.exit(1)

    app, db = _get_app()
    with app.app_context():
        created = persist_targets(yaml_str, parsed, db.session)
        print(f"persisted {len(created)} target(s)")
        for t in created:
            print(f"  {t.id:>4}  {t.target_type:<10}  {t.nickname or t.network or ''}")


def cmd_crawl(args):
    """
    Input: args.nickname - target nickname to crawl
    Output: prints dispatched Huey task ID
    Details:
        Looks up the target in MariaDB and dispatches crawl_target.delay().
        The Huey consumer processes the task asynchronously.
    """
    _load_env()
    app, db = _get_app()
    with app.app_context():
        target = _lookup_target(db.session, args.nickname)
        from celery_worker.tasks.harvest import crawl_target
        try:
            result = crawl_target.delay(target.id)
            print(f"dispatched crawl for '{args.nickname}' (target {target.id})")
            print(f"task id: {result.id}")
        except Exception as exc:
            logger.warning("Task dispatch failed — Redis unreachable: %s", exc, exc_info=True)
            print("error: task queue unavailable — is Redis running?", file=sys.stderr)
            sys.exit(1)


def cmd_crawl_deep(args):
    """
    Input: args.nickname - target nickname
    Output: prints dispatched Huey task ID
    Details:
        Dispatches a whole-site walk. Depth, page count, and frontier size are
        unbounded; a URL already present in the frontier is never fetched
        again, so link cycles terminate.
    """
    _load_env()
    app, db = _get_app()
    with app.app_context():
        target = _lookup_target(db.session, args.nickname)
        from celery_worker.tasks.harvest import crawl_all_links
        try:
            result = crawl_all_links.delay(target.id)
            print(f"dispatched deep crawl for '{args.nickname}' (target {target.id})")
            print(f"task id: {result.id}")
        except Exception as exc:
            logger.warning("Task dispatch failed — Redis unreachable: %s", exc, exc_info=True)
            print("error: task queue unavailable — is Redis running?", file=sys.stderr)
            sys.exit(1)


def cmd_crawl_incremental(args):
    """
    Input: args.nickname - target nickname to crawl incrementally
    Output: prints dispatched Huey task ID
    Details:
        Looks up the target and dispatches crawl_incremental.delay(). Resumes
        BFS discovery from the target's saved frontier (new pages only) rather
        than re-walking pages already indexed; does not remove stale pages.
        Use 'reindex' instead when you need to catch content changes/removals
        on already-indexed pages.
    """
    _load_env()
    app, db = _get_app()
    with app.app_context():
        target = _lookup_target(db.session, args.nickname)
        from celery_worker.tasks.harvest import crawl_incremental
        try:
            result = crawl_incremental.delay(target.id)
            print(f"dispatched incremental crawl for '{args.nickname}' (target {target.id})")
            print(f"task id: {result.id}")
        except Exception as exc:
            logger.warning("Task dispatch failed — Redis unreachable: %s", exc, exc_info=True)
            print("error: task queue unavailable — is Redis running?", file=sys.stderr)
            sys.exit(1)


def cmd_crawl_all(_args):
    """
    Input: parsed args (unused)
    Output: prints dispatched Huey task ID
    Details:
        Dispatches crawl_all.delay() which fans out to one task per target.
    """
    _load_env()
    from celery_worker.tasks.harvest import crawl_all
    try:
        result = crawl_all.delay()
        print(f"dispatched crawl-all")
        print(f"task id: {result.id}")
    except Exception as exc:
        logger.warning("Task dispatch failed — Redis unreachable: %s", exc, exc_info=True)
        print("error: task queue unavailable — is Redis running?", file=sys.stderr)
        sys.exit(1)


def cmd_reindex(args):
    """
    Input: args.nickname. Target nickname to reindex
    Output: prints dispatched Huey task ID
    Details:
        Looks up the target and dispatches reindex_target.delay().
        That task runs a fresh crawl. It does not wipe the index first.
        delete_stale() removes pages this crawl did not visit.
    """
    _load_env()
    app, db = _get_app()
    with app.app_context():
        target = _lookup_target(db.session, args.nickname)
        from celery_worker.tasks.index import reindex_target
        try:
            result = reindex_target.delay(target.id)
            print(f"dispatched reindex for '{args.nickname}' (target {target.id})")
            print(f"task id: {result.id}")
        except Exception as exc:
            logger.warning("Task dispatch failed — Redis unreachable: %s", exc, exc_info=True)
            print("error: task queue unavailable — is Redis running?", file=sys.stderr)
            sys.exit(1)


def cmd_reindex_all(args):
    """
    Input: args.yes. Skip confirmation prompt
    Output: prints dispatched Huey task ID
    Details:
        Dispatches reindex_all.delay(). That task fans out one crawl per target.
        It does not wipe the index first. Prompts for confirmation unless --yes
        is passed.
    """
    _load_env()
    if not args.yes:
        answer = input("this will wipe the entire OpenSearch index. continue? [y/N] ")
        if answer.strip().lower() != "y":
            print("aborted")
            return
    from celery_worker.tasks.index import reindex_all
    try:
        result = reindex_all.delay()
        print(f"dispatched reindex-all")
        print(f"task id: {result.id}")
    except Exception as exc:
        logger.warning("Task dispatch failed — Redis unreachable: %s", exc, exc_info=True)
        print("error: task queue unavailable — is Redis running?", file=sys.stderr)
        sys.exit(1)


def cmd_vectorize(_args):
    """
    Input: parsed args (unused)
    Output: prints dispatched Huey task ID
    Details:
        Dispatches vectorize_pending.delay() to backfill embeddings for all
        documents where vectorized=false.
    """
    _load_env()
    from celery_worker.tasks.vectorize import vectorize_pending
    try:
        result = vectorize_pending.delay()
        print(f"dispatched vectorize-pending")
        print(f"task id: {result.id}")
    except Exception as exc:
        logger.warning("Task dispatch failed — Redis unreachable: %s", exc, exc_info=True)
        print("error: task queue unavailable — is Redis running?", file=sys.stderr)
        sys.exit(1)


def cmd_create_index(_args):
    """
    Input: parsed args (unused)
    Output: prints result of index creation
    Details:
        Creates the shse_pages OpenSearch index with the full knn_vector schema.
        No-op if the index already exists.
    """
    _load_env()
    from flask_app.services.index_backend import get_backend
    try:
        resp = get_backend().create_index()
        if resp.get("already_exists"):
            print("index already exists — no changes made")
        else:
            print(f"index created: {resp}")
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)


def cmd_wipe_index(args):
    """
    Input: args.yes - skip confirmation prompt
    Output: prints count of deleted documents
    Details:
        Deletes all documents from the shse_pages index. The index structure
        is preserved. Prompts for confirmation unless --yes is passed.
    """
    _load_env()
    if not args.yes:
        answer = input("this will delete ALL documents from the index. continue? [y/N] ")
        if answer.strip().lower() != "y":
            print("aborted")
            return
    from flask_app.services.index_backend import get_backend
    try:
        resp = get_backend().wipe_index()
        print(f"deleted {resp.get('deleted', 0):,} documents")
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)


def cmd_search(args):
    """
    Input: args.query - search string
           args.page  - 1-indexed page number (default 1)
           args.limit - results per page (default 10)
    Output: prints ranked BM25 results to stdout
    Details:
        Queries the /api/search endpoint and formats results for the terminal.
        Requires the Flask service to be running (docker compose up).
    """
    _load_env()
    import json
    import urllib.request
    import urllib.parse

    flask_host = os.environ.get("FLASK_HOST", "localhost")
    flask_port = os.environ.get("FLASK_PORT", "5000")
    base = f"http://{flask_host}:{flask_port}"

    params = urllib.parse.urlencode({"q": args.query, "page": args.page})
    url = f"{base}/api/search?{params}"

    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            data = json.loads(resp.read())
    except Exception as exc:
        print(f"error: could not reach Flask at {base} — {exc}", file=sys.stderr)
        print("  is the stack running? try: docker compose up -d", file=sys.stderr)
        sys.exit(1)

    total = data.get("total", 0)
    took = data.get("took_ms", 0)
    results = data.get("results", [])
    q = data.get("q", args.query)
    page = data.get("page", 1)
    page_count = data.get("page_count", 1)

    if not results:
        print(f'no results for "{q}"')
        return

    print(f'{total:,} results for "{q}"  ({took}ms)  page {page}/{page_count}')
    print()
    for i, r in enumerate(results, start=1 + (page - 1) * args.limit):
        title = r.get("title", "") or r.get("url", "")
        url_val = r.get("url", "")
        service = r.get("service", "")
        snippet = r.get("snippet", "").strip()
        vectorized = r.get("vectorized", False)
        vec_tag = "" if vectorized else "  [BM25 only]"

        print(f"  [{i}] {title}{vec_tag}")
        if service:
            print(f"      service: {service}")
        print(f"      {url_val}")
        if snippet:
            print(textwrap.fill(snippet, width=78,
                                initial_indent="      ",
                                subsequent_indent="      "))
        print()

    if page < page_count:
        print(f"  next page: python cli.py search \"{q}\" --page {page + 1}")


def _reset_admin_password_impl(db_session, username, new_password):
    """
    Input: db_session, username str, new_password str
    Output: None (prints success) or raises SystemExit(1) on failure
    Details:
        Queries users for an admin-role row matching username.
        Sets the new bcrypt password and commits. Server-shell access is the
        authorization gate; no current-password check is performed.
    """
    from flask_app.models.user import User
    user = db_session.query(User).filter_by(username=username).first()
    if user is None:
        print(f"error: no user '{username}' found", file=sys.stderr)
        sys.exit(1)
    if user.role != "admin":
        print(f"error: user '{username}' is not an admin (role={user.role!r})", file=sys.stderr)
        sys.exit(1)
    user.set_password(new_password)
    db_session.commit()
    print(f"password updated for admin user '{username}'")


def cmd_setup_db(args):
    """
    Input: args.admin_user, args.admin_password (prompted if absent)
    Output: None
    Details:
        Bootstraps SHSE's database and application user on a pre-existing MariaDB
        instance. Reads target database name, host, port, and app user credentials
        from Config (config.ini + .env); connects as the specified admin user to
        run CREATE DATABASE / CREATE USER / GRANT via SQLAlchemy's engine and
        parameterized text() calls; then verifies the app user can connect.

        Safe to re-run: CREATE DATABASE IF NOT EXISTS and CREATE USER IF NOT EXISTS
        are idempotent. GRANT is also idempotent on MariaDB.

        Use this when connecting SHSE to a pre-existing MariaDB shared with other
        services. The admin user only needs CREATE, CREATE USER, and GRANT privileges.
        After this command, run 'flask db upgrade' to apply SHSE's schema migrations.
    """
    _load_env()
    from flask_app.config import Config
    from sqlalchemy import create_engine, text

    host = Config.MARIADB_HOST
    port = Config.MARIADB_PORT
    app_password = Config.MARIADB_PASSWORD
    db_name  = Config.MARIADB_DB
    app_user = Config.MARIADB_USER

    admin_user = args.admin_user
    admin_password = args.admin_password
    if not admin_password:
        import getpass
        admin_password = getpass.getpass(f"Password for {admin_user}@{host}: ")

    # --- Phase 1: admin connection - no database selected ---
    engine = create_engine(
        f"mysql+pymysql://{admin_user}:{admin_password}@{host}:{port}/",
        isolation_level="AUTOCOMMIT",
        echo=False,
    )
    try:
        with engine.connect() as conn:
            # Use SQLAlchemy's dialect identifier preparer to quote identifiers safely.
            # Passwords are bound parameters - SQLAlchemy handles value escaping.
            q = engine.dialect.identifier_preparer.quote

            conn.execute(text(
                f"CREATE DATABASE IF NOT EXISTS {q(db_name)} "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            ))
            print(f"database '{db_name}': ready")

            conn.execute(
                text(f"CREATE USER IF NOT EXISTS {q(app_user)}@'%' IDENTIFIED BY :pw"),
                {"pw": app_password},
            )
            print(f"user '{app_user}': ready")

            conn.execute(text(f"GRANT ALL PRIVILEGES ON {q(db_name)}.* TO {q(app_user)}@'%'"))
            conn.execute(text("FLUSH PRIVILEGES"))
            print(f"grants on '{db_name}': applied")
    except Exception as exc:
        logger.exception("setup-db: admin phase failed")
        print(f"Error: {exc}")
        sys.exit(1)
    finally:
        engine.dispose()

    # --- Phase 2: verify app user can connect ---
    verify_engine = create_engine(
        f"mysql+pymysql://{app_user}:{app_password}@{host}:{port}/{db_name}",
        echo=False,
    )
    try:
        with verify_engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        print(f"connection verified as '{app_user}' — run 'flask db upgrade' to apply migrations")
    except Exception as exc:
        logger.warning("setup-db: app-user verification failed: %s", exc)
        print(f"Warning: could not verify app user connection: {exc}")
        print("Database and user were created. Check MARIADB_PASSWORD in .env and retry.")
    finally:
        verify_engine.dispose()


def cmd_reset_admin_password(args):
    """
    Input: args.username - admin username to reset
    Output: prompts for new password; prints success or error
    Details:
        Server-side recovery tool. Does not require the current password.
        Exits non-zero if the user does not exist or is not an admin.
    """
    _load_env()
    pw1 = input("New password: ")
    if not pw1:
        print("error: password cannot be empty", file=sys.stderr)
        sys.exit(1)
    pw2 = input("Confirm password: ")
    if pw1 != pw2:
        print("error: passwords do not match", file=sys.stderr)
        sys.exit(1)
    app, db = _get_app()
    with app.app_context():
        _reset_admin_password_impl(db.session, args.username, pw1)


def cmd_jobs(args):
    """
    Input: args.limit - max rows to show (default 20)
    Output: prints recent CrawlJob rows
    Details:
        Queries MariaDB for the most recent crawl jobs ordered by started_at desc.
    """
    _load_env()
    app, db = _get_app()
    with app.app_context():
        from flask_app.models.crawl_job import CrawlJob
        from flask_app.models.crawler_target import CrawlerTarget
        rows = (
            db.session.query(CrawlJob)
            .order_by(CrawlJob.started_at.desc())
            .limit(args.limit)
            .all()
        )
        if not rows:
            print("no jobs found")
            return
        fmt = "{:<6}  {:<24}  {:<10}  {:<19}  {}"
        print(fmt.format("id", "nickname", "status", "started", "task_id"))
        print("-" * 90)
        target_cache = {}
        for job in rows:
            if job.target_id not in target_cache:
                t = db.session.get(CrawlerTarget, job.target_id)
                target_cache[job.target_id] = t.nickname if t else "(deleted)"
            nickname = target_cache[job.target_id]
            started = str(job.started_at)[:19] if job.started_at else ""
            task_id = (job.task_id or "")[:36]
            print(fmt.format(job.id, (nickname or "")[:24], job.status, started, task_id))


def _build_parser():
    """
    Input: None
    Output: ArgumentParser
    Details:
        Builds the top-level parser and all subcommand parsers.
    """
    p = argparse.ArgumentParser(
        prog="shse",
        description="SHSE admin CLI",
    )
    sub = p.add_subparsers(dest="command", metavar="<command>")
    sub.required = True

    sub.add_parser("stats", help="show OpenSearch index stats")

    sub.add_parser("list-targets", help="list all crawler targets")

    up = sub.add_parser("upload-config", help="parse and persist a YAML crawler config")
    up.add_argument("file", metavar="FILE", help="path to YAML config file")

    cr = sub.add_parser("crawl", help="crawl a single target by nickname")
    cr.add_argument("nickname", metavar="NICKNAME")

    sub.add_parser("crawl-all", help="crawl all targets")

    cd = sub.add_parser(
        "crawl-deep",
        help="walk every reachable URL on one target: no depth, URL, or frontier cap",
    )
    cd.add_argument("nickname", metavar="NICKNAME")

    ci = sub.add_parser(
        "crawl-incremental",
        help="resume BFS discovery from the saved frontier (new pages only, no stale removal)",
    )
    ci.add_argument("nickname", metavar="NICKNAME")

    ri = sub.add_parser("reindex", help="delete and re-crawl a single target by nickname")
    ri.add_argument("nickname", metavar="NICKNAME")

    ra = sub.add_parser("reindex-all", help="wipe index and re-crawl all targets")
    ra.add_argument("--yes", action="store_true", help="skip confirmation prompt")

    sub.add_parser("vectorize", help="backfill embeddings for unvectorized documents")

    sub.add_parser("create-index", help="create the OpenSearch index (no-op if exists)")

    wi = sub.add_parser("wipe-index", help="delete all documents from the index")
    wi.add_argument("--yes", action="store_true", help="skip confirmation prompt")

    jb = sub.add_parser("jobs", help="show recent crawl jobs")
    jb.add_argument("--limit", type=int, default=20, metavar="N",
                    help="number of rows to show (default 20)")

    sr = sub.add_parser("search", help="search the index and print results")
    sr.add_argument("query", metavar="QUERY", help="search query string")
    sr.add_argument("--page", type=int, default=1, metavar="N",
                    help="page number (default 1)")
    sr.add_argument("--limit", type=int, default=10, metavar="N",
                    help="results per page (default 10)")

    rap = sub.add_parser("reset-admin-password",
                         help="change an admin user's password (server-side recovery)")
    rap.add_argument("username", metavar="USERNAME", help="admin username to reset")

    sdb = sub.add_parser(
        "setup-db",
        help="bootstrap SHSE database and user on a pre-existing MariaDB instance",
        description=(
            "Creates the SHSE database and application user on a pre-existing MariaDB. "
            "Reads target database name, host, and credentials from config.ini/.env. "
            "Idempotent — safe to re-run. After completion, run 'flask db upgrade'."
        ),
    )
    sdb.add_argument(
        "--admin-user", default="root", metavar="USER",
        help="MariaDB admin user with CREATE/GRANT privileges (default: root)",
    )
    sdb.add_argument(
        "--admin-password", default=None, metavar="PASSWORD",
        help="admin password (prompted interactively if omitted)",
    )

    return p


_DISPATCH = {
    "stats":          cmd_stats,
    "list-targets":   cmd_list_targets,
    "upload-config":  cmd_upload_config,
    "crawl":              cmd_crawl,
    "crawl-incremental":  cmd_crawl_incremental,
    "crawl-all":      cmd_crawl_all,
    "crawl-deep":     cmd_crawl_deep,
    "reindex":        cmd_reindex,
    "reindex-all":    cmd_reindex_all,
    "vectorize":      cmd_vectorize,
    "create-index":   cmd_create_index,
    "wipe-index":     cmd_wipe_index,
    "jobs":                  cmd_jobs,
    "search":                cmd_search,
    "reset-admin-password":  cmd_reset_admin_password,
    "setup-db":              cmd_setup_db,
}


if __name__ == "__main__":
    parser = _build_parser()
    args = parser.parse_args()
    _DISPATCH[args.command](args)
