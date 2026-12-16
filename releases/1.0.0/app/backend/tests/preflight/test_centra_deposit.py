"""CENTRA 10% deposit: paid to CENTRA by Razorpay (mock here), held for the business, released by the
check-in PIN, refunded / kept by the cancel and no-show rules."""
from datetime import timedelta

import pytest

from tests.conftest import future_date, signup_business


@pytest.fixture()
def calls(app_client, monkeypatch):
    """Switch the CENTRA deposit on and record every Razorpay money call (mock mode returns fake ids)."""
    from app_platform import config
    from services.payments import gateway
    monkeypatch.setenv("CENTRA_DEPOSIT_ENABLED", "true")
    config.reset_settings_cache()
    log = []
    for name in ("create_held_transfer", "release_transfer", "reverse_transfer", "refund", "move_transfer_hold"):
        real = getattr(gateway, name)

        def spy(*a, _real=real, _name=name, **kw):
            log.append((_name, a, kw))
            return _real(*a, **kw)
        monkeypatch.setattr(gateway, name, spy)
    return log


def _link(slug, account="acc_TEST123"):
    from dbhandlers.database import session_factory
    from dbhandlers.models import Business
    with session_factory()() as db:
        db.query(Business).filter_by(slug=slug).one().linked_account_id = account
        db.commit()


def _setup(c, email, slug, link=True):
    signup_business(c, email, slug)
    if link:
        _link(slug)
    biz = c.get(f"/api/public/businesses/{slug}").json()
    sid = biz["services"][0]["id"]               # Hair Trimming ₹500
    d = future_date(5).isoformat()
    times = [s["time"] for s in c.get(f"/api/public/businesses/{slug}/availability?date={d}&services={sid}").json()["slots"]]
    return biz, sid, d, times


def _book(c, slug, sid, d, t):
    r = c.post(f"/api/public/businesses/{slug}/bookings", json={
        "services": [sid], "staff": "any", "date": d, "time": t, "name": "Cust", "email": "cust@y.com",
        "phone": "9876543210"})
    assert r.status_code == 200, r.text
    return r.json()


def _pay(c, data):
    r = c.post("/api/payments/mock-pay", json={"order_id": data["payment"]["order_id"]})
    assert r.status_code == 200, r.text
    return c.get(f"/api/public/manage?token={data['token']}").json()["booking"]


def _db_booking(code):
    from dbhandlers.database import session_factory
    from dbhandlers.models import Booking, Payment
    with session_factory()() as db:
        b = db.query(Booking).filter_by(code=code).one()
        p = db.query(Payment).filter_by(booking_id=b.id, kind="deposit").order_by(Payment.id.desc()).first()
        db.expunge_all()
        return b, p


def _row(c, code):
    return [a for a in c.get("/api/dashboard/state").json()["appointments"] if a["code"] == code][0]


def test_switch_off_means_no_centra_deposit(app_client):
    c = app_client
    biz, sid, d, times = _setup(c, "off@x.com", "cd-off")       # linked, but CENTRA_DEPOSIT_ENABLED is off
    assert biz["depositMode"] == "" and not biz["depositEnabled"]
    data = _book(c, "cd-off", sid, d, times[0])
    assert data["payment"] is None and data["booking"]["status"] == "confirmed"
    assert data["booking"]["deposit_mode"] == "" and data["booking"]["checkin_pin"] is None


def test_unlinked_business_books_without_prepayment(calls, app_client):
    c = app_client
    biz, sid, d, times = _setup(c, "nolink@x.com", "cd-nolink", link=False)
    assert biz["depositMode"] == ""
    data = _book(c, "cd-nolink", sid, d, times[0])
    assert data["payment"] is None and data["booking"]["status"] == "confirmed"


