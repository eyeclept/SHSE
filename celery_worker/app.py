"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Huey application instance. Redis is the broker and result store.
    Periodic crawl schedules load from CrawlerTarget.schedule_yaml in MariaDB.
"""
# Imports
import logging
import os
from logging.handlers import RotatingFileHandler

from huey import RedisHuey

# Globals
def _build_redis_url():
    from flask_app.config import Config
    host     = Config.REDIS_HOST
    port     = Config.REDIS_PORT
    password = Config.REDIS_PASSWORD
    auth     = f":{password}@" if password else ""
    return os.environ.get("REDIS_URL") or f"redis://{auth}{host}:{port}/0"

_REDIS_URL = _build_redis_url()

_log_dir = os.path.join(os.path.dirname(__file__), "..", "logs")
os.makedirs(_log_dir, exist_ok=True)
_fmt = "%(asctime)s %(levelname)s %(name)s %(message)s"
_worker_handler = RotatingFileHandler(
    os.path.join(_log_dir, "huey.log"), maxBytes=5 * 1024 * 1024, backupCount=3
)
_worker_handler.setFormatter(logging.Formatter(_fmt))
logging.root.setLevel(logging.INFO)
logging.root.addHandler(_worker_handler)

huey = RedisHuey("shse", url=_REDIS_URL)



# Functions
def load_periodic_tasks(_db_session=None):
    """
    Input:
        _db_session - injectable SQLAlchemy session (tests only); when None
                      a Flask app context is created and db.session is used
    Output: None
    Details:
        Reads all CrawlerTarget rows from MariaDB. Calls to_huey_entry() on each.
        Registers a uniquely named huey periodic task per target. The task body
        lazy-imports scheduled_crawl so tasks register without importing
        harvest at module load. Accepts whatever schedule object to_huey_entry
        returns (huey crontab or compatible). Skips targets with no
        schedule_yaml. Logs failures and continues when the database is
        unreachable.
    """
    import yaml as _yaml
    from flask_app.config_parser import to_huey_entry
    from flask_app.models.crawler_target import CrawlerTarget

    _logger = logging.getLogger(__name__)

    def _build(db_session):
        targets = db_session.query(CrawlerTarget).all()
        for t in targets:
            if not t.schedule_yaml:
                continue
            try:
                sched_dict = _yaml.safe_load(t.schedule_yaml)
            except Exception:
                _logger.warning(
                    "load_periodic_tasks: malformed schedule_yaml for target %s - skipping",
                    t.nickname or t.id,
                    exc_info=True,
                )
                continue
            try:
                entry = to_huey_entry({
                    "type": t.target_type,
                    "nickname": t.nickname,
                    "network": t.network,
                    "schedule": sched_dict,
                })
            except Exception:
                _logger.warning(
                    "load_periodic_tasks: bad schedule for target %s - skipping",
                    t.nickname or t.id,
                    exc_info=True,
                )
                continue
            if not entry:
                continue
            key = t.nickname or t.network or str(t.id)
            task_name = f"scheduled_crawl_{key}"
            schedule = entry["schedule"]
            nick = entry["args"][0]

            @huey.periodic_task(schedule, name=task_name)
            def _run_scheduled_crawl(nickname=nick):
                from celery_worker.tasks.harvest import scheduled_crawl
                return scheduled_crawl(nickname)

    try:
        if _db_session is not None:
            _build(_db_session)
            return
        from flask_app import create_app, db
        app = create_app()
        with app.app_context():
            _build(db.session)
    except Exception:
        _logger.exception("load_periodic_tasks failed - no periodic tasks registered")


@huey.on_startup()
def _load_periodic_schedules():
    """
    Input: None
    Output: None
    Details:
        Consumer startup hook. Registers one periodic task per scheduled
        CrawlerTarget so schedules survive consumer restarts.
    """
    load_periodic_tasks()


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
