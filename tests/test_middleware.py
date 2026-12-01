import dataclasses
import json
import re

from shortlink import app as app_module


def log_lines(capsys, event: str) -> list[dict]:
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    return [line for line in lines if line["event"] == event]


async def test_generates_request_id_header(client):
    r = await client.post("/api/urls", json={"url": "https://example.com"})
    assert re.fullmatch(r"[0-9a-f]{16}", r.headers["X-Request-ID"])


async def test_echoes_incoming_request_id(client, capsys):
    capsys.readouterr()
    r = await client.post(
        "/api/urls", json={"url": "https://example.com"}, headers={"X-Request-ID": "abc"}
    )
    assert r.headers["X-Request-ID"] == "abc"
    (request_line,) = log_lines(capsys, "http_request")
    assert request_line["request_id"] == "abc"


async def test_http_request_log_fields(client, capsys):
    capsys.readouterr()
    r = await client.post("/api/urls", json={"url": "https://example.com"})
    (line,) = log_lines(capsys, "http_request")
    assert line["method"] == "POST" and line["path"] == "/api/urls"
    assert line["status"] == 201 and line["level"] == "info"
    assert isinstance(line["duration_ms"], float)
    assert line["request_id"] == r.headers["X-Request-ID"]
    assert line["logger"] == "shortlink.http"


async def test_log_requests_false_suppresses(client_for, settings, capsys):
    quiet = dataclasses.replace(settings, log_requests=False)
    async with client_for(quiet) as quiet_client:
        capsys.readouterr()
        r = await quiet_client.post("/api/urls", json={"url": "https://example.com"})
    assert r.status_code == 201
    assert log_lines(capsys, "http_request") == []


async def test_request_id_is_reset_after_request(client):
    from shortlink.logging import request_id_var

    await client.post("/api/urls", json={"url": "https://example.com"})
    assert request_id_var.get() is None


async def test_unhandled_error_returns_500_and_is_logged(client, monkeypatch, capsys):
    async def broken_create_link(pool, req, allocator):
        raise RuntimeError("boom")

    monkeypatch.setattr(app_module, "create_link", broken_create_link)
    capsys.readouterr()
    r = await client.post("/api/urls", json={"url": "https://example.com"})
    assert r.status_code == 500
    request_id = r.headers["X-Request-ID"]
    out = capsys.readouterr().out
    lines = [json.loads(line) for line in out.splitlines()]
    (error_line,) = [line for line in lines if line["event"] == "unhandled_error"]
    assert error_line["level"] == "error" and error_line["request_id"] == request_id
    assert error_line["exc_type"] == "RuntimeError" and "boom" in error_line["exc"]
    (request_line,) = [line for line in lines if line["event"] == "http_request"]
    assert request_line["status"] == 500 and request_line["request_id"] == request_id