def test_pay_holds_share_minus_fee_and_pin_releases_it(calls, app_client):
    from services.payments import gateway
    c = app_client
    biz, sid, d, times = _setup(c, "pay@x.com", "cd-pay")
    assert biz["depositMode"] == "centra" and biz["depositPercent"] == 10
    assert "No refund if you cancel later" in biz["terms"]
    data = _book(c, "cd-pay", sid, d, times[0])
    pay = data["payment"]
    assert pay["method"] == "razorpay" and pay["amount"] == 5000 and pay["rest_inr"] == 450.0 and pay["mock"]
    assert data["booking"]["status"] == "awaiting_payment"
    # Retrying the payment re-uses the same order.
    again = c.post("/api/public/bookings/pay", json={"token": data["token"]}).json()["payment"]
    assert again["order_id"] == pay["order_id"]
    view = _pay(c, data)
    assert view["status"] == "confirmed" and view["deposit_status"] == "paid"
    pin = view["checkin_pin"]
    assert pin and len(pin) == 4 and pin.isdigit()
    b, p = _db_booking(view["code"])
    fee = gateway.mock_fee(5000)
    assert p.fee_paise == fee and p.settlement == "held" and p.transfer_id.startswith("trf_mock_")
    name, args, _ = [x for x in calls if x[0] == "create_held_transfer"][0]
    assert args[1] == "acc_TEST123" and args[2] == 5000 - fee      # business gets deposit minus Razorpay's fee
    # PIN is emailed to the customer, never shown to the owner.
    import services.auth.email_sender as es
    assert any(pin in m["body"] for m in es.DEV_SENT if m["to"] == "cust@y.com")
    row = _row(c, view["code"])
    assert pin not in str(row) and row["depositMode"] == "centra" and not row["checkedIn"]
    # Check-in on the appointment day releases the hold.
    from dbhandlers.database import session_factory
    from dbhandlers.models import Booking
    from services.payments import centra_deposit
    with session_factory()() as db:
        bk = db.query(Booking).filter_by(code=view["code"]).one()
        biz_row = db.get(__import__("dbhandlers.models", fromlist=["Business"]).Business, bk.business_id)
        res = centra_deposit.check_in(db, biz_row, bk, pin, bk.start_at)
        db.commit()
    assert res == {"checked_in": True, "already": False, "settlement": "released"}
    assert [x[0] for x in calls].count("release_transfer") == 1
    b, p = _db_booking(view["code"])
    assert p.settlement == "released" and b.checked_in_at is not None
    # A checked-in booking can't be cancelled (the money has gone to the business).
    r = c.post("/api/public/manage/cancel", json={"token": data["token"]})
    assert r.status_code == 400


def test_wrong_pin_counts_and_locks_after_five(calls, app_client):
    c = app_client
    biz, sid, d, times = _setup(c, "pin@x.com", "cd-pin")
    data = _book(c, "cd-pin", sid, d, times[0])
    view = _pay(c, data)
    bid = _row(c, view["code"])["id"]
    # Too early: check-in opens on the appointment day.
    r = c.post(f"/api/dashboard/appointments/{bid}/check-in", json={"pin": view["checkin_pin"]})
    assert r.status_code == 400 and r.json()["error"]["code"] == "too_early"
    from dbhandlers.database import session_factory
    from dbhandlers.models import Booking, Business
    from services.payments import centra_deposit
    from app_platform.errors import AppError
    wrong = "0000" if view["checkin_pin"] != "0000" else "1111"
    with session_factory()() as db:
        bk = db.query(Booking).filter_by(code=view["code"]).one()
        bz = db.get(Business, bk.business_id)
        codes = []
        for _ in range(6):
            try:
                centra_deposit.check_in(db, bz, bk, wrong, bk.start_at)
            except AppError as e:
                codes.append(e.code)
            db.commit()
        assert codes == ["pin_wrong"] * 4 + ["pin_locked", "pin_locked"]
        with pytest.raises(AppError):                       # even the right PIN is refused once locked
            centra_deposit.check_in(db, bz, bk, view["checkin_pin"], bk.start_at)
    assert _row(c, view["code"])["pinLocked"] is True
    assert "release_transfer" not in [x[0] for x in calls]


