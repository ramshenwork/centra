"""Ratings after a visit: customer phone verification, the private link, the daily jobs and the public scores."""
import re
from datetime import datetime, timedelta

from tests.conftest import future_date, signup_business
from tests.conftest import test_phone as phone_for


def _wa_code(phone):
    import services.auth.whatsapp_sender as ws
    for m in reversed(ws.DEV_SENT):
        if m["to"] == phone and "code" in m:
            return m["code"]
    raise AssertionError(f"no WhatsApp code sent to {phone}")


def _book(c, slug, phone="9876543210", email="cust@y.com", days=3):
    biz = c.get(f"/api/public/businesses/{slug}").json()
    sid = biz["services"][0]["id"]
    d = future_date(days).isoformat()
    t = c.get(f"/api/public/businesses/{slug}/availability?date={d}&services={sid}").json()["slots"][0]["time"]
    r = c.post(f"/api/public/businesses/{slug}/bookings", json={"services": [sid], "staff": "any", "date": d, "time": t,
                                                                "name": "Cust", "email": email, "phone": phone})
    assert r.status_code == 200, r.text
    return r.json()


def _verify(c, data, phone="+919876543210"):
    r = c.post("/api/public/manage/phone/send", json={"token": data["token"]})
    assert r.status_code == 200, r.text
    r = c.post("/api/public/manage/phone/verify", json={"token": data["token"], "code": _wa_code(phone)})
    assert r.status_code == 200, r.text
    assert r.json()["review"]["verified"] is True


def _booking(code):
    from dbhandlers.database import session_factory
    from dbhandlers.models import Booking
    with session_factory()() as db:
        return db.query(Booking).filter(Booking.code == code).one()


def _run_invites(now):
    from dbhandlers.database import session_factory
    from services.reviews.service import send_review_invites
    with session_factory()() as db:
        return send_review_invites(db, now)


def _emailed_token(email):
    import services.auth.email_sender as es
    for m in reversed(es.DEV_SENT):
        if m["to"] == email and "review?t=" in m["body"]:
            return re.search(r"review\?t=([\w-]+)", m["body"]).group(1)
    raise AssertionError(f"no rating link emailed to {email}")


def _set(code, **values):
    from dbhandlers.database import session_factory
    from dbhandlers.models import Booking
    with session_factory()() as db:
        b = db.query(Booking).filter(Booking.code == code).one()
        for k, v in values.items():
            setattr(b, k, v)
        db.commit()


FULL = {"onTime": 5, "valued": 4, "honoured": 5, "again": 4}


def test_verified_visit_gets_one_private_link_and_scores_show(app_client):
    c = app_client
    signup_business(c, "r1@x.com", "rate-one")
    data = _book(c, "rate-one")
    assert data["booking"]["review"] == {"eligible": True, "verified": False, "available": True}
    _verify(c, data)
    b = _booking(data["booking"]["code"])
    assert b.verified_phone == "+919876543210"
    # Not before the visit has ended.
    assert _run_invites(b.end_at - timedelta(minutes=1))["sent"] == 0
    res = _run_invites(b.end_at + timedelta(hours=1))
    assert res["sent"] == 1
    assert _run_invites(b.end_at + timedelta(hours=2))["sent"] == 0  # never twice
    token = _emailed_token("cust@y.com")
    import services.auth.whatsapp_sender as ws
    assert any(m.get("review_token") == token for m in ws.DEV_SENT)  # same link prepared for WhatsApp
    page = c.get(f"/api/public/review?t={token}").json()
    assert page["business"] == "Test Salon" and "customer" not in page
    r = c.post("/api/public/review", json={"t": token, **FULL, "ease": 5, "suggestion": "Add reminders"})
    assert r.status_code == 200, r.text
    again = c.post("/api/public/review", json={"t": token, **FULL})
    assert again.status_code == 410 and again.json()["error"]["code"] == "review_used"
    ratings = c.get("/api/public/businesses/rate-one").json()["ratings"]
    assert ratings["count"] == 1 and ratings["onTime"] == 5.0 and ratings["overall"] == 4.5
    assert c.get("/api/dashboard/state").json()["ratings"]["count"] == 1
    # The review row holds no booking or customer link.
    from dbhandlers.models import CentraFeedback, Review
    assert {col.name for col in Review.__table__.columns} == {
        "id", "business_id", "on_time", "time_valued", "honoured", "book_again", "created_at"}
    assert "booking_id" not in {col.name for col in CentraFeedback.__table__.columns}


