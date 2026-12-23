"""Product stores: signup, products (pick / pack / scan / CSV), pickup orders (reserve, adjust, pay, collect,
expire), cross-store search. SQLite + mock payments; nothing external."""
import json
from datetime import timedelta

import pytest

from tests.conftest import last_code
from tests.conftest import test_phone as phone_for


def store_state(slug: str, type_: str = "kirana", payment: str = "shop", **pk) -> dict:
    return {"kind": "product",
            "business": {"type": type_, "name": f"Store {slug}", "slug": slug, "address": "2 Market Road",
                         "city": "Hyderabad", "areas": ["Kukatpally"], "phone": phone_for(slug), "whatsapp": "",
                         "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"], "open": "08:00", "close": "22:00"},
            "pickup": {"payment": payment, **pk}, "plan": "Store", "billing": "monthly"}


def _set_store_price(monkeypatch, amount):
    from services.payments import pricing
    real = pricing.config

    def cfg():
        c = json.loads(json.dumps(real()))
        c["plans"]["Store"]["monthly"]["amount"] = amount
        return c
    monkeypatch.setattr(pricing, "config", cfg)


@pytest.fixture()
def store_price(monkeypatch):
    """Pin a test price so these tests don't depend on the live pricing.json value."""
    _set_store_price(monkeypatch, 199)


def test_store_price_from_config():
    from services.payments import pricing
    assert pricing.public_table()["plans"]["Store"]["monthly"]["amount"] == 720


def signup_store(client, email: str, slug: str, **kw):
    r = client.post("/api/signup/start", json={"name": "Owner", "email": email, "phone": "",
                                               "password": "Passw0rd!", "confirm": "Passw0rd!", "terms": True})
    assert r.status_code == 200, r.text
    assert client.post("/api/signup/verify", json={"email": email, "code": last_code(email)}).status_code == 200
    r = client.post("/api/signup/checkout", json={"state": store_state(slug, **kw)})
    assert r.status_code == 200, r.text
    r = client.post("/api/payments/mock-pay", json={"order_id": r.json()["order"]["order_id"]})
    assert r.status_code == 200, r.text


def add(client, name, price, stock, barcode=""):
    r = client.post("/api/dashboard/store/products", json={"name": name, "price": price, "stock": stock,
                                                          "barcode": barcode, "category": "Test"})
    assert r.status_code == 200, r.text
    return r.json()["product"]


def order(client, slug, lines, email="cust@example.com", phone="9876543210"):
    return client.post(f"/api/public/stores/{slug}/orders", json={
        "items": [{"product_id": p, "qty": q} for p, q in lines], "name": "Asha", "phone": phone, "email": email})


def test_store_price_unset_blocks_payment(app_client, monkeypatch):
    _set_store_price(monkeypatch, None)
    c = app_client
    c.post("/api/signup/start", json={"name": "O", "email": "s0@example.com", "phone": "", "password": "Passw0rd!",
                                      "confirm": "Passw0rd!", "terms": True})
    c.post("/api/signup/verify", json={"email": "s0@example.com", "code": last_code("s0@example.com")})
    r = c.post("/api/signup/checkout", json={"state": store_state("nostoreprice")})
    assert r.status_code == 400 and r.json()["error"]["code"] == "plan_price_unset"


def test_store_signup_and_public_page(app_client, store_price):
    c = app_client
    signup_store(c, "s1@example.com", "kirana-one")
    st = c.get("/api/dashboard/state").json()
    assert st["kind"] == "product" and st["storeType"]["key"] == "kirana" and st["pickupPayMode"] == "shop"
    assert c.get("/kirana-one").status_code == 200
    assert "store.js" in c.get("/kirana-one").text
    assert c.get("/api/public/kirana-one").status_code == 404          # not a booking page
    pg = c.get("/api/public/stores/kirana-one").json()
    assert pg["name"] == "Store kirana-one" and pg["products"] == []
    # starter list seeded, store pack adds items without price (hidden from customers until priced)
    assert c.get("/api/dashboard/store/catalog?q=parle").json()["items"]
    r = c.post("/api/dashboard/store/products/pack").json()
    assert r["added"] > 100
    assert c.get("/api/public/stores/kirana-one").json()["products"] == []
    assert c.get("/api/dashboard/state").json()["storeStats"]["needPrice"] == r["added"]


