"""Traceable logs: a request id on every line and every error, JSON lines in production, personal data masked."""
import json
import logging

from fastapi.testclient import TestClient


def test_error_responses_carry_the_request_id(app_client):
    r = app_client.post("/api/auth/signin", json={"email": "nobody@x.com", "password": "x"})
    assert r.status_code >= 400
    ref = r.json()["error"]["ref"]
    assert len(ref) == 8 and r.headers["X-Request-Id"] == ref
    r = app_client.post("/api/public/businesses/x/bookings", json={})            # validation error
    assert r.json()["error"]["ref"] == r.headers["X-Request-Id"]


def test_crash_is_logged_with_trace_and_ref(app_client, caplog):
    app = app_client.app

    async def boom():
        raise RuntimeError("kaboom for asha@gmail.com")
    app.add_api_route("/api/test-crash", boom, methods=["POST"])
    c = TestClient(app, headers={"X-Centra": "1"}, raise_server_exceptions=False)
    with caplog.at_level(logging.INFO, logger="centra"):
        r = c.post("/api/test-crash")
    assert r.status_code == 500
    ref = r.json()["error"]["ref"]
    assert ref in r.json()["error"]["message"] and r.headers["X-Request-Id"] == ref
    crash = [rec for rec in caplog.records if getattr(rec, "event", "") == "app.crash"]
    assert crash and crash[0].request_id == ref and crash[0].exc_info


def test_json_lines_mask_personal_data():
    from app_platform.logger import JsonFormatter, _ContextFilter, request_id_var
    rec = logging.LogRecord("centra.test", logging.INFO, __file__, 1,
                            "sent to %s phone %s otp=123456", ("asha@gmail.com", "+91 98765 43210"), None)
    rec.event, rec.business_id = "otp.sent", 7
    token = request_id_var.set("abcd1234")
    try:
        _ContextFilter().filter(rec)
    finally:
        request_id_var.reset(token)
    line = json.loads(JsonFormatter().format(rec))
    assert line["request_id"] == "abcd1234" and line["event"] == "otp.sent" and line["business_id"] == 7
    assert line["msg"] == "sent to a***@gmail.com phone ***210 otp=******"


def test_query_strings_never_reach_the_logs(app_client, caplog):
    with caplog.at_level(logging.INFO, logger="centra"):
        app_client.get("/api/public/manage?token=SUPERSECRETTOKEN123")
    assert caplog.records and not any("SUPERSECRETTOKEN123" in r.getMessage() for r in caplog.records)
