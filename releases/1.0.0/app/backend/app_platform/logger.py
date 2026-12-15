"""
app_platform/logger.py
----------------------
Logs go to stdout (Render shows these) and to shared/logs/app/app.log.

Rule for everyone writing log lines: never log a password, OTP code,
payment signature, session token or a full phone number. Use mask_phone()
and mask_email(), and always include the business_id / booking id so a
problem can be traced to one customer.

Tracing a failure in seconds
- Every HTTP request gets a short request id (middlewares/security.py).
  It is attached to every log line written while that request runs, sent
  back as the X-Request-Id header and shown to the user as "ref ..." in
  error messages. Search the logs for that id to see the whole request.
- Production (LOG_FORMAT=json, the default there) writes ONE JSON object
  per line: ts, level, logger, msg, request_id, plus any `extra=` fields
  (event, business_id, booking, ...) and, for errors, error_type and the
  full trace. Development defaults to readable text.
- A safety filter masks anything that looks like an email / UPI id, an
  Indian mobile number or an "otp=123456" style code, even if a log call
  includes one by mistake.
"""
from __future__ import annotations

import contextvars
import json
import logging
import re
import sys
import traceback
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler

from app_platform.config import LOG_DIR

_CONFIGURED = False
request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")

_EMAIL_RE = re.compile(r"([A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]*@([A-Za-z0-9.\-]+)")
_PHONE_RE = re.compile(r"(?<![\w])(?:\+?91[\s\-]?)?[6-9]\d{4}[\s\-]?\d{2}(\d{3})(?![\w])")
_CODE_RE = re.compile(r"(?i)\b(otp|code|pin)([=:\s]+)\d{4,8}\b")
# Standard LogRecord attributes; anything else on a record came from extra={...}.
_STD = set(vars(logging.LogRecord("x", 0, "", 0, "", (), None))) | {"message", "asctime"}


def redact(text: str) -> str:
    text = _EMAIL_RE.sub(lambda m: f"{m.group(1)}***@{m.group(2)}", text)
    text = _PHONE_RE.sub(lambda m: f"***{m.group(1)}", text)
    return _CODE_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}******", text)


class _ContextFilter(logging.Filter):
    """Adds request_id and masks personal data in the final message."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001  (a bad format string must not lose the line)
            msg = str(record.msg)
        record.msg, record.args = redact(msg), None
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname, "logger": record.name,
            "request_id": getattr(record, "request_id", "-"), "msg": record.getMessage(),
        }
        for key, value in vars(record).items():
            if key not in _STD and key not in out and key != "request_id":
                out[key] = value if isinstance(value, (int, float, bool)) or value is None else redact(str(value))
        if record.exc_info and record.exc_info[0] is not None:
            out["error_type"] = record.exc_info[0].__name__
            out["trace"] = redact("".join(traceback.format_exception(*record.exc_info)))
        return json.dumps(out, ensure_ascii=False)


def _text_formatter() -> logging.Formatter:
    return logging.Formatter("%(asctime)s %(levelname)s %(name)s [%(request_id)s] %(message)s")


def setup_logging(level: int = logging.INFO, fmt_name: str | None = None) -> None:
    global _CONFIGURED
    if _CONFIGURED:
        return
    if fmt_name is None:
        from app_platform.config import get_settings

        fmt_name = get_settings().log_format
    fmt = JsonFormatter() if fmt_name == "json" else _text_formatter()
    root = logging.getLogger("centra")
    root.setLevel(level)
    # The MCP library calls logging.basicConfig(), which puts a plain handler on
    # Python's root logger; without this every CENTRA line would print twice.
    root.propagate = False
    ctx = _ContextFilter()
    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(fmt)
    stream.addFilter(ctx)
    root.addHandler(stream)
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(LOG_DIR / "app.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8")
        file_handler.setFormatter(fmt)
        file_handler.addFilter(ctx)
        root.addHandler(file_handler)
    except OSError:
        root.warning("could not open shared/logs/app/app.log; logging to stdout only")
    _CONFIGURED = True


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"centra.{name}")


def mask_phone(phone: str | None) -> str:
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    return f"***{digits[-3:]}" if len(digits) >= 3 else "***"


def mask_email(email: str | None) -> str:
    email = email or ""
    if "@" not in email:
        return "***"
    name, _, domain = email.partition("@")
    return f"{name[:1]}***@{domain}"
