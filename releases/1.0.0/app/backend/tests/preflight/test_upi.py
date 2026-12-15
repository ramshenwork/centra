"""UPI deposits: paid straight to the business's UPI id, claimed by the customer, confirmed by the owner."""
from datetime import timedelta

from tests.conftest import future_date, signup_business

UPI = {"upiId": "glowsalon@okicici", "upiName": "Glow Salon"}


def _setup(c, email, slug, **settings):
    signup_business(c, email, slug)
    r = c.put("/api/dashboard/settings", json={**UPI, "deposits": True, "depositPercent": 10, "refundWindow": 24,
                                                **settings})
    assert r.status_code == 200, r.text
    sid = c.get(f"/api/public/businesses/{slug}").json()["services"][0]["id"]
    d = future_date(5).isoformat()
    times = [s["time"] for s in c.get(f"/api/public/businesses/{slug}/availability?date={d}&services={sid}").json()["slots"]]
    return sid, d, times


def _book(c, slug, sid, d, t, email="c@y.com"):
    r = c.post(f"/api/public/businesses/{slug}/bookings", json={
        "services": [sid], "staff": "any", "date": d, "time": t, "name": "Cust", "email": email, "phone": "9876543210"})
    assert r.status_code == 200, r.text
    return r.json()


def _row(c, code):
    return [a for a in c.get("/api/dashboard/state").json()["appointments"] if a["code"] == code][0]


def _free(c, slug, sid, d):
    return [s["time"] for s in c.get(f"/api/public/businesses/{slug}/availability?date={d}&services={sid}").json()["slots"]]


def _age_hold(code, minutes=11):
    from dbhandlers.database import session_factory, utcnow
    from dbhandlers.models import Booking
    with session_factory()() as db:
        b = db.query(Booking).filter_by(code=code).one()
        b.hold_expires_at = utcnow() - timedelta(minutes=minutes - 10)
        db.commit()


def test_deposits_need_a_valid_upi_id(app_client):
    c = app_client
    signup_business(c, "u0@x.com", "upi-none")
    r = c.put("/api/dashboard/settings", json={"deposits": True})
    assert r.status_code == 400 and r.json()["error"]["code"] == "upi_required"
    r = c.put("/api/dashboard/settings", json={"upiId": "not an id", "upiName": "X Y", "deposits": True})
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_upi_id"
    r = c.put("/api/dashboard/settings", json={"upiId": "Shop.Name-1@okaxis", "upiName": "Shop", "deposits": True})
    assert r.status_code == 200
    assert c.get("/api/dashboard/state").json()["upiId"] == "shop.name-1@okaxis"


def test_pay_link_is_encoded_and_qr_is_an_image():
    from services.booking import upi
    link = upi.pay_link("a.b@okicici", "Glow & Co Salon", 12345, "CENTRA BK1")
    assert link == "upi://pay?pa=a.b@okicici&pn=Glow%20%26%20Co%20Salon&am=123.45&cu=INR&tn=CENTRA%20BK1"
    assert upi.qr_data_uri(link).startswith("data:image/svg+xml")


def test_unclaimed_hold_expires_and_frees_the_slot(app_client):
    c = app_client
    sid, d, times = _setup(c, "u1@x.com", "upi-hold")
    data = _book(c, "upi-hold", sid, d, times[0])
    assert data["payment"]["method"] == "upi" and data["payment"]["qr"].startswith("data:image/svg+xml")
    assert times[0] not in _free(c, "upi-hold", sid, d)              # held
    _age_hold(data["booking"]["code"])
    r = c.post("/api/public/manage/claim-payment", json={"token": data["token"]})
    assert r.status_code == 410 and r.json()["error"]["code"] == "hold_expired"
    assert times[0] in _free(c, "upi-hold", sid, d)                  # released
    assert _row(c, data["booking"]["code"])["statusCode"] == "expired"


def test_claimed_deposit_keeps_the_slot_until_the_owner_answers(app_client):
    c = app_client
    sid, d, times = _setup(c, "u2@x.com", "upi-claim")
    data = _book(c, "upi-claim", sid, d, times[0])
    r = c.post("/api/public/manage/claim-payment", json={"token": data["token"], "ref": "4123 4567 8901"})
    assert r.status_code == 200 and r.json()["booking"]["deposit_status"] == "claimed"
    _age_hold(data["booking"]["code"], minutes=60)                    # long after the 10 minutes
    assert times[0] not in _free(c, "upi-claim", sid, d)              # still blocked
    row = _row(c, data["booking"]["code"])
    assert row["upiRef"] == "412345678901" and row["depositCode"] == "claimed"
    notes = c.get("/api/dashboard/state").json()["notifications"]
    assert any(n["title"] == "Deposit to check" for n in notes)
    r = c.post(f"/api/dashboard/appointments/{row['id']}/deposit", json={"action": "not_received"})
    assert r.status_code == 200 and r.json()["status"] == "Rejected" and r.json()["deposit"] == "Not received"
    assert times[0] in _free(c, "upi-claim", sid, d)                  # released


def test_claim_rejects_bad_input(app_client):
    c = app_client
    sid, d, times = _setup(c, "u3@x.com", "upi-bad")
    data = _book(c, "upi-bad", sid, d, times[0])
    assert c.post("/api/public/manage/claim-payment", json={"token": "nope"}).status_code == 404
    r = c.post("/api/public/manage/claim-payment", json={"token": data["token"], "ref": "<script>"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_upi_ref"
    row = _row(c, data["booking"]["code"])
    r = c.post(f"/api/dashboard/appointments/{row['id']}/deposit", json={"action": "refunded"})
    assert r.status_code == 400                                       # nothing due
    r = c.post(f"/api/dashboard/appointments/{row['id']}/deposit", json={"action": "steal"})
    assert r.status_code == 400


def test_late_cancellation_forfeits_and_owner_received_without_claim(app_client):
    c = app_client
    sid, d, times = _setup(c, "u4@x.com", "upi-late", refundWindow=720)   # 30 days: 5 days ahead is "late"
    data = _book(c, "upi-late", sid, d, times[0])
    row = _row(c, data["booking"]["code"])
    r = c.post(f"/api/dashboard/appointments/{row['id']}/deposit", json={"action": "received"})
    assert r.status_code == 200 and r.json()["status"] == "Confirmed"
    r = c.post("/api/public/manage/cancel", json={"token": data["token"]})
    assert r.json()["forfeited"] is True and r.json()["refund_due"] is False


def test_another_business_cannot_answer_a_deposit(app_client):
    c = app_client
    sid, d, times = _setup(c, "u5@x.com", "upi-mine")
    data = _book(c, "upi-mine", sid, d, times[0])
    bid = _row(c, data["booking"]["code"])["id"]
    c.post("/api/auth/signout")
    signup_business(c, "u6@x.com", "upi-other")
    r = c.post(f"/api/dashboard/appointments/{bid}/deposit", json={"action": "received"})
    assert r.status_code == 404


def test_no_deposit_when_upi_id_missing(app_client):
    c = app_client
    sid, d, times = _setup(c, "u7@x.com", "upi-gone")
    from dbhandlers.database import session_factory
    from dbhandlers.models import Business
    with session_factory()() as db:                                   # e.g. an old row with deposits on, no UPI id
        b = db.query(Business).filter_by(slug="upi-gone").one()
        b.upi_id = ""
        db.commit()
    data = _book(c, "upi-gone", sid, d, times[0])
    assert data["booking"]["status"] == "confirmed" and data["payment"] is None