@pytest.mark.parametrize("minutes,outcome", [(16, "refund"), (15, "refund"), (14, "keep")])
def test_customer_cancel_15_minute_edge(calls, app_client, minutes, outcome):
    c = app_client
    slug = f"cd-edge{minutes}"
    biz, sid, d, times = _setup(c, f"e{minutes}@x.com", slug)
    data = _book(c, slug, sid, d, times[0])
    view = _pay(c, data)
    from dbhandlers.database import session_factory
    from dbhandlers.models import Booking, Business
    from services.booking import engine
    with session_factory()() as db:
        bk = db.query(Booking).filter_by(code=view["code"]).one()
        res = engine.cancel_booking(db, db.get(Business, bk.business_id), bk, "customer",
                                    bk.start_at - timedelta(minutes=minutes))
        db.commit()
    b, p = _db_booking(view["code"])
    names = [x[0] for x in calls]
    if outcome == "refund":
        assert res["refunded"] and b.status == "refunded" and p.settlement == "refunded" and p.status == "refunded"
        refund = [x for x in calls if x[0] == "refund"][0]
        assert refund[1][1] == 5000 and refund[2]["reverse_transfers"] is True     # full amount, transfer reversed
        assert "reverse_transfer" not in names
    else:
        assert res["forfeited"] and b.status == "deposit_forfeited" and p.settlement == "kept_by_centra"
        assert "refund" not in names and names.count("reverse_transfer") == 1


def test_business_cancel_always_refunds(calls, app_client):
    c = app_client
    biz, sid, d, times = _setup(c, "own@x.com", "cd-own")
    data = _book(c, "cd-own", sid, d, times[0])
    view = _pay(c, data)
    bid = _row(c, view["code"])["id"]
    r = c.post(f"/api/dashboard/appointments/{bid}/status", json={"status": "cancelled"})
    assert r.status_code == 200, r.text
    b, p = _db_booking(view["code"])
    assert b.status == "refunded" and p.settlement == "refunded"
    # The money is no longer in play: the owner can't change it again.
    r = c.post(f"/api/dashboard/appointments/{bid}/status", json={"status": "confirmed"})
    assert r.status_code == 400


def test_sweep_keeps_deposit_when_nobody_checked_in(calls, app_client):
    c = app_client
    biz, sid, d, times = _setup(c, "sw@x.com", "cd-sweep")
    data = _book(c, "cd-sweep", sid, d, times[0])
    view = _pay(c, data)
    b, _ = _db_booking(view["code"])
    from dbhandlers.database import session_factory
    from services.payments import centra_deposit
    with session_factory()() as db:
        assert centra_deposit.sweep(db, b.end_at + timedelta(hours=11)) == "retried=0 kept=0"   # still in grace
        assert centra_deposit.sweep(db, b.end_at + timedelta(hours=12)) == "retried=0 kept=1"
        assert centra_deposit.sweep(db, b.end_at + timedelta(hours=13)) == "retried=0 kept=0"   # only once
    b, p = _db_booking(view["code"])
    assert b.status == "deposit_forfeited" and b.deposit_status == "forfeited" and p.settlement == "kept_by_centra"
    assert [x[0] for x in calls].count("reverse_transfer") == 1


