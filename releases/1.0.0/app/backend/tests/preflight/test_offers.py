"""Quiet-hour offers: owner sets them, booking page / MCP show them, bookings snapshot the discount."""
from tests.conftest import future_date, signup_business

ALL_DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def _setup(c, email, slug):
    signup_business(c, email, slug)
    biz = c.get(f"/api/public/businesses/{slug}").json()
    return biz["services"][0]["id"], future_date(5).isoformat()


def test_offer_rules_and_limits(app_client):
    c = app_client
    _setup(c, "o1@x.com", "of-rules")
    bad = [({"percent": 4, "days": ALL_DAYS, "start": "10:00", "end": "12:00"}, "between 5% and 50%"),
           ({"percent": 51, "days": ALL_DAYS, "start": "10:00", "end": "12:00"}, "between 5% and 50%"),
           ({"percent": 10, "days": [], "start": "10:00", "end": "12:00"}, "at least one day"),
           ({"percent": 10, "days": ALL_DAYS, "start": "12:00", "end": "12:00"}, "after the start")]
    for body, msg in bad:
        r = c.post("/api/dashboard/offers", json=body)
        assert r.status_code == 400 and msg in r.json()["error"]["message"]
    ids = []
    for pct in (10, 15, 20):
        r = c.post("/api/dashboard/offers", json={"percent": pct, "days": ["Tue", "Mon"], "start": "14:00", "end": "16:00"})
        assert r.status_code == 200, r.text
        ids.append(r.json()["offer"]["id"])
        assert r.json()["offer"]["days"] == ["Mon", "Tue"]
    r = c.post("/api/dashboard/offers", json={"percent": 25, "days": ALL_DAYS, "start": "14:00", "end": "16:00"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "offer_limit"
    assert c.delete(f"/api/dashboard/offers/{ids[0]}").status_code == 200
    assert len(c.get("/api/dashboard/state").json()["offers"]) == 2
    r = c.put(f"/api/dashboard/offers/{ids[1]}", json={"percent": 30, "days": ["Sun"], "start": "09:00", "end": "10:30"})
    assert r.status_code == 200 and r.json()["offer"]["percent"] == 30


def test_offers_are_private_to_each_business(app_client):
    c = app_client
    _setup(c, "o2@x.com", "of-a")
    oid = c.post("/api/dashboard/offers", json={"percent": 10, "days": ALL_DAYS, "start": "10:00",
                                                "end": "12:00"}).json()["offer"]["id"]
    c.post("/api/auth/signout", json={})
    _setup(c, "o3@x.com", "of-b")
    assert c.delete(f"/api/dashboard/offers/{oid}").status_code == 404
    assert c.put(f"/api/dashboard/offers/{oid}", json={"percent": 50, "days": ALL_DAYS, "start": "10:00",
                                                       "end": "12:00"}).status_code == 404


def test_booking_inside_window_gets_discount_on_whole_bill(app_client):
    c = app_client
    sid, d = _setup(c, "o4@x.com", "of-book")
    c.post("/api/dashboard/offers", json={"percent": 10, "days": ALL_DAYS, "start": "14:00", "end": "16:00"})
    c.post("/api/dashboard/offers", json={"percent": 15, "days": ALL_DAYS, "start": "15:00", "end": "17:00"})
    slots = {s["time"]: s["offer"] for s in
             c.get(f"/api/public/businesses/of-book/availability?date={d}&services={sid}").json()["slots"]}
    assert slots["13:30"] == 0 and slots["14:00"] == 10 and slots["15:00"] == 15 and slots["16:30"] == 15
    assert slots["17:00"] == 0                                       # end is exclusive
    assert len(c.get("/api/public/businesses/of-book").json()["offers"]) == 2

    def book(t, email):
        r = c.post("/api/public/businesses/of-book/bookings", json={
            "services": [sid], "staff": "any", "date": d, "time": t, "name": "C", "email": email, "phone": "9876543210"})
        assert r.status_code == 200, r.text
        return r.json()["booking"]
    b = book("15:30", "a@y.com")                                     # both match: the bigger one wins
    assert b["discount_percent"] == 15 and b["list_total"] == 500.0 and b["total"] == 425.0
    b2 = book("10:00", "b@y.com")
    assert b2["discount_percent"] == 0 and b2["total"] == 500.0
    # Manual (owner) bookings never get the offer.
    r = c.post("/api/dashboard/appointments", json={"service_ids": [sid], "date": d, "time": "14:30",
                                                     "customer": "Walk", "phone": "9876500001"})
    assert r.status_code == 200
    rows = {a["code"]: a for a in c.get("/api/dashboard/state").json()["appointments"]}
    assert rows[r.json()["code"]]["discount"] == 0 and rows[b["code"]]["discount"] == 15


def test_reschedule_moves_the_offer_with_the_time(app_client):
    c = app_client
    sid, d = _setup(c, "o5@x.com", "of-move")
    c.post("/api/dashboard/offers", json={"percent": 20, "days": ALL_DAYS, "start": "14:00", "end": "16:00"})
    r = c.post("/api/public/businesses/of-move/bookings", json={
        "services": [sid], "staff": "any", "date": d, "time": "11:00", "name": "C", "email": "m@y.com", "phone": "9876543210"})
    token = r.json()["token"]
    assert r.json()["booking"]["total"] == 500.0
    r = c.post("/api/public/manage/reschedule", json={"token": token, "date": d, "time": "14:30"})
    assert r.status_code == 200, r.text
    assert r.json()["booking"]["discount_percent"] == 20 and r.json()["booking"]["total"] == 400.0


def test_centra_deposit_is_ten_percent_of_the_discounted_bill(app_client, monkeypatch):
    from app_platform import config
    from dbhandlers.database import session_factory
    from dbhandlers.models import Business
    c = app_client
    sid, d = _setup(c, "o6@x.com", "of-dep")
    monkeypatch.setenv("CENTRA_DEPOSIT_ENABLED", "true")
    config.reset_settings_cache()
    with session_factory()() as db:
        db.query(Business).filter_by(slug="of-dep").one().linked_account_id = "acc_X"
        db.commit()
    c.post("/api/dashboard/offers", json={"percent": 20, "days": ALL_DAYS, "start": "14:00", "end": "16:00"})
    r = c.post("/api/public/businesses/of-dep/bookings", json={
        "services": [sid], "staff": "any", "date": d, "time": "14:00", "name": "C", "email": "d@y.com", "phone": "9876543210"})
    pay = r.json()["payment"]
    assert pay["amount"] == 4000 and pay["rest_inr"] == 360.0         # ₹500 -20% = ₹400; 10% = ₹40


def test_mcp_shows_offers_and_centra_deposit_next_step(app_client, monkeypatch):
    from fastapi.testclient import TestClient
    from tests.preflight.test_mcp import call
    from app_platform import config
    from dbhandlers.database import session_factory
    from dbhandlers.models import Business
    c = app_client
    sid, d = _setup(c, "o7@x.com", "of-mcp")
    c.post("/api/dashboard/offers", json={"percent": 15, "days": ALL_DAYS, "start": "14:00", "end": "16:00"})
    monkeypatch.setenv("CENTRA_DEPOSIT_ENABLED", "true")
    config.reset_settings_cache()
    with session_factory()() as db:
        db.query(Business).filter_by(slug="of-mcp").one().linked_account_id = "acc_X"
        db.commit()
    with TestClient(c.app) as m:
        err, found = call(m, "search_businesses", query="manicure", area="Madhapur, Hyderabad")
        assert not err and "15% off" in found["businesses"][0]["offers"][0]
        err, biz = call(m, "get_business", slug="of-mcp")
        assert biz["offers"][0]["percent"] == 15 and biz["deposit"]["kind"] == "centra"
        err, av = call(m, "check_availability", slug="of-mcp", service_ids=[sid], date=d)
        marks = {s["time"]: s.get("offer_percent") for s in av["slots"]}
        assert marks["14:00"] == 15 and marks["10:00"] is None
        err, booked = call(m, "create_booking", slug="of-mcp", service_ids=[sid], date=d, time="14:00",
                           customer_name="Asha", customer_email="asha@y.com", customer_phone="9876500000")
        assert not err and booked["deposit_kind"] == "centra" and booked["deposit_due_inr"] == 42.5
        assert "15% off" in booked["offer"] and "check-in PIN" in booked["next_step"]