def test_reserve_adjust_collect_and_last_unit(app_client, store_price):
    c = app_client
    signup_store(c, "s2@example.com", "kirana-two")
    rice = add(c, "Rice", 60, 3)
    dal = add(c, "Dal", 120, 2)
    r = order(c, "kirana-two", [(rice["id"], 3), (dal["id"], 2)])
    assert r.status_code == 200, r.text
    token, oid = r.json()["token"], None
    orders = c.get("/api/dashboard/store/pickups").json()["orders"]
    o = orders[0]
    oid = o["id"]
    assert o["status"] == "requested" and o["total"] == 420
    # a second order can still ask (nothing reserved yet), but more than stock is refused up front
    assert order(c, "kirana-two", [(rice["id"], 4)], email="b@example.com", phone="9876500000").status_code == 409
    second = order(c, "kirana-two", [(rice["id"], 2)], email="b@example.com", phone="9876500000").json()
    # store lowers dal to 1 ("only 1 left") and accepts: rice 3 reserved
    dal_item = next(i for i in o["items"] if i["name"].startswith("Dal"))
    r = c.post(f"/api/dashboard/store/pickups/{oid}/accept", json={"lines": [{"item_id": dal_item["id"], "qty": 1}]})
    assert r.status_code == 200, r.text
    assert r.json()["order"]["total"] == 300
    prods = {p["id"]: p for p in c.get("/api/dashboard/store/products").json()["products"]}
    assert prods[rice["id"]]["reserved"] == 3 and prods[rice["id"]]["available"] == 0
    # second order wants 2 rice but none are free: accepting it fails, nothing reserved
    sid = next(x["id"] for x in c.get("/api/dashboard/store/pickups").json()["orders"] if x["code"] == second["code"])
    r = c.post(f"/api/dashboard/store/pickups/{sid}/accept", json={"lines": []})
    assert r.status_code == 409 and r.json()["error"]["code"] == "not_enough"
    # customer sees the pickup code; wrong code counts down, right code collects with 1 rice missing
    view = c.get(f"/api/public/pickup?token={token}").json()
    pin = view["pickupCode"]
    assert view["pickupQr"].startswith("data:image/svg")
    bad = c.post("/api/dashboard/store/pickups/verify", json={"code": f"{o['code']} 000000" if pin != "000000" else f"{o['code']} 111111"})
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "code_wrong"
    ok = c.post("/api/dashboard/store/pickups/verify", json={"code": f"CENTRA-PICKUP:{o['code']}:{pin}"})
    assert ok.status_code == 200
    rice_item = next(i for i in o["items"] if i["name"].startswith("Rice"))
    r = c.post(f"/api/dashboard/store/pickups/{oid}/collect",
               json={"code": pin, "missing": [{"item_id": rice_item["id"], "qty": 1}]})
    assert r.status_code == 200, r.text
    assert r.json()["order"]["status"] == "collected" and r.json()["order"]["total"] == 240
    prods = {p["id"]: p for p in c.get("/api/dashboard/store/products").json()["products"]}
    assert prods[rice["id"]]["stock"] == 1 and prods[rice["id"]]["reserved"] == 0
    assert prods[dal["id"]]["stock"] == 1 and prods[dal["id"]]["reserved"] == 0
    # collecting twice is refused
    assert c.post(f"/api/dashboard/store/pickups/{oid}/collect", json={"code": pin}).status_code == 409


def test_wrong_code_locks(app_client, store_price):
    c = app_client
    signup_store(c, "s3@example.com", "kirana-three")
    p = add(c, "Soap", 40, 5)
    r = order(c, "kirana-three", [(p["id"], 1)]).json()
    oid = c.get("/api/dashboard/store/pickups").json()["orders"][0]["id"]
    c.post(f"/api/dashboard/store/pickups/{oid}/accept", json={"lines": []})
    pin = c.get(f"/api/public/pickup?token={r['token']}").json()["pickupCode"]
    wrong = "123456" if pin != "123456" else "654321"
    codes = [c.post(f"/api/dashboard/store/pickups/{oid}/collect", json={"code": wrong}).json()["error"]["code"]
             for _ in range(5)]
    assert codes[-1] == "code_locked"
    assert c.post(f"/api/dashboard/store/pickups/{oid}/collect", json={"code": pin}).json()["error"]["code"] == "code_locked"


def test_upi_claim_confirm_and_expiry(app_client, store_price):
    c = app_client
    signup_store(c, "s4@example.com", "kirana-four", payment="upi", upiId="kirana4@okaxis", upiName="Kirana Four")
    p = add(c, "Tea", 250, 4)
    r = order(c, "kirana-four", [(p["id"], 2)]).json()
    assert r["order"]["payMode"] == "upi"
    oid = c.get("/api/dashboard/store/pickups").json()["orders"][0]["id"]
    c.post(f"/api/dashboard/store/pickups/{oid}/accept", json={"lines": []})
    v = c.get(f"/api/public/pickup?token={r['token']}").json()
    assert v["upi"]["link"].startswith("upi://pay") and "pickupCode" not in v     # pay first
    v = c.post("/api/public/pickup/claim", json={"token": r["token"], "ref": "123456789012"}).json()
    assert v["payStatus"] == "claimed" and v["pickupCode"]
    r2 = c.post(f"/api/dashboard/store/pickups/{oid}/payment", json={"action": "received"}).json()
    assert r2["order"]["payStatus"] == "paid"
    # a second order that is never paid expires after the pay window and frees its units
    r3 = order(c, "kirana-four", [(p["id"], 2)], email="z@example.com", phone="9000000001").json()
    oid3 = next(x["id"] for x in c.get("/api/dashboard/store/pickups").json()["orders"] if x["code"] == r3["code"])
    c.post(f"/api/dashboard/store/pickups/{oid3}/accept", json={"lines": []})
    from dbhandlers.database import session_factory, utcnow
    from services.store import pickup
    with session_factory()() as db:
        assert pickup.sweep(db, utcnow() + timedelta(minutes=31)) == 1
    o3 = next(x for x in c.get("/api/dashboard/store/pickups").json()["orders"] if x["id"] == oid3)
    assert o3["status"] == "expired" and o3["closeReason"] == "not_paid"
    prods = {x["id"]: x for x in c.get("/api/dashboard/store/products").json()["products"]}
    assert prods[p["id"]]["reserved"] == 2          # only the paid order's 2 remain reserved


