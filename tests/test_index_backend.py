"""
Author: Richard Baldwin
Date:   2026
Email: eyeclept@pm.me

Description:
    Tests for the search backend selector (flask_app/services/index_backend.py).
    OpenSearch must resolve by default; an unknown name is a hard
    configuration error; Meilisearch is selectable and exposes the same
    surface.
"""
# Imports
import logging

import pytest

from flask_app.config import Config
from flask_app.services import meilisearch, opensearch
from flask_app.services.index_backend import SearchBackend, get_backend

# Globals
logger = logging.getLogger(__name__)

_METHODS = (
    "get_client",
    "create_index",
    "wipe_index",
    "index_document",
    "vector_search",
    "bm25_search",
    "execute_bm25",
    "get_unvectorized",
    "delete_stale",
    "delete_by_nickname",
)


# ── Selection ────────────────────────────────────────────────────────────────

def test_default_backend_is_opensearch(monkeypatch):
    monkeypatch.setattr(Config, "SEARCH_BACKEND", "opensearch")
    assert get_backend() is opensearch


def test_backend_name_is_case_and_space_insensitive(monkeypatch):
    monkeypatch.setattr(Config, "SEARCH_BACKEND", "  OpenSearch ")
    assert get_backend() is opensearch


def test_blank_backend_falls_back_to_opensearch(monkeypatch):
    monkeypatch.setattr(Config, "SEARCH_BACKEND", "")
    assert get_backend() is opensearch


def test_opensearch_module_satisfies_protocol():
    assert isinstance(opensearch, SearchBackend)
    for name in _METHODS:
        assert callable(getattr(opensearch, name))


def test_unknown_backend_raises_and_logs(monkeypatch, caplog):
    monkeypatch.setattr(Config, "SEARCH_BACKEND", "elasticsearch")
    with caplog.at_level(logging.ERROR, logger="flask_app.services.index_backend"):
        with pytest.raises(ValueError, match="unknown SEARCH_BACKEND"):
            get_backend()
    assert any("elasticsearch" in r.message for r in caplog.records)


def test_meilisearch_backend_is_selectable(monkeypatch):
    monkeypatch.setattr(Config, "SEARCH_BACKEND", "meilisearch")
    assert get_backend() is meilisearch
    assert isinstance(meilisearch, SearchBackend)


def test_meilisearch_module_satisfies_protocol():
    assert isinstance(meilisearch, SearchBackend)
    for name in _METHODS:
        assert callable(getattr(meilisearch, name))


def test_meilisearch_has_no_placeholder_failures():
    """
    Input: meilisearch module
    Output: the fail-closed placeholder helper and its message are gone
    Details:
        The backend is implemented now. A leftover _unavailable() or
        _NOT_IMPLEMENTED would mean some operation still fails closed while
        Config.SEARCH_BACKEND points at Meilisearch.
    """
    assert not hasattr(meilisearch, "_unavailable")
    assert not hasattr(meilisearch, "_warned")