def test_razorpay_down_parks_transfer_and_job_retries(calls, app_client, monkeypatch):
    from services.payments import gateway
    c = app_client
    biz, sid, d, times = _setup(c, "down@x.com", "cd-down")
    data = _book(c, "cd-down", sid, d, times[0])

    def down(*a, **kw):
        raise gateway.GatewayError()
    monkeypatch.setattr(gateway, "create_held_transfer", down)
    view = _pay(c, data)
    assert view["status"] == "confirmed"                       # the booking stands; only the transfer waits
    _, p = _db_booking(view["code"])
    assert p.settlement == "transfer_pending" and not p.transfer_id
    monkeypatch.setattr(gateway, "create_held_transfer", lambda *a, **kw: "trf_retry1")
    from dbhandlers.database import session_factory, utcnow
    from services.payments import centra_deposit
    with session_factory()() as db:
        assert centra_deposit.sweep(db, utcnow()) == "retried=1 kept=0"
    _, p = _db_booking(view["code"])
    assert p.settlement == "held" and p.transfer_id == "trf_retry1"


def test_duplicate_webhook_and_payment_after_cancel(calls, app_client):
    from services.payments.service import handle_webhook
    from dbhandlers.database import session_factory, utcnow
    c = app_client
    biz, sid, d, times = _setup(c, "wh@x.com", "cd-wh")
    data = _book(c, "cd-wh", sid, d, times[0])
    order = data["payment"]["order_id"]
    # The customer cancels while the payment is still in flight ...
    assert c.post("/api/public/manage/cancel", json={"token": data["token"]}).status_code == 200
    event = {"event": "payment.captured", "payload": {"payment": {"entity": {"id": "pay_LATE1", "order_id": order}}}}
    with session_factory()() as db:
        handle_webhook(db, event, "evt_1", utcnow())
        db.commit()
        assert handle_webhook(db, event, "evt_1", utcnow()) == {"ok": True, "duplicate": True}
        db.commit()
    # ... so the late payment is refunded in full, once.
    _, p = _db_booking(data["booking"]["code"])
    assert p.status == "refunded" and p.settlement == "refunded"
    assert [x[0] for x in calls].count("refund") == 1


def test_manual_bookings_never_take_the_centra_deposit(calls, app_client):
    c = app_client
    biz, sid, d, times = _setup(c, "man@x.com", "cd-man")
    r = c.post("/api/dashboard/appointments", json={"service_ids": [sid], "staff": "any", "date": d, "time": times[0],
                                                     "customer": "Walk In", "email": "w@y.com", "phone": "9876500000"})
    assert r.status_code == 200, r.text
    from dbhandlers.database import session_factory
    from dbhandlers.models import Booking
    with session_factory()() as db:
        b = db.query(Booking).filter_by(source="manual").one()
        assert b.deposit_mode == "" and b.deposit_paise == 0


def test_deposit_numbers_follow_the_settings(app_client, monkeypatch):
    """No fixed 10% / 15 minutes / 12 hours: terms page, dashboard and booking page follow the settings."""
    from app_platform import config
    c = app_client
    terms = c.get("/terms").text
    assert "{{" not in terms and "pay 10% of the bill" in terms and "at least 15 minutes" in terms and "within 12 hours" in terms
    monkeypatch.setenv("CENTRA_DEPOSIT_ENABLED", "true")
    monkeypatch.setenv("CENTRA_DEPOSIT_PERCENT", "12")
    monkeypatch.setenv("LATE_CANCEL_MINUTES", "30")
    monkeypatch.setenv("CHECKIN_GRACE_HOURS", "6")
    config.reset_settings_cache()
    terms = c.get("/terms").text
    assert "pay 12% of the bill" in terms and "at least 30 minutes" in terms and "within 6 hours" in terms
    biz, sid, d, times = _setup(c, "set@x.com", "cd-settings")
    assert biz["depositPercent"] == 12 and biz["lateCancelMinutes"] == 30 and "12% of the bill" in biz["terms"]
    state = c.get("/api/dashboard/state").json()
    assert (state["centraDepositPercent"], state["lateCancelMinutes"], state["checkinGraceHours"]) == (12, 30, 6)
    data = _book(c, "cd-settings", sid, d, times[0])
    assert data["payment"]["amount"] == 6000 and data["payment"]["late_cancel_minutes"] == 30   # 12% of ₹500
