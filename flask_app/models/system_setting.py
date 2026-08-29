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

# Short TTL for settings read on every request (for example the api.enabled kill switch).
# Fresh enough that an operator toggle takes effect within seconds.
# Long enough to absorb the read off of every authenticated API request.
_SETTING_CACHE_TTL = 30


# Functions
class SystemSetting(db.Model):
    """
    Input: None
    Output: ORM model mapped to the system_settings table
    Details:
        key: setting name (for example "llm.gen_model"). Primary key.
        value: setting value as TEXT. None means use the default.
    """
    __tablename__ = "system_settings"

    key = db.Column(db.String(128), primary_key=True)
    value = db.Column(db.Text, nullable=True)

    @classmethod
    def get_cached_value(cls, key: str, ttl: int = _SETTING_CACHE_TTL):
        """
        Input:  key: SystemSetting primary key
                ttl: seconds to cache the value for (default 30)
        Output: the setting value (str), or None if the row does not exist
        Details:
            Read-through cache via services.cache.cached_json. Bypassed under Flask
            TESTING. Degrades to a live DB read on any Redis failure.
            Callers do not need their own fallback.
        """
        from flask_app.services.cache import cached_json

        def _read():
            row = db.session.get(cls, key)
            return row.value if row else None

        return cached_json(f"syssetting:{key}", ttl, _read)

    @classmethod
    def invalidate_cache(cls, key: str):
        """
        Input:  key: SystemSetting primary key to invalidate
        Output: None
        Details:
            Deletes the cached value written by get_cached_value(). The next read
            goes straight to the DB. Call after writing a row whose cached value must
            be immediately correct. Any Redis failure is logged at WARNING and
            swallowed. A missing invalidation means the old TTL runs out
            naturally. It does not crash.
        """
        from flask_app.services.cache import get_redis

        try:
            get_redis().delete(f"syssetting:{key}")
        except Exception:
            logger.warning("SystemSetting.invalidate_cache: failed for key=%s", key, exc_info=True)


if __name__ == "__main__":
    pass
