"""Demo test: ONLINE pickup payments for product stores, end to end, on the MOCK gateway.

Runs the code exactly as built today (no business-logic changes) through every money path, so the
owner can see what happens before deciding fees / commission / no-show / settlement rules:
  1. pay -> store's share (amount - fee) held -> collect -> released
  2. shortfall at hand-over -> partial refund
  3. customer cancels after paying -> full refund
  4. no-show (collect window runs out) -> full refund
  5. payment arrives after the order closed -> auto refund
  6. transfer to the store fails -> parked as transfer_pending -> retry_payouts sends (and releases) it later
  7. switch off / no linked account -> falls back to pay at the store
Service businesses and deposits are not touched by this file. SQLite + mock payments; nothing external.
"""
from datetime import timedelta

from sqlalchemy import select

from tests.preflight.test_store import add, order, signup_store, store_price  # noqa: F401  (fixture)


def _online(monkeypatch, slug, linked="acc_DEMO_MOCK", enabled=True):
    monkeypatch.setenv("PICKUP_ONLINE_ENABLED", "true" if enabled else "false")
    from app_platform import config
    config.reset_settings_cache()
    from dbhandlers.database import session_factory
    from dbhandlers.models import Business
    with session_factory()() as db:
        biz = db.scalars(select(Business).where(Business.slug == slug)).one()
        biz.pickup_payment, biz.linked_account_id = "centra", linked
        db.commit()


def _payment(code):
    from dbhandlers.database import session_factory
    from dbhandlers.models import Payment, PickupOrder
    with session_factory()() as db:
        o = db.scalars(select(PickupOrder).where(PickupOrder.code == code)).one()
        p = db.scalars(select(Payment).where(Payment.pickup_order_id == o.id).order_by(Payment.id.desc())).first()
        db.expunge_all()
        return o, p


def _ordered_and_accepted(c, slug, lines, email="cust@example.com", phone="9876543210"):
    r = order(c, slug, lines, email=email, phone=phone)
    assert r.status_code == 200, r.text
    r = r.json()
    assert r["order"]["payMode"] == "centra"
    oid = next(x["id"] for x in c.get("/api/dashboard/store/pickups").json()["orders"] if x["code"] == r["code"])
    assert c.post(f"/api/dashboard/store/pickups/{oid}/accept", json={"lines": []}).status_code == 200
    return r["token"], r["code"], oid


def _pay(c, token):
    co = c.post("/api/public/pickup/pay", json={"token": token})
    assert co.status_code == 200, co.text
    co = co.json()
    assert co.get("mock") is True
    order_id = co.get("order_id") or co.get("checkout", {}).get("order_id")
    r = c.post("/api/payments/mock-pay", json={"order_id": order_id})
    assert r.status_code == 200, r.text
    return r.json()


def test_demo_online_pay_hold_collect_release(app_client, store_price, monkeypatch):
    from services.payments import gateway
    c = app_client
    signup_store(c, "on1@example.com", "online-one")
    _online(monkeypatch, "online-one")
    rice = add(c, "Rice", 500, 5)
    token, code, oid = _ordered_and_accepted(c, "online-one", [(rice["id"], 2)])     # Rs 1000
    assert _pay(c, token)["status"] == "paid"
    o, p = _payment(code)
    assert o.pay_status == "paid" and o.paid_paise == 100000
    assert p.fee_paise == gateway.mock_fee(100000) == 2360               # 2% + 18% GST, taken from the store
    assert p.transfer_id.startswith("trf_mock_") and p.settlement == "held"
    pin = c.get(f"/api/public/pickup?token={token}").json()["pickupCode"]
    r = c.post(f"/api/dashboard/store/pickups/{oid}/collect", json={"code": pin})
    assert r.status_code == 200 and r.json()["order"]["status"] == "collected"
    assert _payment(code)[1].settlement == "released"


def test_demo_online_shortfall_partial_refund(app_client, store_price, monkeypatch):
    c = app_client
    signup_store(c, "on2@example.com", "online-two")
    _online(monkeypatch, "online-two")
    dal = add(c, "Dal", 120, 5)
    token, code, oid = _ordered_and_accepted(c, "online-two", [(dal["id"], 3)])      # Rs 360
    _pay(c, token)
    item = c.get("/api/dashboard/store/pickups").json()["orders"][0]["items"][0]
    pin = c.get(f"/api/public/pickup?token={token}").json()["pickupCode"]
    r = c.post(f"/api/dashboard/store/pickups/{oid}/collect",
               json={"code": pin, "missing": [{"item_id": item["id"], "qty": 1}]})
    assert r.status_code == 200, r.text
    o, p = _payment(code)
    assert o.total_paise == 24000 and o.refund_paise == 12000             # Rs 120 back to the customer
    assert p.refund_id and p.settlement == "released"


