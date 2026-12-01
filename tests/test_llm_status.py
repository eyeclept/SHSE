"""
Author: Richard Baldwin
Date:   2026

Description:
    Tests for the last-run LLM status records and the admin panel that reads them.
"""
# Imports
import pytest


def test_record_and_snapshot_round_trip(sqlite_app, db_session):
    """
    Input: one outcome per model kind plus a concurrency record
    Output: snapshot returns each payload and the concurrency record
    """
    from flask_app.services import llm_status

    llm_status.record("chat", True, "AI summary answered")
    llm_status.record("embedding", False, "0/3 documents vectorized")
    llm_status.record("vision", True, "2 captioned")
    llm_status.record_concurrency(["vision", "embedding"], True, "caption pass")

    snap = llm_status.snapshot()
    assert snap["chat"]["ok"] is True
    assert snap["embedding"]["ok"] is False
    assert snap["vision"]["detail"] == "2 captioned"
    assert snap["concurrency"]["kinds"] == ["vision", "embedding"]
    assert snap["concurrency"]["overlap"] is True


def test_snapshot_without_records_is_none(sqlite_app, db_session):
    """
    Input: empty settings table
    Output: every kind None and concurrency None
    """
    from flask_app.services import llm_status

    snap = llm_status.snapshot()
    assert all(snap[k] is None for k in llm_status.KINDS)
    assert snap["concurrency"] is None
