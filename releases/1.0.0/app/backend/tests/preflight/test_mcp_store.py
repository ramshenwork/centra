"""MCP (AI assistant) store tools: item search, store view, pickup order, order status. SQLite + mock payments."""
import logging

from fastapi.testclient import TestClient

from tests.conftest import signup_business
from tests.preflight.test_mcp import call
from tests.preflight.test_store import add, signup_store, store_price  # noqa: F401  (store_price is a fixture)


def _owner_orders(app_client):
    return app_client.get("/api/dashboard/store/pickups").json()["orders"]


def test_search_needs_location_and_ranks_area(app_client, store_price):
    signup_store(app_client, "m1@example.com", "mcp-kirana")
    rice = add(app_client, "Sona Rice", 60, 5)
    add(app_client, "Out Rice", 50, 0)                       # no stock: never offered
    with TestClient(app_client.app) as c:
        err, res = call(c, "search_items", item="rice")
        assert not err and res["needs_location"] and res["count"] == 0
        err, res = call(c, "search_items", item="rice", area="Kukatpally, Hyderabad")
        assert not err and res["count"] == 1
        st = res["stores"][0]
        assert st["slug"] == "mcp-kirana" and st["match"] == "listed area"
        assert [i["product_id"] for i in st["items"]] == [rice["id"]] and st["items"][0]["available"] == 5
        err, res = call(c, "search_items", item="zzzz", area="Kukatpally")
        assert not err and res["count"] == 0 and "No CENTRA store" in res["note"]


def test_get_store_caps_and_query(app_client, store_price):
    signup_store(app_client, "m2@example.com", "mcp-big")
    for n in range(63):
        add(app_client, f"Item {n:02d}", 10 + n, 3)
    add(app_client, "Glucose Biscuits", 10, 9)
    with TestClient(app_client.app) as c:
        err, st = call(c, "get_store", slug="mcp-big")
        assert not err and len(st["products"]) == 60 and "64 products match" in st["note"]
        assert st["payment"].startswith("Pay at the store") and "accepts within 15 minutes" in st["rules"]
        err, st = call(c, "get_store", slug="mcp-big", query="biscuits")
        assert not err and [p["item"] for p in st["products"]] == ["Glucose Biscuits"] and "note" not in st
        err, msg = call(c, "get_store", slug="nope")
        assert err and "No CENTRA store" in msg


def test_create_order_status_and_handover(app_client, store_price, caplog):
    signup_store(app_client, "m3@example.com", "mcp-shop")
    dal = add(app_client, "Toor Dal", 165, 2)
    tea = add(app_client, "Tea", 140, 4)
    with TestClient(app_client.app) as c:
        err, msg = call(c, "create_pickup_order", slug="mcp-shop", items=[{"product_id": dal["id"], "qty": 3}],
                        customer_name="Asha", customer_email="asha@y.com", customer_phone="9876500000")
        assert err and "Only 2 of Toor Dal" in msg                    # stock checked, nothing created
        with caplog.at_level(logging.INFO):
            err, o = call(c, "create_pickup_order", slug="mcp-shop",
                          items=[{"product_id": dal["id"], "qty": 2}, {"product_id": tea["id"], "qty": 1}],
                          customer_name="Asha", customer_email="asha@y.com", customer_phone="9876500000",
                          note="please pack well")
        assert not err and o["order_code"].startswith("PK-") and o["status"] == "Waiting for the store to accept"
        assert o["total_inr_estimate"] == 470 and "/pickup?token=" in o["order_link"]
        assert "Pay at the store" in o["next_step"]
        assert any(getattr(r, "event", "") == "mcp.pickup_created" and getattr(r, "source", "") == "ai"
                   for r in caplog.records)
        # the owner sees it like any other order
        od = next(x for x in _owner_orders(app_client) if x["code"] == o["order_code"])
        assert od["status"] == "requested" and od["note"] == "please pack well"
        err, s1 = call(c, "get_pickup_order", order_link=o["order_link"])
        assert not err and s1["status"] == "Waiting for the store to accept"
        # owner lowers dal to 1 and accepts
        dal_item = next(i for i in od["items"] if i["name"].startswith("Toor"))
        app_client.post(f"/api/dashboard/store/pickups/{od['id']}/accept",
                        json={"lines": [{"item_id": dal_item["id"], "qty": 1}]})
        token = o["order_link"].split("token=")[1]
        err, s2 = call(c, "get_pickup_order", order_link=token)          # a bare token works too
        assert not err and s2["status"] == "Accepted: ready to collect" and s2["total_inr"] == 305
        assert {l["item"]: l.get("qty_confirmed_by_store") for l in s2["items"]}["Toor Dal"] == 1
        pin = app_client.get(f"/api/public/pickup?token={token}").json()["pickupCode"]
        assert pin not in str(s2) and "pickupQr" not in str(s2)          # the pickup code never reaches the AI
        app_client.post(f"/api/dashboard/store/pickups/{od['id']}/collect", json={"code": pin})
        err, s3 = call(c, "get_pickup_order", order_link=o["order_link"])
        assert not err and s3["status"] == "Collected" and s3["items"][0]["qty_handed_over"] >= 1
        err, msg = call(c, "get_pickup_order", order_link="https://x/pickup?token=wrong")
        assert err and "isn't valid" in msg


def test_services_and_stores_stay_apart(app_client, store_price):
    signup_business(app_client, "svc@x.com", "mcp-salon")
    app_client.post("/api/auth/signout")
    signup_store(app_client, "m4@example.com", "mcp-only-store")
    with TestClient(app_client.app) as c:
        err, msg = call(c, "get_store", slug="mcp-salon")
        assert err and "No CENTRA store" in msg
        err, msg = call(c, "get_business", slug="mcp-only-store")
        assert err and "No bookable" in msg


def test_store_tools_rate_limited(app_client, store_price):
    with TestClient(app_client.app) as c:
        results = [call(c, "get_pickup_order", order_link="bad")[1] for _ in range(61)]
        assert "Too many requests" in results[-1] and "isn't valid" in results[0]
