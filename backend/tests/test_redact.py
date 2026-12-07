"""The RPC URL's access key never reaches logs or API responses."""

import io

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from loguru import logger

from core.redact import RedactingStream, RedactJSONResponses, redact

KEY = "0123456789abcdef0123456789abcdef"
NODE = f"https://nd-123-456-789.p2pify.com/{KEY}"
MASKED = "https://nd-123-456-789.p2pify.com/<redacted>"


@pytest.fixture
def node(monkeypatch):
    monkeypatch.setenv("CHAINSTACK_NODE", NODE)


def test_requests_error_text_is_redacted(node):
    out = redact(f"401 Client Error: Unauthorized for url: {NODE}")
    assert out == f"401 Client Error: Unauthorized for url: {MASKED}"


def test_key_quoted_on_its_own_or_with_trailing_slash(node):
    # urllib3: "Max retries exceeded with url: /<key>"
    assert KEY not in redact(f"Max retries exceeded with url: /{KEY}")
    assert KEY not in redact(f"{NODE}/")


def test_query_and_userinfo_secrets(monkeypatch):
    url = "https://user:s3cretpass@rpc.example.com/v2?apikey=abcdef123"
    monkeypatch.setenv("CHAINSTACK_NODE", url)
    out = redact(f"POST {url} failed")
    assert "s3cretpass" not in out and "abcdef123" not in out
    assert "rpc.example.com" in out


def test_other_urls_and_unset_node_are_untouched(node, monkeypatch):
    link = "https://polymarket.com/event/will-it-rain"
    assert redact(link) == link
    monkeypatch.delenv("CHAINSTACK_NODE")
    assert redact(f"x {NODE}") == f"x {NODE}"


def _client() -> TestClient:
    app = FastAPI()
    app.add_middleware(RedactJSONResponses)

    @app.get("/ok")
    def ok():
        return {"success": False, "error": f"balance read failed: {NODE}"}

    @app.get("/fail")
    def fail():
        raise HTTPException(status_code=500, detail=f"Unauthorized for url: {NODE}")

    @app.get("/text")
    def text():
        from fastapi.responses import PlainTextResponse

        return PlainTextResponse("plain")

    return TestClient(app)


def test_json_bodies_are_redacted(node):
    client = _client()
    r = client.get("/ok")
    assert r.json() == {"success": False, "error": f"balance read failed: {MASKED}"}
    assert int(r.headers["content-length"]) == len(r.content)
    r = client.get("/fail")
    assert r.status_code == 500
    assert KEY not in r.text and MASKED in r.text


def test_non_json_bodies_pass_through(node):
    assert _client().get("/text").text == "plain"


def test_loguru_on_a_redacting_stream(node):
    buf = io.StringIO()
    sink = logger.add(RedactingStream(buf), format="{message}")
    try:
        logger.error(f"SecureClient init error: {NODE}")
    finally:
        logger.remove(sink)
    assert KEY not in buf.getvalue() and MASKED in buf.getvalue()
