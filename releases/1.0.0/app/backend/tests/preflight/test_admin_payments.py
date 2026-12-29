"""Phase 1: CENTRA approval before payment, plan payments by UPI to CENTRA, the admin panel, strikes and
suspension, disputes, and the UPI deposit fixes (required reference, owner deadline, hold text)."""
from datetime import timedelta

import pytest

from tests.conftest import approve_slug, checkout_approved, last_code, signup_business, wizard_state
from tests.preflight.test_upi import _book, _setup

ADMIN = "boss@centra.test"


@pytest.fixture()
def admin_env(app_client, monkeypatch):
    monkeypatch.setenv("ADMIN_EMAILS", f" {ADMIN.upper()} ,other@centra.test")
    monkeypatch.setenv("PLAN_PAYMENT_METHOD", "upi")
    monkeypatch.setenv("CENTRA_UPI_ID", "centra@okaxis")
    monkeypatch.setenv("CENTRA_UPI_NAME", "CENTRA Tech")
    from app_platform import config
    config.reset_settings_cache()
    return app_client


def _client(app_client):
    from fastapi.testclient import TestClient
    return TestClient(app_client.app, headers={"X-Centra": "1"})


def _owner(c, email):
    assert c.post("/api/signup/start", json={"name": "Owner", "email": email, "phone": "", "password": "Passw0rd!",
                                             "confirm": "Passw0rd!", "terms": True}).status_code == 200
    assert c.post("/api/signup/verify", json={"email": email, "code": last_code(email)}).status_code == 200


def _admin(app_client, verified=True):
    a = _client(app_client)
    _owner(a, ADMIN)                         # the admin signs up like anyone (gets an empty draft business)
    if verified:
        assert a.post("/api/admin/code/send").status_code == 200
        assert a.post("/api/admin/code/verify", json={"code": last_code(ADMIN)}).status_code == 200
    return a


def _id_of(slug):
    from dbhandlers.database import session_factory
    from dbhandlers.models import Business
    with session_factory()() as db:
        return db.query(Business).filter_by(slug=slug).one().id


def _db_business(slug):
    from dbhandlers.database import session_factory
    from dbhandlers.models import Business
    with session_factory()() as db:
        return db.query(Business).filter_by(slug=slug).one()


# ------------------------------------------------------------------ approval
def test_checkout_refused_until_approved(app_client):
    c = app_client
    _owner(c, "o1@x.com")
    st = wizard_state("appr-a")
    r = c.post("/api/signup/checkout", json={"state": st})
    assert r.status_code == 409 and r.json()["error"]["code"] == "approval_required"
    r = c.post("/api/signup/submit", json={"state": st})
    assert r.status_code == 200 and r.json()["approval"] == "pending"
    assert c.get("/api/signup/draft").json()["approval"]["state"] == "pending"
    assert c.post("/api/signup/checkout", json={"state": st}).json()["error"]["code"] == "approval_required"
    assert c.get("/api/public/businesses/appr-a").status_code == 404      # not live
    approve_slug("appr-a")
    assert c.post("/api/signup/checkout", json={"state": st}).status_code == 200


def test_changing_checked_details_after_approval_needs_approval_again(app_client):
    c = app_client
    _owner(c, "o2@x.com")
    st = wizard_state("appr-b")
    c.post("/api/signup/submit", json={"state": st})
    approve_slug("appr-b")
    st["services"]["prices"]["Manicure"] = "900"           # not a checked detail: no new review
    assert c.post("/api/signup/checkout", json={"state": st}).status_code == 200
    st["business"]["address"] = "99 Other Street"           # a checked detail
    r = c.post("/api/signup/checkout", json={"state": st})
    assert r.status_code == 409 and r.json()["error"]["code"] == "approval_required"
    assert "address" in r.json()["error"]["changed"]
    biz = _db_business("appr-b")
    assert biz.approval == "pending" and biz.address == "99 Other Street"


def test_older_live_businesses_count_as_approved():
    from dbhandlers.models import Business
    from services.admin.approval import is_approved
    assert is_approved(Business(approval="", status="active"))
    assert is_approved(Business(approval="", status="suspended"))
    assert not is_approved(Business(approval="", status="draft"))
    assert not is_approved(Business(approval="pending", status="draft"))
    assert not is_approved(Business(approval="rejected", status="draft"))


