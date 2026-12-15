"""Business phone: WhatsApp code verification and one phone number per business."""
import pytest

from tests.conftest import future_date, last_code, wizard_state  # noqa: F401


def _wa_code(phone):
    import services.auth.whatsapp_sender as ws
    for m in reversed(ws.DEV_SENT):
        if m["to"] == phone:
            return m["code"]
    raise AssertionError(f"no WhatsApp code sent to {phone}")


def _start(c, email):
    assert c.post("/api/signup/start", json={"name": "Owner", "email": email, "password": "Passw0rd!",
                                              "confirm": "Passw0rd!", "terms": True}).status_code == 200
    assert c.post("/api/signup/verify", json={"email": email, "code": last_code(email)}).status_code == 200


def _checkout(c, slug, phone):
    return c.post("/api/signup/checkout", json={"state": wizard_state(slug, phone=phone)})


@pytest.fixture()
def required(app_client, monkeypatch):
    monkeypatch.setenv("PHONE_VERIFY_REQUIRED", "true")
    from app_platform import config
    config.reset_settings_cache()
    return app_client


def test_normalising_numbers():
    from services.auth.phone_verify import normalize_mobile, phone_key
    assert normalize_mobile("098765 43210") == normalize_mobile("+91 98765-43210") == "+919876543210"
    assert phone_key("+91 98765 43210") == phone_key("9876543210")
    from app_platform.errors import AppError
    for bad in ["040 2345 678", "12345", "5876543210"]:
        with pytest.raises(AppError):
            normalize_mobile(bad)


def test_signup_needs_a_verified_phone_when_required(required):
    c = required
    _start(c, "p1@x.com")
    r = _checkout(c, "phone-shop", "+91 9811122233")
    assert r.status_code == 400 and r.json()["error"]["code"] == "phone_unverified"
    assert c.get("/api/signup/draft").json()["phone"]["required"] is True
    assert c.post("/api/signup/phone/send", json={"phone": "98111 22233"}).status_code == 200
    r = c.post("/api/signup/phone/verify", json={"phone": "98111 22233", "code": "000000"})
    assert r.status_code == 400 and "WhatsApp message" in r.json()["error"]["message"]
    r = c.post("/api/signup/phone/verify", json={"phone": "98111 22233", "code": _wa_code("+919811122233")})
    assert r.status_code == 200 and r.json()["verified"] is True
    assert _checkout(c, "phone-shop", "+91 98111-22233").status_code == 200   # same number, any format


def test_changed_number_needs_a_new_check(required):
    c = required
    _start(c, "p2@x.com")
    c.post("/api/signup/phone/send", json={"phone": "9822233344"})
    c.post("/api/signup/phone/verify", json={"phone": "9822233344", "code": _wa_code("+919822233344")})
    r = _checkout(c, "phone-two", "9822233399")                       # a different number than the verified one
    assert r.status_code == 400 and r.json()["error"]["code"] == "phone_unverified"


def test_a_number_belongs_to_one_business(app_client):
    from tests.conftest import signup_business
    c = app_client
    signup_business(c, "p3@x.com", "first-shop", phone="+91 9833344455")     # active, number in use
    c.post("/api/auth/signout")
    _start(c, "p4@x.com")
    r = _checkout(c, "second-shop", "09833344455")                    # same number, other format
    assert r.status_code == 409 and r.json()["error"]["code"] == "phone_taken"
    r = c.post("/api/signup/phone/send", json={"phone": "9833344455"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "phone_taken"
    assert _checkout(c, "second-shop", "9833344456").status_code == 200


def test_placeholder_numbers_are_not_duplicates(app_client):
    from tests.conftest import signup_business
    c = app_client
    signup_business(c, "p5@x.com", "demo-a", phone="+91 00000 00000")
    c.post("/api/auth/signout")
    signup_business(c, "p6@x.com", "demo-b", phone="+91 00000 00000")     # would 409 if counted


def test_profile_phone_change_with_dashboard_check(app_client, monkeypatch):
    from tests.conftest import signup_business
    c = app_client
    signup_business(c, "p7@x.com", "prof-shop", phone="+91 9844455566")
    monkeypatch.setenv("PHONE_VERIFY_REQUIRED", "true")
    from app_platform import config
    config.reset_settings_cache()
    biz = c.get("/api/dashboard/state").json()["business"]
    body = {"name": biz["name"], "city": biz["city"], "address": biz["address"] or "1 Road", "phone": "9844455577",
            "slug": biz["slug"], "open": biz["open"], "close": biz["close"], "days": biz["days"]}
    r = c.put("/api/dashboard/profile", json=body)
    assert r.status_code == 400 and r.json()["error"]["code"] == "phone_unverified"
    assert c.post("/api/dashboard/phone/send", json={"phone": "9844455577"}).status_code == 200
    r = c.post("/api/dashboard/phone/verify", json={"phone": "9844455577", "code": _wa_code("+919844455577")})
    assert r.status_code == 200
    assert c.put("/api/dashboard/profile", json=body).status_code == 200
    assert c.get("/api/dashboard/state").json()["phoneVerified"] is True