def test_demo_online_cancel_after_paying_refunds_in_full(app_client, store_price, monkeypatch):
    c = app_client
    signup_store(c, "on3@example.com", "online-three")
    _online(monkeypatch, "online-three")
    tea = add(c, "Tea", 250, 4)
    token, code, _ = _ordered_and_accepted(c, "online-three", [(tea["id"], 1)])
    _pay(c, token)
    v = c.post("/api/public/pickup/cancel", json={"token": token}).json()
    assert v["status"] == "cancelled"
    o, p = _payment(code)
    assert o.pay_status == "refunded" and o.refund_paise == 25000
    assert p.status == "refunded" and p.settlement == "refunded"          # Razorpay fee is not returned


def test_demo_online_no_show_refunds_in_full(app_client, store_price, monkeypatch):
    c = app_client
    signup_store(c, "on4@example.com", "online-four")
    _online(monkeypatch, "online-four")
    milk = add(c, "Milk", 30, 10)
    token, code, _ = _ordered_and_accepted(c, "online-four", [(milk["id"], 2)])
    _pay(c, token)
    from dbhandlers.database import session_factory, utcnow
    from services.store import pickup
    with session_factory()() as db:
        assert pickup.sweep(db, utcnow() + timedelta(hours=25)) == 1
    o, p = _payment(code)
    assert o.status == "expired" and o.close_reason == "not_collected"
    assert o.pay_status == "refunded" and p.settlement == "refunded"


def test_demo_online_late_payment_is_refunded(app_client, store_price, monkeypatch):
    c = app_client
    signup_store(c, "on5@example.com", "online-five")
    _online(monkeypatch, "online-five")
    soap = add(c, "Soap", 40, 5)
    token, code, _ = _ordered_and_accepted(c, "online-five", [(soap["id"], 1)])
    co = c.post("/api/public/pickup/pay", json={"token": token}).json()          # checkout opened...
    c.post("/api/public/pickup/cancel", json={"token": token})                   # ...order closes meanwhile
    order_id = co.get("order_id") or co.get("checkout", {}).get("order_id")
    r = c.post("/api/payments/mock-pay", json={"order_id": order_id}).json()     # money arrives late
    assert r["status"] == "refunded"
    assert _payment(code)[1].settlement == "refunded"


def test_demo_online_transfer_failure_is_parked(app_client, store_price, monkeypatch):
    from services.payments import gateway

    def boom(*a, **k):
        raise gateway.GatewayError()
    c = app_client
    signup_store(c, "on6@example.com", "online-six")
    _online(monkeypatch, "online-six")
    oil = add(c, "Oil", 200, 3)
    token, code, oid = _ordered_and_accepted(c, "online-six", [(oil["id"], 1)])
    monkeypatch.setattr(gateway, "create_held_transfer", boom)
    _pay(c, token)
    o, p = _payment(code)
    assert o.pay_status == "paid" and p.settlement == "transfer_pending" and not p.transfer_id
    pin = c.get(f"/api/public/pickup?token={token}").json()["pickupCode"]
    assert c.post(f"/api/dashboard/store/pickups/{oid}/collect", json={"code": pin}).status_code == 200
    assert _payment(code)[1].settlement == "transfer_pending"          # collection alone can't pay the store
    from dbhandlers.database import session_factory, utcnow
    from services.store import pickup
    with session_factory()() as db:                                      # Razorpay still down: stays parked
        assert pickup.retry_payouts(db, utcnow()) == 0
    assert _payment(code)[1].settlement == "transfer_pending"
    monkeypatch.undo()                                                   # Razorpay back
    _online(monkeypatch, "online-six")
    with session_factory()() as db:
        assert pickup.retry_payouts(db, utcnow()) == 1
    p = _payment(code)[1]
    assert p.transfer_id.startswith("trf_mock_") and p.settlement == "released"
    with session_factory()() as db:                                      # nothing left to do
        assert pickup.retry_payouts(db, utcnow()) == 0