# ------------------------------------------------------------------ admin access
def test_admin_panel_is_hidden_from_everyone_else(admin_env):
    c = admin_env
    assert c.get("/api/admin/me").status_code == 404                     # signed out
    _owner(c, "o3@x.com")
    assert c.get("/api/admin/me").status_code == 404                     # an owner
    assert c.get("/api/admin/overview").status_code == 404
    assert c.post("/api/admin/code/send").status_code == 404
    a = _admin(admin_env, verified=False)
    assert a.get("/api/admin/me").json()["verified"] is False
    r = a.get("/api/admin/overview")
    assert r.status_code == 401 and r.json()["error"]["code"] == "admin_code_required"
    assert a.post("/api/admin/code/verify", json={"code": "000000"}).status_code in (400, 401)
    assert a.post("/api/admin/code/send").status_code == 200
    assert a.post("/api/admin/code/verify", json={"code": last_code(ADMIN)}).status_code == 200
    assert a.get("/api/admin/overview").status_code == 200
    assert a.get("/api/auth/session").json()["redirect"] == "/admin"


def test_full_flow_approve_then_pay_by_upi(admin_env):
    owner = admin_env
    _owner(owner, "o4@x.com")
    st = wizard_state("upi-plan")
    assert owner.post("/api/signup/submit", json={"state": st}).status_code == 200
    admin = _admin(admin_env)
    rows = admin.get("/api/admin/businesses?filter=pending").json()["businesses"]
    assert [b["name"] for b in rows] == ["Test Salon"]                   # the admin's own draft is not listed
    assert admin.get("/api/admin/overview").json()["pendingApprovals"] == 1
    bid = rows[0]["id"]
    assert admin.post(f"/api/admin/businesses/{bid}/reject", json={"note": ""}).status_code == 400
    assert admin.post(f"/api/admin/businesses/{bid}/approve").status_code == 200
    assert admin.post(f"/api/admin/businesses/{bid}/approve").status_code == 400   # not pending any more

    order = owner.post("/api/signup/checkout", json={"state": st}).json()["order"]
    assert order["method"] == "upi" and order["upi_id"] == "centra@okaxis" and order["amount"] == 47900
    assert order["upi_link"].startswith("upi://pay?pa=centra@okaxis") and order["qr"].startswith("data:image")
    r = owner.post("/api/payments/upi-claim", json={"order_id": order["order_id"], "ref": "12345"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_upi_ref"
    r = owner.post("/api/payments/upi-claim", json={"order_id": order["order_id"], "ref": "4123 4567 8901"})
    assert r.status_code == 200 and r.json()["pending"] is True
    assert owner.get("/api/signup/draft").json()["plan_payment_checking"] is True
    r = owner.post("/api/signup/checkout", json={"state": st})
    assert r.status_code == 409 and r.json()["error"]["code"] == "plan_payment_checking"
    assert owner.get("/api/public/businesses/upi-plan").status_code == 404     # not live until confirmed

    pays = admin.get("/api/admin/plan-payments").json()["toCheck"]
    assert len(pays) == 1 and pays[0]["ref"] == "412345678901" and pays[0]["amount"] == 479
    assert admin.post(f"/api/admin/plan-payments/{pays[0]['id']}/received").status_code == 200
    assert admin.post(f"/api/admin/plan-payments/{pays[0]['id']}/received").status_code == 400  # only once
    assert owner.get("/api/public/businesses/upi-plan").status_code == 200     # live
    assert _db_business("upi-plan").plan_active_until is not None
    actions = [a["action"] for a in admin.get("/api/admin/actions").json()["actions"]]
    assert actions[:3] == ["plan_received", "approve", "sign_in"]


def test_plan_not_received_and_reference_reuse(admin_env):
    owner = admin_env
    _owner(owner, "o5@x.com")
    st = wizard_state("upi-nr")
    owner.post("/api/signup/submit", json={"state": st})
    approve_slug("upi-nr")
    order = owner.post("/api/signup/checkout", json={"state": st}).json()["order"]
    assert owner.post("/api/payments/upi-claim", json={"order_id": order["order_id"], "ref": "111122223333"}).status_code == 200
    admin = _admin(admin_env)
    pid = admin.get("/api/admin/plan-payments").json()["toCheck"][0]["id"]
    assert admin.post(f"/api/admin/plan-payments/{pid}/not-received", json={"note": "not in bank"}).status_code == 200
    assert owner.get("/api/public/businesses/upi-nr").status_code == 404
    assert admin.get("/api/admin/plan-payments").json()["recent"][0]["status"] == "failed"
    order2 = owner.post("/api/signup/checkout", json={"state": st}).json()["order"]     # can pay again
    assert order2["order_id"] != order["order_id"]

    other = _client(admin_env)
    _owner(other, "o6@x.com")
    st2 = wizard_state("upi-other")
    other.post("/api/signup/submit", json={"state": st2})
    approve_slug("upi-other")
    o3 = other.post("/api/signup/checkout", json={"state": st2}).json()["order"]
    assert other.post("/api/payments/upi-claim", json={"order_id": o3["order_id"], "ref": "555566667777"}).status_code == 200
    r = owner.post("/api/payments/upi-claim", json={"order_id": order2["order_id"], "ref": "555566667777"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "upi_ref_used"
    r = owner.post("/api/payments/upi-claim", json={"order_id": o3["order_id"], "ref": "999988887777"})
    assert r.status_code == 404                                           # someone else's payment


def test_upi_plan_needs_centra_upi_id(admin_env, monkeypatch):
    monkeypatch.setenv("CENTRA_UPI_ID", "")
    from app_platform import config
    config.reset_settings_cache()
    c = admin_env
    _owner(c, "o7@x.com")
    r = checkout_approved(c, wizard_state("upi-unset"))
    assert r.status_code == 503 and r.json()["error"]["code"] == "plan_upi_unset"


# ------------------------------------------------------------------ strikes and suspension
def test_strikes_and_suspension(admin_env, monkeypatch):
    monkeypatch.setenv("PLAN_PAYMENT_METHOD", "razorpay")      # mock gateway, so the business goes live at once
    from app_platform import config
    config.reset_settings_cache()
    c = admin_env
    signup_business(c, "o8@x.com", "susp-shop")
    admin = _admin(admin_env)
    bid = _id_of("susp-shop")
    assert admin.post(f"/api/admin/businesses/{bid}/strike", json={"delta": -1}).status_code == 400
    assert admin.post(f"/api/admin/businesses/{bid}/strike", json={"delta": 1, "note": "late refund"}).json()["strikes"] == 1
    assert admin.post(f"/api/admin/businesses/{bid}/suspend", json={"note": "refund not paid"}).status_code == 200
    assert c.get("/api/public/businesses/susp-shop").status_code == 404
    assert c.get("/api/dashboard/state").status_code == 200                 # the owner still has the dashboard
    assert admin.post(f"/api/admin/businesses/{bid}/suspend", json={}).status_code == 400
    assert admin.post(f"/api/admin/businesses/{bid}/unsuspend", json={}).status_code == 200
    assert c.get("/api/public/businesses/susp-shop").status_code == 200
    detail = admin.get(f"/api/admin/businesses/{bid}").json()
    assert detail["strikes"] == 1 and [a["action"] for a in detail["actions"]] == ["unsuspend", "suspend", "strike_add"]


# ------------------------------------------------------------------ disputes
def test_disputes_from_customer_and_business(admin_env, monkeypatch):
    monkeypatch.setenv("PLAN_PAYMENT_METHOD", "razorpay")
    from app_platform import config
    config.reset_settings_cache()
    c = admin_env
    sid, d, times = _setup(c, "o9@x.com", "disp-shop")
    data = _book(c, "disp-shop", sid, d, times[0])
    cust = _client(admin_env)
    r = cust.post("/api/public/manage/dispute", json={"token": data["token"], "reason": "short"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "reason_short"
    r = cust.post("/api/public/manage/dispute", json={"token": data["token"], "reason": "I paid but the shop says no"})
    assert r.status_code == 200 and "48 hours" in r.json()["message"]
    r = cust.post("/api/public/manage/dispute", json={"token": data["token"], "reason": "Second complaint here"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "dispute_open"
    assert cust.post("/api/public/manage/dispute", json={"token": "nope", "reason": "x" * 20}).status_code == 404

    admin = _admin(admin_env)
    open_ = admin.get("/api/admin/disputes?status=open").json()["disputes"]
    assert len(open_) == 1 and open_[0]["raisedBy"] == "customer" and open_[0]["booking"]["code"] == data["booking"]["code"]
    did = open_[0]["id"]
    assert admin.post(f"/api/admin/disputes/{did}/resolve", json={"decision": ""}).status_code == 400
    assert admin.post(f"/api/admin/disputes/{did}/resolve", json={"decision": "Shop showed the UPI app: not paid."}).status_code == 200
    assert admin.get("/api/admin/disputes?status=open").json()["disputes"] == []

    bk = [a for a in c.get("/api/dashboard/state").json()["appointments"] if a["code"] == data["booking"]["code"]][0]
    r = c.post(f"/api/dashboard/appointments/{bk['id']}/dispute", json={"reason": "Customer never paid the deposit"})
    assert r.status_code == 200
    assert admin.get("/api/admin/disputes?status=open").json()["disputes"][0]["raisedBy"] == "business"
    assert c.post("/api/dashboard/appointments/999999/dispute", json={"reason": "not my booking at all"}).status_code == 404


# ------------------------------------------------------------------ UPI deposit fixes
def test_service_upi_claim_needs_a_reference(app_client):
    c = app_client
    sid, d, times = _setup(c, "o10@x.com", "ref-shop")
    data = _book(c, "ref-shop", sid, d, times[0])
    r = c.post("/api/public/manage/claim-payment", json={"token": data["token"], "ref": ""})
    assert r.status_code == 400 and r.json()["error"]["code"] == "upi_ref_required"
    r = c.post("/api/public/manage/claim-payment", json={"token": data["token"], "ref": "412345678901"})
    assert r.status_code == 200


def test_owner_deadline_reminds_then_opens_a_dispute(app_client):
    from dbhandlers.database import session_factory, utcnow
    from dbhandlers.models import Booking, Dispute, Notification
    from services.admin.disputes import sweep_upi_claims
    c = app_client
    sid, d, times = _setup(c, "o11@x.com", "late-owner")
    data = _book(c, "late-owner", sid, d, times[0])
    assert c.post("/api/public/manage/claim-payment", json={"token": data["token"], "ref": "412345678901"}).status_code == 200
    now = utcnow()
    with session_factory()() as db:
        assert sweep_upi_claims(db, now + timedelta(hours=1)) == 0                     # too early: nothing
        assert sweep_upi_claims(db, now + timedelta(hours=7)) == 0                     # half-way: reminder
        assert db.query(Notification).filter_by(title="Reminder: deposit to check").count() == 1
        assert sweep_upi_claims(db, now + timedelta(hours=8)) == 0                     # no second reminder
        assert db.query(Notification).filter_by(title="Reminder: deposit to check").count() == 1
        assert sweep_upi_claims(db, now + timedelta(hours=13)) == 1                    # deadline: dispute
        assert sweep_upi_claims(db, now + timedelta(hours=14)) == 0                    # only one
        dis = db.query(Dispute).one()
        assert dis.raised_by == "system" and "412345678901" in dis.reason
        b = db.query(Booking).filter_by(code=data["booking"]["code"]).one()
        assert b.status == "awaiting_payment" and b.deposit_status == "claimed"       # the owner still decides


def test_hold_text_follows_the_setting(app_client, monkeypatch):
    monkeypatch.setenv("BOOKING_HOLD_MINUTES", "25")
    from app_platform import config
    config.reset_settings_cache()
    from dbhandlers.database import session_factory, utcnow
    from dbhandlers.models import Booking
    c = app_client
    sid, d, times = _setup(c, "o12@x.com", "hold-shop")
    data = _book(c, "hold-shop", sid, d, times[0])
    with session_factory()() as db:
        b = db.query(Booking).filter_by(code=data["booking"]["code"]).one()
        b.hold_expires_at = utcnow() - timedelta(minutes=1)
        db.commit()
    r = c.post("/api/public/manage/claim-payment", json={"token": data["token"], "ref": "412345678901"})
    assert r.status_code == 410 and "25-minute hold" in r.json()["error"]["message"]
    from services.mcp.server import INSTRUCTIONS
    assert "{HOLD} minutes" in INSTRUCTIONS and "10 minutes" not in INSTRUCTIONS.split("C. Products")[0]
