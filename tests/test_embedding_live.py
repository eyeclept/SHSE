"""
Author: Richard Baldwin
Date:   2026

Description:
    Live probes for the embedding path. These talk to real servers and skip
    when a server is absent, so they never fail a machine that hosts neither.

    The three probes separate the layers:
      * the model server itself (hosting),
      * the SHSE client code against that server (request shape and parsing),
      * the configured LiteLLM gateway (routing).
"""
# Imports
import base64

import pytest
import requests

_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
_LOCAL_BASE = "http://127.0.0.1:8799/v1"
_GATEWAY_TIMEOUT = 8


def _reachable(base, headers=None):
    try:
        return requests.get(f"{base}/models", headers=headers or {},
                            timeout=1).status_code == 200
    except Exception:
        return False


def test_model_server_embeds_text_and_image():
    """
    Input: POST /embeddings to the model server, once as text and once as an image
    Output: 200 with a 2048-float vector each
    Details:
        Failure here means the model hosting, not SHSE.
    """
    if not _reachable(_LOCAL_BASE):
        pytest.skip(f"model server not reachable at {_LOCAL_BASE}")

    model = "qwen3-vl-embedding-2b"
    text = requests.post(f"{_LOCAL_BASE}/embeddings",
                         json={"model": model, "input": "hello"}, timeout=20)
    assert text.status_code == 200
    assert len(text.json()["data"][0]["embedding"]) == 2048

    data_uri = "data:image/png;base64," + base64.b64encode(_PNG).decode("ascii")
    image = requests.post(f"{_LOCAL_BASE}/embeddings",
                          json={"model": model, "input": data_uri}, timeout=20)
    assert image.status_code == 200
    assert len(image.json()["data"][0]["embedding"]) == 2048


def test_shse_client_uses_the_model_server(monkeypatch):
    """
    Input: SHSE llm helpers pointed at the model server
    Output: a text vector and an image vector, both 2048 floats
    Details:
        Exercises the real request body SHSE builds, so a payload or parsing
        bug fails here even when the server is healthy.
    """
    from flask_app.services import llm

    if not _reachable(_LOCAL_BASE):
        pytest.skip(f"model server not reachable at {_LOCAL_BASE}")

    monkeypatch.setattr(llm, "_LLM_API_BASE", _LOCAL_BASE)
    monkeypatch.setattr(llm, "_LLM_EMBED_MODEL", "qwen3-vl-embedding-2b")

    text_vec = llm.get_embedding("hello")
    image_vec = llm.get_image_embedding(_PNG, "image/png")

    assert text_vec is not None and len(text_vec) == 2048
    assert image_vec is not None and len(image_vec) == 2048


@pytest.mark.xfail(strict=False,
                   reason="gateway primary deployment unreachable; remove when Samael is back")
def test_gateway_embeds_within_the_client_timeout():
    """
    Input: POST /embeddings through Config.LLM_API_BASE
    Output: 200 inside the client timeout
    Details:
        A timeout here means LiteLLM is holding the request on an unreachable
        deployment. the primary gateway deployment is order 1 for the VL models and
        the local 8799 server is order 2.
    """
    from flask_app.config import Config

    base = (Config.LLM_API_BASE or "").rstrip("/")
    if not base:
        pytest.skip("LLM_API_BASE is not configured")
    headers = {"Authorization": f"Bearer {Config.LLM_API_KEY}"} if Config.LLM_API_KEY else {}
    if not _reachable(base, headers):
        pytest.skip(f"gateway not reachable at {base}")
    resp = requests.post(
        f"{base}/embeddings",
        json={"model": "qwen3-vl-embedding-2b", "input": "hello"},
        headers=headers,
        timeout=_GATEWAY_TIMEOUT,
    )
    assert resp.status_code == 200
    assert len(resp.json()["data"][0]["embedding"]) == 2048
