import json
import logging
import re
import socket

import pytest

from shortlink.logging import configure_logging, log_event, request_id_var


@pytest.fixture(autouse=True)
def configured(capsys):
    configure_logging("app", "info")
    token = request_id_var.set(None)
    yield
    request_id_var.reset(token)


def last_record(capsys) -> dict:
    line = capsys.readouterr().out.strip().splitlines()[-1]
    return json.loads(line)


def test_line_is_json_with_fixed_field_order(capsys):
    log_event(logging.getLogger("shortlink.test"), logging.INFO, "startup", version="0.1.0")
    rec = last_record(capsys)
    assert list(rec)[:6] == ["ts", "level", "event", "service", "instance", "logger"]
    assert rec["level"] == "info" and rec["event"] == "startup" and rec["service"] == "app"
    assert rec["instance"] == socket.gethostname() and rec["version"] == "0.1.0"
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", rec["ts"])


def test_request_id_added_from_contextvar(capsys):
    request_id_var.set("abc123")
    log_event(logging.getLogger("shortlink.test"), logging.INFO, "startup")
    rec = last_record(capsys)
    assert rec["request_id"] == "abc123"
    assert list(rec)[6] == "request_id"


def test_no_request_id_field_when_unset(capsys):
    log_event(logging.getLogger("shortlink.test"), logging.INFO, "startup")
    assert "request_id" not in last_record(capsys)


def test_exception_adds_exc_type_and_exc(capsys):
    try:
        raise ValueError("boom")
    except ValueError:
        log_event(logging.getLogger("shortlink.test"), logging.ERROR, "failed", exc_info=True)
    rec = last_record(capsys)
    assert rec["exc_type"] == "ValueError"
    assert "Traceback" in rec["exc"]
    assert "exc_info" not in rec


def test_debug_suppressed_at_info(capsys):
    log_event(logging.getLogger("shortlink.test"), logging.DEBUG, "cache_hit")
    assert capsys.readouterr().out == ""


def test_uvicorn_logger_uses_json(capsys):
    logging.getLogger("uvicorn.error").warning("x")
    rec = last_record(capsys)
    assert rec["logger"] == "uvicorn.error"
    assert rec["event"] == "log" and rec["message"] == "x"
