"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Shared helpers for Huey task modules.
"""
# Imports
import logging
import threading

# Globals
logger = logging.getLogger(__name__)

# One Flask app per worker process. create_app() is expensive: it registers
# blueprints, seeds the default admin, and attaches a RotatingFileHandler to
# the root logger. Rebuilding it on every task leaked a log handler each time.
# Build it once and reuse it.
_app = None
_app_lock = threading.Lock()


# Functions
def enqueue(task):
    """
    Input: task - a Huey TaskWrapper
    Output: callable that enqueues the task and returns its Result
    Details:
        Call sites use the Celery-era name .delay. Huey enqueues by calling
        the wrapper, so this adapter keeps .delay working.
    """
    def delay(*args, **kwargs):
        return task(*args, **kwargs)
    return delay


def _build_app_context():
    """
    Input: None
    Output: (Flask app, db). Tasks use this when no session is injected.
    Details:
        Returns a process-wide singleton Flask app from create_app, plus db.
        Thread-safe via double-checked locking.
        Deferred import avoids a circular import at module load time.
    """
    global _app
    from flask_app import db as _db
    if _app is not None:
        return _app, _db
    with _app_lock:
        if _app is None:
            from flask_app import create_app
            _app = create_app()
    return _app, _db
