"""
Author: Richard Baldwin
Date:   2026

Description:
    Last observed outcome per LLM model kind, plus the concurrency seen in the
    last run that used more than one kind. Written by the tasks that call the
    models and read by the admin dashboard, so the panel reflects real work and
    never probes the gateway.
"""
# Imports
import json
import logging
from datetime import datetime

# Globals
logger = logging.getLogger(__name__)
KINDS = ("chat", "embedding", "vision")
_KEY_PREFIX = "llm.last."


def record(kind, ok, detail=""):
    """
    Input: kind - one of KINDS; ok - bool; detail - short text for the panel
    Output: None
    Details:
        Upserts one row in system_settings. A write failure is logged and
        never raised, so an unhealthy database cannot break a crawl task.
    """
    if kind not in KINDS:
        logger.warning("llm_status.record: unknown kind %r", kind)
        return
    payload = json.dumps({
        "ok": bool(ok),
        "at": datetime.utcnow().isoformat(timespec="seconds"),
        "detail": detail[:180],
    })
    _write(_KEY_PREFIX + kind, payload)


def record_concurrency(kinds, overlap, detail=""):
    """
    Input: kinds - list of model kinds used by the run; overlap - bool, True
           when more than one kind answered during the same run; detail - text
    Output: None
    Details:
        One record per run, not per call, so the panel can say what the last
        real workload achieved instead of polling the gateway.
    """
    payload = json.dumps({
        "kinds": [k for k in kinds if k in KINDS],
        "overlap": bool(overlap),
        "at": datetime.utcnow().isoformat(timespec="seconds"),
        "detail": detail[:180],
    })
    _write(_KEY_PREFIX + "concurrency", payload)


def snapshot():
    """
    Input: None
    Output: dict - {kind: {ok, at, detail} | None, "concurrency": {...} | None}
    Details:
        Reads system_settings directly. No cache and no gateway probe: the
        admin panel must show the last real result even when the gateway is
        down right now.
    """
    from flask import has_app_context
    from flask_app import db
    from flask_app.models.system_setting import SystemSetting

    out = {kind: None for kind in KINDS}
    out["concurrency"] = None
    if not has_app_context():
        return out
    try:
        rows = db.session.query(SystemSetting).filter(
            SystemSetting.key.like(_KEY_PREFIX + "%")
        ).all()
    except Exception:
        logger.warning("llm_status.snapshot: settings read failed", exc_info=True)
        return out
    for row in rows:
        name = row.key[len(_KEY_PREFIX):]
        try:
            value = json.loads(row.value or "{}")
        except (TypeError, ValueError):
            logger.warning("llm_status.snapshot: bad payload for %s", row.key)
            continue
        if name in KINDS:
            out[name] = value
        elif name == "concurrency":
            out["concurrency"] = value
    return out


def _write(key, value):
    from flask import has_app_context
    from flask_app import db
    from flask_app.models.system_setting import SystemSetting

    if not has_app_context():
        # Direct unit calls to task helpers run outside the worker's app
        # context; there is no settings table to write, so drop the record.
        logger.warning("llm_status: no app context, skipping %s", key)
        return
    try:
        row = db.session.get(SystemSetting, key)
        if row is None:
            db.session.add(SystemSetting(key=key, value=value))
        else:
            row.value = value
        db.session.commit()
    except Exception:
        from flask import has_app_context as _has_ctx
        if _has_ctx():
            db.session.rollback()
        logger.warning("llm_status: could not write %s", key, exc_info=True)