def test_only_eligible_bookings_are_invited(app_client):
    c = app_client
    signup_business(c, "r2@x.com", "rate-two")
    plain = _book(c, "rate-two", phone="9000000001", email="a@y.com")                       # never verified
    cancelled = _book(c, "rate-two", phone="9876543210", email="b@y.com", days=4)
    _verify(c, cancelled)
    assert c.post("/api/public/manage/cancel", json={"token": cancelled["token"]}).status_code == 200
    manual = _book(c, "rate-two", phone="9876543211", email="m@y.com", days=5)
    _verify(c, manual, phone="+919876543211")
    _set(manual["booking"]["code"], source="manual")                                         # entered by the owner
    owner = _book(c, "rate-two", phone=phone_for("rate-two"), email="o@y.com", days=6)
    _verify(c, owner, phone="+91" + "".join(ch for ch in phone_for("rate-two") if ch.isdigit())[-10:])
    latest = max(_booking(x["booking"]["code"]).end_at for x in (plain, cancelled, manual, owner))
    res = _run_invites(latest + timedelta(hours=1))
    assert res["sent"] == 0
    assert res["skipped"] == 1  # the owner's own number
    import services.auth.email_sender as es
    assert not any("review?t=" in m["body"] for m in es.DEV_SENT)


def test_verification_is_refused_for_closed_or_owner_bookings(app_client):
    c = app_client
    signup_business(c, "r3@x.com", "rate-three")
    data = _book(c, "rate-three")
    assert c.post("/api/public/manage/cancel", json={"token": data["token"]}).status_code == 200
    r = c.post("/api/public/manage/phone/send", json={"token": data["token"]})
    assert r.status_code == 400 and r.json()["error"]["code"] == "booking_closed"
    data2 = _book(c, "rate-three", email="z@y.com", days=4)
    _set(data2["booking"]["code"], source="manual")
    r = c.post("/api/public/manage/phone/send", json={"token": data2["token"]})
    assert r.status_code == 400 and r.json()["error"]["code"] == "not_rateable"


def _link(c, slug):
    signup_business(c, f"{slug}@x.com", slug)
    data = _book(c, slug)
    _verify(c, data)
    b = _booking(data["booking"]["code"])
    assert _run_invites(b.end_at + timedelta(hours=1))["sent"] == 1
    return _emailed_token("cust@y.com"), b


def test_answers_are_validated(app_client):
    c = app_client
    token, _ = _link(c, "rate-four")
    partial = c.post("/api/public/review", json={"t": token, "onTime": 5})
    assert partial.status_code == 400 and partial.json()["error"]["code"] == "incomplete"
    bad = c.post("/api/public/review", json={"t": token, **FULL, "again": 6})
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "bad_stars"
    empty = c.post("/api/public/review", json={"t": token})
    assert empty.status_code == 400 and empty.json()["error"]["code"] == "empty_review"
    assert c.get("/api/public/review?t=nope").status_code == 404
    # CENTRA-only feedback is fine and does not create a business rating.
    assert c.post("/api/public/review", json={"t": token, "ease": 3}).status_code == 200
    assert c.get("/api/public/businesses/rate-four").json()["ratings"] == {"count": 0}


