"""
Copied unchanged from voice_agent/center/client.py; update it there first.

Center client for your apps. One file, standard library only: copy it into
any Python app (CENTRA, ...) and it reports to Center and takes work from it.

    from center_client import Center

    center = Center("https://riya-34nn.onrender.com", os.environ["CENTER_KEY"], version="1.4.2")

    @center.command("resend_invoice", "Email an invoice again",
                    args={"invoice_id": {"type": "string", "required": True}}, risk="auto")
    def resend_invoice(invoice_id):
        mailer.resend(invoice_id)
        return {"sent_to": "customer"}          # Riya reads this back

    @center.command("refund", "Refund an order", risk="confirm",   # owner must say yes
                    args={"order_id": {"type": "string", "required": True},
                          "amount": {"type": "number", "min": 0, "max": 50000}})
    def refund(order_id, amount=None): ...

    center.health(lambda: {"healthy": db.ping(), "queue": jobs.size()})
    center.start()                                 # background thread; never blocks your app

    center.info("order placed", kind="order", order_id="A12", amount=499)
    center.error("payment failed", order_id="A13", gateway="razorpay")
    logging.getLogger().addHandler(center.log_handler())    # or ship your normal logs

    answer = center.ask("Refund over limit", "Refund Rs 12,000 to order A14?",
                        ["approve", "reject"], wait_s=3600)   # blocks this caller only

If Center is unreachable the app carries on: logs wait in a bounded buffer
(oldest dropped first) and are sent when it's back.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import traceback
import urllib.error
import urllib.request
from collections import deque

LEVELS = ("debug", "info", "warning", "error", "critical")


class Center:
    def __init__(self, url: str, key: str, version: str = "", heartbeat_s: float = 60,
                 flush_s: float = 2.0, buffer: int = 10_000, timeout_s: float = 10.0):
        if not url.startswith("https://") and "://localhost" not in url and "://127.0.0.1" not in url:
            raise ValueError("Center URL must be https://")
        self.url = url.rstrip("/") + "/center/v1"
        self.key = key
        self.version = version
        self.heartbeat_s = heartbeat_s
        self.flush_s = flush_s
        self.timeout_s = timeout_s
        self._buf: deque = deque(maxlen=buffer)
        self._commands: dict[str, dict] = {}
        self._health = None
        self._stop = threading.Event()
        self._started = False
        self.dropped = 0

    # ------------------------------------------------------------------ logging
    def log(self, level: str, message: str, kind: str = "log", trace: str = "", **data) -> None:
        if len(self._buf) == self._buf.maxlen:
            self.dropped += 1
        self._buf.append({"level": level if level in LEVELS else "info", "message": str(message),
                          "kind": kind, "ts": time.time(), **({"data": data} if data else {}),
                          **({"trace": trace} if trace else {})})

    def debug(self, message, **kw): self.log("debug", message, **kw)
    def info(self, message, **kw): self.log("info", message, **kw)
    def warning(self, message, **kw): self.log("warning", message, **kw)
    def error(self, message, **kw): self.log("error", message, **kw)
    def critical(self, message, **kw): self.log("critical", message, **kw)

    def decision_made(self, what: str, **data) -> None:
        """Record a decision the app made by itself, so Riya can explain it later."""
        self.log("info", what, kind="decision", **data)

    def log_handler(self, level: int = logging.INFO) -> logging.Handler:
        center = self

        class _H(logging.Handler):
            def emit(self, rec):
                if rec.name.startswith("urllib"):
                    return
                msg = rec.getMessage()
                if rec.exc_info:
                    msg += "\n" + "".join(traceback.format_exception(*rec.exc_info))[-1500:]
                center.log(rec.levelname.lower(), msg, kind="log", logger=rec.name)

        h = _H(level)
        return h

    # ------------------------------------------------------------------ commands
    def command(self, name: str, description: str = "", args: dict | None = None,
                risk: str = "confirm"):
        """Declare something Center (Riya) may ask this app to do. risk='confirm'
        means the owner must say yes first; 'auto' runs straight away."""
        def wrap(fn):
            self._commands[name] = {"fn": fn, "spec": {"name": name, "description": description,
                                                       "args": args or {}, "risk": risk}}
            return fn
        return wrap

    def health(self, fn) -> None:
        """fn() -> dict, sent with every heartbeat. Include "healthy": True/False."""
        self._health = fn

    # ------------------------------------------------------------------ decisions
    def ask(self, title: str, question: str, options: list[str], context: dict | None = None,
            wait_s: float = 0, deadline_s: float | None = None) -> str | int | None:
        """Ask the owner. With wait_s, blocks (this caller only) until answered and
        returns the answer, or None on timeout. Without, returns the decision id."""
        d = self._req("POST", "/decisions", {"title": title, "question": question,
                                             "options": options, "context": context,
                                             "deadline_s": deadline_s})
        if not wait_s:
            return d["id"]
        end = time.time() + wait_s
        while time.time() < end and not self._stop.is_set():
            r = self.answer(d["id"])
            if r is not None:
                return r
            time.sleep(10)
        return None

    def answer(self, decision_id: int) -> str | None:
        r = self._req("GET", f"/decisions/{decision_id}")
        return r.get("answer") if r.get("status") == "decided" else None

    # ------------------------------------------------------------------ plumbing
    def _req(self, method: str, path: str, body=None, timeout: float | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method,
                                     headers={"Authorization": f"Bearer {self.key}",
                                              "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout or self.timeout_s) as r:
            return json.loads(r.read() or b"{}")

    def flush(self) -> None:
        while self._buf:
            batch = [self._buf.popleft() for _ in range(min(500, len(self._buf)))]
            try:
                self._req("POST", "/events", {"events": batch})
            except Exception:
                self._buf.extendleft(reversed(batch))      # try again later
                raise

    def _heartbeat(self) -> None:
        status = {}
        if self._health:
            try:
                status = self._health() or {}
            except Exception as exc:
                status = {"healthy": False, "reason": f"health check raised {exc!r}"[:200]}
        if self.dropped:
            status["center_dropped_logs"] = self.dropped
        self._req("POST", "/heartbeat", {"status": status, "version": self.version})

    def _run(self, cmd: dict) -> None:
        entry = self._commands.get(cmd["name"])
        try:
            if entry is None:
                raise RuntimeError(f"this app has no handler for {cmd['name']}")
            out = entry["fn"](**cmd["args"])
            self._req("POST", f"/commands/{cmd['id']}/result", {"ok": True, "output": out})
            self.info(f"did {cmd['name']}", kind="audit", command_id=cmd["id"])
        except Exception as exc:
            try:
                self._req("POST", f"/commands/{cmd['id']}/result",
                          {"ok": False, "output": {"error": str(exc)[:500]}})
            finally:
                self.error(f"{cmd['name']} failed: {exc}", kind="audit", command_id=cmd["id"])

    def start(self) -> "Center":
        if self._started:
            return self
        self._started = True
        if self._commands:
            try:
                self._req("PUT", "/catalog", {"commands": [c["spec"] for c in self._commands.values()]})
            except Exception as exc:
                logging.getLogger(__name__).warning("Center: couldn't register commands: %s", exc)

        def send_loop():
            last_hb = 0.0
            while not self._stop.wait(self.flush_s):
                try:
                    self.flush()
                    if time.time() - last_hb >= self.heartbeat_s:
                        self._heartbeat()
                        last_hb = time.time()
                except Exception:
                    pass                                    # Center down: keep buffering

        def command_loop():
            while not self._stop.is_set():
                try:
                    for cmd in self._req("GET", "/commands/next?wait=20", timeout=30)["commands"]:
                        self._run(cmd)
                except Exception:
                    self._stop.wait(10)

        threading.Thread(target=send_loop, name="center-send", daemon=True).start()
        if self._commands:
            threading.Thread(target=command_loop, name="center-commands", daemon=True).start()
        return self

    def stop(self, flush: bool = True) -> None:
        self._stop.set()
        if flush:
            try:
                self.flush()
            except Exception:
                pass
