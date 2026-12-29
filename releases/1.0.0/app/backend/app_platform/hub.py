"""
app_platform/hub.py
-------------------
Sends CENTRA's logs and health to the logging hub (Center), so RR and Riya
can see problems across every app in one place.

- Off unless CENTER_KEY is set.
- Read-only: CENTRA offers the hub no commands, so nothing there can change
  anything here.
- Never in the way: sending happens on a background thread, and if the hub
  is down CENTRA carries on (logs wait in memory, oldest dropped first).
- Routine page-request lines stay out.
- For a crash, only the error type and the code locations are sent. The
  error text stays in CENTRA's own log, because database errors can contain
  the customer's name, email or address.
"""
from __future__ import annotations

import logging
import traceback
from pathlib import Path

from sqlalchemy import text

from app_platform.center_client import Center
from app_platform.config import BACKEND_DIR, get_settings
from app_platform.logger import get_logger, redact, request_id_var

log = get_logger("hub")

REQUEST_LOGGER = "centra.http"      # middlewares/security.py: one INFO line per page request
MAX_MESSAGE = 1000
# Only these `extra=` fields are sent; a new field stays in CENTRA until it is added here.
SENT_FIELDS = ("event", "business_id", "booking", "order", "job", "step", "status", "reason", "tool")


def describe_exception(exc: BaseException) -> str:
    """Error type plus where it happened, without the error's own text."""
    stack = traceback.extract_tb(exc.__traceback__)
    ours = [f for f in stack if f.filename.startswith(str(BACKEND_DIR))]
    frames = ours[-5:] or stack[-5:]        # CENTRA's own lines; library ones only if there are none
    where = " < ".join(f"{Path(f.filename).name}:{f.lineno} {f.name}" for f in reversed(frames))
    return f"{type(exc).__name__} at {where or 'unknown'}"


class HubHandler(logging.Handler):
    def __init__(self, center: Center):
        super().__init__(logging.INFO)
        self.center = center

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if record.name == REQUEST_LOGGER and record.levelno < logging.WARNING:
                return
            message = record.getMessage()
            if record.exc_info and record.exc_info[1] is not None:
                message += " | " + describe_exception(record.exc_info[1])
            fields = {k: v if isinstance(v, (int, float)) else redact(str(v))
                      for k in SENT_FIELDS if (v := getattr(record, k, None)) is not None}
            ref = request_id_var.get()              # the "ref ..." a customer sees in an error message
            self.center.log(record.levelname.lower(), redact(message)[:MAX_MESSAGE],
                            trace="" if ref == "-" else ref, logger=record.name, **fields)
        except Exception:  # noqa: BLE001  (logging must never break a request)
            pass


def health() -> dict:
    """Sent every minute. Reports the error type only: its text can include the database address."""
    from dbhandlers.database import get_engine

    try:
        with get_engine().connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001
        return {"healthy": False, "database": False, "reason": f"database unreachable ({type(exc).__name__})"}
    return {"healthy": True, "database": True}


class Hub:
    """A running connection. stop() sends what is left and detaches."""

    def __init__(self, center: Center):
        self.center = center
        self.handler = HubHandler(center)

    def start(self) -> "Hub":
        logging.getLogger("centra").addHandler(self.handler)
        self.center.start()
        return self

    def stop(self) -> None:
        logging.getLogger("centra").removeHandler(self.handler)
        self.center.stop()


def start_hub(version: str) -> Hub | None:
    s = get_settings()
    if not s.center_key:
        return None
    try:
        center = Center(s.center_url, s.center_key, version=version, timeout_s=5)
        center.health(health)
        hub = Hub(center).start()
    except Exception as exc:  # noqa: BLE001  (a wrong hub setting must not stop CENTRA from starting)
        log.error("logging hub not connected: %s", type(exc).__name__)
        return None
    log.info("logging hub connected; CENTRA %s started env=%s payments=%s email=%s storage=%s",
             version, s.app_env, s.payments_mode, s.email_backend, s.storage_backend)
    return hub
