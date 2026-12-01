"""
Author: Richard Baldwin
Date:   2026

Description:
    Tests for the image caption pass and the LLM describe helper.
"""
# Imports
from unittest.mock import MagicMock, patch

import pytest


def test_describe_image_posts_chat_with_image():
    """
    Input: PNG bytes and a fake chat-completions response
    Output: the trimmed description, with the image sent as a data URI
    """
    from flask_app.services import llm

    session = MagicMock()
    session.post.return_value = MagicMock(
        status_code=200,
        json=MagicMock(return_value={
            "choices": [{"message": {"content": "  a red bicycle  "}}],
        }),
    )
    session.post.return_value.raise_for_status.return_value = None

    text = llm.describe_image(b"png-bytes", "image/png", session=session)

    assert text == "a red bicycle"
    payload = session.post.call_args.kwargs["json"]
    assert payload["messages"][0]["content"][1]["image_url"]["url"].startswith(
        "data:image/png;base64,"
    )


def test_describe_image_returns_none_on_error():
    """
    Input: a chat response carrying an error field
    Output: None, never a raise
    """
    from flask_app.services import llm

    session = MagicMock()
    session.post.return_value = MagicMock(
        status_code=200, json=MagicMock(return_value={"error": "nope"}))
    session.post.return_value.raise_for_status.return_value = None

    assert llm.describe_image(b"png-bytes", "image/png", session=session) is None


def test_caption_pass_writes_description_and_vector(tmp_path, monkeypatch,
                                                   db_session, service_target):
    """
    Input: one indexed image row with no description
    Output: the document is rewritten with alt plus caption, and the row is
            marked described so the next pass skips it
    """
    from flask_app.config import Config
    from flask_app.services import crawler
    from celery_worker.tasks.caption import _caption_pending_impl

    monkeypatch.setattr(Config, "CRAWLER_DB_PATH", str(tmp_path / "c.sqlite"))
    monkeypatch.setattr(Config, "CAPTION_ENABLED", True)
    monkeypatch.setattr(Config, "LLM_API_BASE", "http://llm")

    conn = crawler._crawler_connect(Config.CRAWLER_DB_PATH)
    conn.execute(
        "INSERT INTO pages (target_key, url, depth, state, title, text,"
        " content_type, page_url, fetched_at)"
        " VALUES (?,?,0,'indexed','A cat','A cat','image/*',?,?)",
        (str(service_target.id), "http://svc.lab/cat.png", "http://svc.lab/",
         "2026-01-01T00:00:00"),
    )
    conn.commit()

    http = MagicMock()
    resp = MagicMock(status_code=200, content=b"png-bytes")
    resp.headers = {"Content-Type": "image/png"}
    resp.raise_for_status.return_value = None
    http.get.return_value = resp

    backend = MagicMock()
    with patch("celery_worker.tasks.caption.describe_image",
               create=True, return_value="A ginger cat on a sofa"), \
         patch("flask_app.services.llm.describe_image",
               return_value="A ginger cat on a sofa"), \
         patch("flask_app.services.llm.get_image_embedding",
               return_value=[0.5] * 2048), \
         patch("flask_app.services.index_backend.get_backend",
               return_value=backend):
        result = _caption_pending_impl(http_session=http)

    assert result["captioned"] == 1
    kwargs = backend.index_document.call_args.kwargs
    assert "A ginger cat on a sofa" in kwargs["text"]
    assert kwargs["text"].startswith("A cat.")
    assert kwargs["embeddings"] is not None and len(kwargs["embeddings"]) == 2048

    described = conn.execute(
        "SELECT description, described_at FROM pages WHERE url=?",
        ("http://svc.lab/cat.png",),
    ).fetchone()
    conn.close()
    assert described[0] == "A ginger cat on a sofa"
    assert described[1]


def test_caption_pass_is_disabled_without_llm(tmp_path, monkeypatch, db_session):
    """
    Input: CAPTION_ENABLED false
    Output: state disabled and no backend work
    """
    from flask_app.config import Config
    from celery_worker.tasks.caption import _caption_pending_impl

    monkeypatch.setattr(Config, "CRAWLER_DB_PATH", str(tmp_path / "c.sqlite"))
    monkeypatch.setattr(Config, "CAPTION_ENABLED", False)

    assert _caption_pending_impl()["state"] == "disabled"
