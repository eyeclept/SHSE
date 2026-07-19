"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    SystemSetting model. Key-value store for admin-configurable runtime settings.
    Rows are written by config_parser.persist_targets() when a YAML config is
    uploaded; read by llm.py at call time with env-var fallback.
"""
# Imports
import logging

from flask_app import db

# Globals
logger = logging.getLogger(__name__)

# Short TTL for settings read on every request (e.g. the "api.enabled" kill switch) —
# fresh enough that an operator toggle takes effect within seconds, long enough to
# absorb the read off of every single authenticated API request.
_SETTING_CACHE_TTL = 30


# Functions
class SystemSetting(db.Model):
    """
    Input: None
    Output: ORM model mapped to the system_settings table
    Details:
        key   — setting name (e.g. "llm.gen_model"); primary key
        value — setting value as TEXT; None means "use default"
    """
    __tablename__ = "system_settings"

    key = db.Column(db.String(128), primary_key=True)
    value = db.Column(db.Text, nullable=True)

    @classmethod
    def get_cached_value(cls, key: str, ttl: int = _SETTING_CACHE_TTL):
        """
        Input:  key — SystemSetting primary key
                ttl — seconds to cache the value for (default 30)
        Output: the setting's value (str), or None if the row doesn't exist
        Details:
            Read-through cache via services.cache.cached_json. Bypassed under Flask
            TESTING and degrades to a live DB read on any Redis failure, so callers
            never need their own fallback.
        """
        from flask_app.services.cache import cached_json

        def _read():
            row = db.session.get(cls, key)
            return row.value if row else None

        return cached_json(f"syssetting:{key}", ttl, _read)

    @classmethod
    def invalidate_cache(cls, key: str):
        """
        Input:  key — SystemSetting primary key to invalidate
        Output: None
        Details:
            Deletes the cached value written by get_cached_value(), so the next read
            goes straight to the DB. Call after writing a row whose cached value must
            be immediately correct. Any Redis failure is logged at WARNING and
            swallowed — a missing invalidation just means the old TTL runs out
            naturally, not a crash.
        """
        from flask_app.services.cache import get_redis

        try:
            get_redis().delete(f"syssetting:{key}")
        except Exception:
            logger.warning("SystemSetting.invalidate_cache: failed for key=%s", key, exc_info=True)


if __name__ == "__main__":
    pass
