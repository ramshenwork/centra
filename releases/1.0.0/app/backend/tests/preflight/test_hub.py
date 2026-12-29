"""
The logging hub connection: off without a key, never in CENTRA's way, no
page-request noise, and no customer details in crash reports.
A small fake hub on localhost stands in for the real one.
"""
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def fake_hub():
    got = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            got.append((self.path, self.headers["Authorization"], body))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}", got
    srv.shutdown()


def connect(monkeypatch, url, key="ctr_test"):
    from app_platform import config
    monkeypatch.setenv("CENTER_URL", url)
    monkeypatch.setenv("CENTER_KEY", key)
    config.reset_settings_cache()


def events(got):
    return [e for path, _, body in got if path == "/center/v1/events" for e in body["events"]]


def hub_handlers():
    from app_platform.hub import HubHandler
    return [h for h in logging.getLogger("centra").handlers if isinstance(h, HubHandler)]


def test_off_without_a_key(app_client):
    with app_client:
        assert not hub_handlers()
        assert app_client.get("/health").status_code == 200


def test_sends_logs_but_not_page_requests_and_detaches(app_client, fake_hub, monkeypatch):
    url, got = fake_hub
    connect(monkeypatch, url)
    with app_client:
        assert app_client.get("/signup").status_code == 200
        assert app_client.post("/api/signup/start", json={}, headers={"X-Centra": "0"}).status_code == 403
        logging.getLogger("centra.payments").error(
            "refund failed payment=%s to=%s", "pay_1", "lakshmi@example.com",
            extra={"event": "refund.failed", "booking": "BK1", "customer_note": "private words"})
    sent = events(got)
    messages = [e["message"] for e in sent]
    assert any("CENTRA 1.0.0 started" in m for m in messages)
    assert any("csrf header missing" in m for m in messages)          # warnings from that logger still go
    assert not any("GET /signup" in m for m in messages)              # routine page requests don't
    refund = next(e for e in sent if "refund failed" in e["message"])
    assert refund["level"] == "error"
    assert refund["data"]["event"] == "refund.failed" and refund["data"]["booking"] == "BK1"
    assert "lakshmi@" not in json.dumps(got) and "private words" not in json.dumps(got)
    assert next(e for e in sent if "csrf header" in e["message"])["trace"]      # the customer's "ref"
    assert all(auth == "Bearer ctr_test" for _, auth, _ in got)
    assert not hub_handlers()


def test_crash_report_has_location_but_no_customer_details(app_client, fake_hub, monkeypatch):
    url, got = fake_hub
    connect(monkeypatch, url)

    @app_client.app.get("/api/boom-test")
    def boom():
        from sqlalchemy import text
        from dbhandlers.database import get_engine
        with get_engine().connect() as c:
            c.execute(text("INSERT INTO nowhere VALUES (:name, :addr)"),
                      {"name": "Lakshmi Rao", "addr": "14 Banjara Hills"})

    app_client.app.router.routes.insert(0, app_client.app.router.routes.pop())   # ahead of the catch-all
    client = TestClient(app_client.app, raise_server_exceptions=False)
    with client:
        r = client.get("/api/boom-test")
        assert r.status_code == 500
    crash = next(e for e in events(got) if "unhandled error" in e["message"])
    assert crash["level"] == "error" and crash["trace"] == r.json()["error"]["ref"]
    assert "OperationalError" in crash["message"] and "test_hub.py" in crash["message"]
    assert "Lakshmi" not in json.dumps(got) and "Banjara" not in json.dumps(got)


@pytest.mark.parametrize("url", ["http://127.0.0.1:1", "http://not-https.example"])
def test_hub_down_or_misconfigured_never_stops_centra(app_client, monkeypatch, url):
    connect(monkeypatch, url)
    with app_client:
        assert app_client.get("/health").status_code == 200
    assert not hub_handlers()


def test_health_reports_database_without_its_address(app_client, monkeypatch):
    from app_platform.hub import health
    from dbhandlers import database
    assert health() == {"healthy": True, "database": True}

    class Broken:
        def connect(self):
            raise OSError("could not reach db.secret-host.supabase.co password=hunter2")

    monkeypatch.setattr(database, "get_engine", lambda: Broken())
    out = health()
    assert out["healthy"] is False and "secret-host" not in str(out) and "hunter2" not in str(out)


def test_offers_the_hub_no_commands(app_client, fake_hub, monkeypatch):
    from app_platform.hub import start_hub
    connect(monkeypatch, fake_hub[0])
    hub = start_hub("1.0.0")
    try:
        assert hub.center._commands == {}
    finally:
        hub.stop()
