"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Admin blueprint package. Provides crawl management, index controls, job
    status, system health indicators, and crawler config editing. All routes
    require the admin role. The @admin_required decorator in _shared.py
    enforces that.

    This package is a thin controller. It defines one admin_bp Blueprint.
    Per-concern modules import that object and register their routes.
    URLs, methods, endpoint names (admin.*), and behavior are unchanged
    from the old single admin.py file.
"""
# Imports
import logging

from flask import Blueprint

# Globals
admin_bp = Blueprint("admin", __name__)
logger = logging.getLogger(__name__)

# Import the per-concern route modules AFTER admin_bp exists so each can do
# `from flask_app.routes.admin import admin_bp` and attach its @admin_bp.route
# handlers to the shared object. Imported for their side effects (route
# registration); the noqa keeps linters from flagging the unused names.
from flask_app.routes.admin import config   # noqa: E402,F401
from flask_app.routes.admin import targets  # noqa: E402,F401
from flask_app.routes.admin import jobs     # noqa: E402,F401
from flask_app.routes.admin import users    # noqa: E402,F401
from flask_app.routes.admin import health   # noqa: E402,F401
