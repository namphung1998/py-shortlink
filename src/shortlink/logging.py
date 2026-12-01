"""JSON-lines logging on stdout, built on stdlib `logging`.

This module is named like the stdlib one, so inside it `import logging` is
the stdlib (absolute imports) and it must never be run as a script.
"""

import json
import logging
import socket
import sys
import traceback
from contextvars import ContextVar
from datetime import UTC, datetime

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)

_LOGGING_KWARGS = ("exc_info", "stack_info")


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str) -> None:
        super().__init__()
        self.service = service
        self.instance = socket.gethostname()

    def format(self, record: logging.LogRecord) -> str:
        moment = datetime.fromtimestamp(record.created, UTC)
        event = getattr(record, "event", None)
        line: dict[str, object] = {
            "ts": moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z",
            "level": record.levelname.lower(),
            "event": event or "log",
            "service": self.service,
            "instance": self.instance,
            "logger": record.name,
        }
        request_id = request_id_var.get()
        if request_id is not None:
            line["request_id"] = request_id
        if event is None:
            line["message"] = record.getMessage()
        else:
            line.update(getattr(record, "fields", {}))
        if record.exc_info and record.exc_info[0] is not None:
            line["exc_type"] = record.exc_info[0].__name__
            line["exc"] = "".join(traceback.format_exception(*record.exc_info)).rstrip()
        return json.dumps(line, separators=(",", ":"), default=str)


class StdoutHandler(logging.StreamHandler):
    """Writes to whatever `sys.stdout` is at emit time (so pytest's capsys sees it)."""

    def __init__(self) -> None:
        super().__init__()

    @property
    def stream(self):
        return sys.stdout

    @stream.setter
    def stream(self, value) -> None:
        pass


def configure_logging(service: str, level: str) -> None:
    handler = StdoutHandler()
    handler.setFormatter(JsonFormatter(service))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level.upper())
    for name in ("uvicorn", "uvicorn.error", "asyncpg"):
        forwarded = logging.getLogger(name)
        forwarded.handlers.clear()
        forwarded.propagate = True
    access = logging.getLogger("uvicorn.access")
    access.handlers.clear()
    access.propagate = False
    access.disabled = True


def log_event(logger: logging.Logger, level: int, event: str, **fields: object) -> None:
    logging_kwargs = {name: fields.pop(name) for name in _LOGGING_KWARGS if name in fields}
    logger.log(level, event, extra={"event": event, "fields": fields}, **logging_kwargs)