def test_demo_online_transfer_retry_before_collection_holds(app_client, store_price, monkeypatch):
    from services.payments import gateway
    from dbhandlers.database import session_factory, utcnow
    from services.store import pickup
    c = app_client
    signup_store(c, "on8@example.com", "online-eight")
    _online(monkeypatch, "online-eight")
    jam = add(c, "Jam", 150, 3)
    token, code, oid = _ordered_and_accepted(c, "online-eight", [(jam["id"], 1)])
    real = gateway.create_held_transfer
    monkeypatch.setattr(gateway, "create_held_transfer", lambda *a, **k: (_ for _ in ()).throw(gateway.GatewayError()))
    _pay(c, token)
    monkeypatch.setattr(gateway, "create_held_transfer", real)
    with session_factory()() as db:
        assert pickup.retry_payouts(db, utcnow()) == 1
    assert _payment(code)[1].settlement == "held"                        # still waiting for the scan
    pin = c.get(f"/api/public/pickup?token={token}").json()["pickupCode"]
    assert c.post(f"/api/dashboard/store/pickups/{oid}/collect", json={"code": pin}).status_code == 200
    assert _payment(code)[1].settlement == "released"


def test_demo_online_release_failure_is_retried(app_client, store_price, monkeypatch):
    from services.payments import gateway
    from dbhandlers.database import session_factory, utcnow
    from services.store import pickup
    c = app_client
    signup_store(c, "on9@example.com", "online-nine")
    _online(monkeypatch, "online-nine")
    egg = add(c, "Eggs", 90, 3)
    token, code, oid = _ordered_and_accepted(c, "online-nine", [(egg["id"], 1)])
    _pay(c, token)
    real = gateway.release_transfer
    monkeypatch.setattr(gateway, "release_transfer", lambda *a, **k: (_ for _ in ()).throw(gateway.GatewayError()))
    pin = c.get(f"/api/public/pickup?token={token}").json()["pickupCode"]
    assert c.post(f"/api/dashboard/store/pickups/{oid}/collect", json={"code": pin}).status_code == 200
    assert _payment(code)[1].settlement == "release_pending"
    with session_factory()() as db:
        assert pickup.retry_payouts(db, utcnow()) == 0
    monkeypatch.setattr(gateway, "release_transfer", real)
    with session_factory()() as db:
        assert pickup.retry_payouts(db, utcnow()) == 1
    assert _payment(code)[1].settlement == "released"


def test_demo_online_late_transfer_after_shortfall_sends_reduced_share(app_client, store_price, monkeypatch):
    from services.payments import gateway
    from dbhandlers.database import session_factory, utcnow
    from services.store import pickup
    c = app_client
    signup_store(c, "on10@example.com", "online-ten")
    _online(monkeypatch, "online-ten")
    atta = add(c, "Atta", 300, 4)
    token, code, oid = _ordered_and_accepted(c, "online-ten", [(atta["id"], 2)])     # Rs 600
    real = gateway.create_held_transfer
    monkeypatch.setattr(gateway, "create_held_transfer", lambda *a, **k: (_ for _ in ()).throw(gateway.GatewayError()))
    _pay(c, token)
    item = c.get("/api/dashboard/store/pickups").json()["orders"][0]["items"][0]
    pin = c.get(f"/api/public/pickup?token={token}").json()["pickupCode"]
    assert c.post(f"/api/dashboard/store/pickups/{oid}/collect",
                  json={"code": pin, "missing": [{"item_id": item["id"], "qty": 1}]}).status_code == 200
    sent = {}

    def spy(payment_id, account, amount, until, notes):
        sent["amount"] = amount
        return real(payment_id, account, amount, until, notes)
    monkeypatch.setattr(gateway, "create_held_transfer", spy)
    with session_factory()() as db:
        assert pickup.retry_payouts(db, utcnow()) == 1
    # Rs 600 paid - fee - Rs 300 already refunded to the customer from CENTRA's balance
    assert sent["amount"] == 60000 - gateway.mock_fee(60000) - 30000
    assert _payment(code)[1].settlement == "released"


def test_scheduler_tick_runs_payout_retry(app_client, monkeypatch):
    from services.jobs import scheduler
    from services.store import pickup
    calls = []
    monkeypatch.setattr(pickup, "retry_payouts", lambda db, now: calls.append(now) or 0)
    scheduler.run_pickup_timers()
    assert len(calls) == 1


def test_demo_online_off_falls_back_to_shop(app_client, store_price, monkeypatch):
    c = app_client
    signup_store(c, "on7@example.com", "online-seven")
    _online(monkeypatch, "online-seven", linked="")                     # no Route account yet
    p = add(c, "Salt", 20, 5)
    r = order(c, "online-seven", [(p["id"], 1)]).json()
    assert r["order"]["payMode"] == "shop"
    _online(monkeypatch, "online-seven", enabled=False)                 # account, but switch off
    r = order(c, "online-seven", [(p["id"], 1)], email="x@example.com", phone="9000000002").json()
    assert r["order"]["payMode"] == "shop"