def test_link_expires_after_7_days(app_client, monkeypatch):
    c = app_client
    token, b = _link(c, "rate-five")
    import services.reviews.router as rr
    monkeypatch.setattr(rr, "utcnow", lambda: b.end_at + timedelta(days=8))
    r = c.get(f"/api/public/review?t={token}")
    assert r.status_code == 410 and r.json()["error"]["code"] == "review_expired"


def test_feedback_digest_deletes_texts_only_after_sending(app_client, monkeypatch):
    c = app_client
    token, _ = _link(c, "rate-six")
    assert c.post("/api/public/review", json={"t": token, "ease": 4, "suggestion": "Show prices in the reminder"}).status_code == 200
    from dbhandlers.database import session_factory, utcnow
    from dbhandlers.models import CentraFeedback
    from services.reviews import service
    # Email fails -> everything is kept for tomorrow.
    monkeypatch.setattr(service, "send_email", lambda *a, **k: False)
    with session_factory()() as db:
        assert service.send_feedback_digest(db, utcnow()) == {"new": 1, "emailed": False}
        assert db.query(CentraFeedback).one().suggestion == "Show prices in the reminder"
    monkeypatch.undo()
    import services.auth.email_sender as es
    with session_factory()() as db:
        assert service.send_feedback_digest(db, utcnow())["emailed"] is True
        row = db.query(CentraFeedback).one()
        assert row.suggestion == "" and row.ease_stars == 4 and row.emailed_at is not None
        assert service.send_feedback_digest(db, utcnow()) == {"new": 0, "emailed": False}
    digest = [m for m in es.DEV_SENT if m["subject"].startswith("CENTRA feedback digest")][-1]
    assert "Show prices in the reminder" in digest["body"] and "4.0 / 5" in digest["body"]


def test_scheduler_runs_each_job_once_a_day_after_10_ist(app_client):
    from dbhandlers.database import session_factory
    from dbhandlers.models import JobRun
    from services.jobs import scheduler
    morning = datetime(2027, 1, 5, 3, 0)     # 08:30 India time
    later = datetime(2027, 1, 5, 5, 0)       # 10:30 India time
    assert scheduler.run_due_jobs(morning) == {"review_invites": "not due", "feedback_digest": "not due",
                                               "deposit_settlement": "not due", "pickup_payout_digest": "not due"}
    first = scheduler.run_due_jobs(later)
    assert isinstance(first["review_invites"], dict) and isinstance(first["feedback_digest"], dict)
    assert first["deposit_settlement"] == "retried=0 kept=0"
    assert first["pickup_payout_digest"] == "stuck=0"
    assert scheduler.run_due_jobs(later + timedelta(hours=3)) == {"review_invites": "done", "feedback_digest": "done",
                                                                  "deposit_settlement": "done",
                                                                  "pickup_payout_digest": "done"}
    with session_factory()() as db:
        assert sorted((r.name, r.outcome) for r in db.query(JobRun).all()) == [("deposit_settlement", "ok"),
                                                                              ("feedback_digest", "ok"),
                                                                              ("pickup_payout_digest", "ok"),
                                                                              ("review_invites", "ok")]
    # Next India day runs again.
    assert isinstance(scheduler.run_due_jobs(later + timedelta(days=1))["review_invites"], dict)


def test_failed_job_is_retried_after_an_hour(app_client, monkeypatch):
    from services.jobs import scheduler

    def boom(db, now):
        raise RuntimeError("database down")
    monkeypatch.setattr(scheduler, "JOBS", (("review_invites", boom),))
    t = datetime(2027, 2, 1, 5, 0)
    assert scheduler.run_due_jobs(t) == {"review_invites": "failed"}
    assert scheduler.run_due_jobs(t + timedelta(minutes=10)) == {"review_invites": "done"}
    monkeypatch.setattr(scheduler, "JOBS", (("review_invites", lambda db, now: {"ok": 1}),))
    assert scheduler.run_due_jobs(t + timedelta(hours=2)) == {"review_invites": {"ok": 1}}