def test_not_accepted_expires_and_customer_cancel(app_client, store_price):
    c = app_client
    signup_store(c, "s5@example.com", "kirana-five")
    p = add(c, "Milk", 30, 10)
    r = order(c, "kirana-five", [(p["id"], 1)]).json()
    from dbhandlers.database import session_factory, utcnow
    from services.store import pickup
    with session_factory()() as db:
        assert pickup.sweep(db, utcnow() + timedelta(minutes=16)) == 1
    assert c.get(f"/api/public/pickup?token={r['token']}").json()["status"] == "expired"
    r2 = order(c, "kirana-five", [(p["id"], 2)]).json()
    oid = next(x["id"] for x in c.get("/api/dashboard/store/pickups").json()["orders"] if x["code"] == r2["code"])
    c.post(f"/api/dashboard/store/pickups/{oid}/accept", json={"lines": []})
    v = c.post("/api/public/pickup/cancel", json={"token": r2["token"]}).json()
    assert v["status"] == "cancelled"
    prods = {x["id"]: x for x in c.get("/api/dashboard/store/products").json()["products"]}
    assert prods[p["id"]]["reserved"] == 0


def test_scan_csv_and_barcode_rules(app_client, store_price):
    c = app_client
    signup_store(c, "s6@example.com", "kirana-six")
    assert c.post("/api/dashboard/store/scan", json={"barcode": "8901234567891"}).status_code == 400   # bad check digit
    good = "8901058000290"
    assert c.post("/api/dashboard/store/scan", json={"barcode": good}).json()["match"] == "unknown"
    p = add(c, "Biscuit", 10, 0, barcode=good)
    assert c.post("/api/dashboard/store/scan", json={"barcode": good}).json()["match"] == "product"
    for _ in range(3):
        c.post("/api/dashboard/store/scan-add", json={"barcode": good})
    prods = {x["id"]: x for x in c.get("/api/dashboard/store/products").json()["products"]}
    assert prods[p["id"]]["stock"] == 3
    # another product can't take the same barcode in this store
    q = add(c, "Chips", 20, 1)
    assert c.put(f"/api/dashboard/store/products/{q['id']}", json={"barcode": good}).status_code == 409
    csv_text = "name,barcode,price,stock\nSugar,,45,10\nBad row,,abc,1\nBiscuit,8901058000290,12,50\n"
    r = c.post("/api/dashboard/store/import", files={"file": ("p.csv", csv_text, "text/csv")})
    out = r.json()
    assert out["added"] == 1 and out["updated"] == 1 and out["errors"][0]["row"] == 3
    prods = {x["name"]: x for x in c.get("/api/dashboard/store/products").json()["products"]}
    assert prods["Biscuit"]["price"] == 12 and prods["Biscuit"]["stock"] == 50
    assert "name,barcode" in c.get("/api/dashboard/store/import-template").text


def test_cross_store_search_and_tenancy(app_client, store_price):
    c = app_client
    signup_store(c, "s7@example.com", "kirana-seven")
    add(c, "Toor Dal", 150, 5)
    mine = add(c, "Hidden Dal", 150, 0)      # out of stock: not shown
    c.post("/api/auth/signout")
    res = c.get("/api/public/search?q=dal&area=Kukatpally").json()["results"]
    assert res and res[0]["slug"] == "kirana-seven" and res[0]["match"] == "listed area"
    assert [i["name"] for i in res[0]["items"]] == ["Toor Dal"]
    # another store owner can't touch the first store's product
    signup_store(c, "s8@example.com", "kirana-eight")
    assert c.put(f"/api/dashboard/store/products/{mine['id']}", json={"price": 1}).status_code == 404


def test_service_business_cannot_use_store_routes(app_client):
    from tests.conftest import signup_business
    c = app_client
    signup_business(c, "svc@example.com", "svc-salon")
    assert c.get("/api/dashboard/store/products").status_code == 404
    assert c.get("/api/dashboard/state").json()["kind"] == "service"
    assert c.get("/api/public/stores/svc-salon").status_code == 404
