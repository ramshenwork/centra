"""
services/mcp/server.py
----------------------
CENTRA's MCP server: lets AI assistants (Claude, ChatGPT) find CENTRA
businesses and book appointments for their users.

Served by the main app at  POST /mcp  (MCP "streamable HTTP", stateless,
JSON responses). No login: like the public booking page, it only exposes
public information and can only create bookings.

Who is visible: businesses with a PAID plan (status active and plan not
expired), Base or Top. Drafts and expired plans are invisible.

The 5 booking tools all go through the same booking engine as the booking
page (services/booking/engine.py), so every rule applies: service interval
wins, staff hours / breaks / leave / suspensions, closures, the rolling
2-month window, deposit holds and double-booking protection.

Product stores (pickup orders): 4 more tools, search_items, get_store,
create_pickup_order and get_pickup_order, use the same code as the public
store page (services/store/search.py, services/store/pickup.py). Stores are
visible exactly as on their public page (status active, kind product).
The assistant never takes payment and never sees the pickup code or QR: it
gives the customer the order link, and everything after that happens on
CENTRA's own order page. AI orders are tagged in the logs only
(event mcp.pickup_created); the owner sees them like any other order.

Location: the assistant passes the customer's city/area as text; this
server matches it against business name, city, address and type and
returns full addresses. The assistant itself judges which is nearest
(RR's decision: no maps API for now).
"""
from __future__ import annotations

import functools
import re
import time as time_mod
from datetime import date as date_cls
from difflib import SequenceMatcher

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from sqlalchemy import select

from app_platform.config import get_settings, load_json_config
from app_platform.errors import AppError
from app_platform.logger import get_logger
from app_platform.timeutil import fmt_local, label_12h
from dbhandlers.database import session_factory, utcnow
from dbhandlers.models import Business, Service, Staff
from middlewares.rate_limit import check as rate_check
from services.booking import engine
from services.store import pickup as store_pickup
from services.store import search as store_search
from services.offers import service as offers_svc
from services.reviews.service import ratings_for

log = get_logger("mcp")

INSTRUCTIONS = """\
CENTRA lets you book appointments at independent service businesses in India
(salons, spas, fitness and makeup studios, dental, physiotherapy, skin, eye and veterinary clinics,
car detailing and car service, photography studios).

A. If the user NAMES a business ("book at Glow Salon"):
   call find_business with that name (and their area if they gave one).
   - status "found": continue with that business.
   - status "ambiguous": several businesses match; ask the user which one by reading out the areas listed
     (e.g. "Glow Salon in Madhapur or in Kukatpally?"), then use the slug of the one they pick.
   - status "not_found": say so, and offer to search near them instead (B).
B. If the user wants something NEARBY ("a haircut near me"):
   FIRST get their current location: area/locality and city (e.g. "Kukatpally, Hyderabad"). If your app gives
   you an approximate location, confirm it with the user. Then call search_businesses with it as `area`.
   Businesses that list that area come first ("match": "listed area"); suggest those first and say distances
   are estimated from addresses.

Then:
1. get_business with the chosen slug to see services (ids, durations, prices if shown), staff and closed dates.
2. check_availability with the service ids and a date (YYYY-MM-DD, India time) to get free start times.
3. BEFORE create_booking, read back the business, area, services, date, time and staff and get the user's explicit
   confirmation, plus their name, email and phone number. Never invent these details.
   If the business needs extra details (for example the customer's address for a home visit), put them in
   create_booking's `note`.
4. create_booking. Tell the user the booking code and give them the manage link (view, reschedule or cancel).
   If a deposit is required, follow the result's next_step exactly. There are two kinds:
   - "centra": a share of the bill (get_business deposit.percent) paid online to CENTRA. The user opens the manage link within {HOLD} minutes and pays
     there (UPI, card, netbanking). After paying they get a 4-digit check-in PIN to tell the business on arrival.
   - "upi": paid by UPI straight to the business: give the user the UPI details from the result (upi_link opens
     PhonePe / Google Pay / CRED on a phone), tell them the slot is held for {HOLD} minutes, and that after paying
     they must open the manage link and tap "I've paid". The business then confirms the booking.
Offers: some businesses give a percent off the whole bill for appointments that START in a quiet-hour window.
check_availability marks those times with offer_percent; mention the offer when suggesting times.

C. Products at local stores (kirana, medical (over the counter only), stationery, bakery), ordered for PICKUP:
   - FIRST get the customer's area/locality and city, then call search_items with the item and `area`.
     Stores listing that area come first ("match": "listed area").
   - get_store with the chosen slug lists that store's products (ids, prices, how many are available) and
     how payment works there. Use `query` to narrow a long list (e.g. "biscuits").
   - BEFORE create_pickup_order, read back the store, the items with quantities, the estimated total and the
     customer's name, email and phone, and get their explicit confirmation. Only use product ids returned by
     search_items or get_store; never invent them.
   - create_pickup_order returns the order code and the ORDER LINK: give both to the customer and follow the
     result's next_step. The store accepts within a few minutes and may lower quantities (the total can only
     go down). Payment, the pickup QR and cancelling all happen on the order link; you never take payment.
   - get_pickup_order with the order link tells the customer where their order stands and what to do next.

All times are 24-hour HH:MM in India time (Asia/Kolkata). Bookings can be made up to 2 months ahead.
Only use information returned by these tools; if something is not listed, say you don't know.
"""


def _visible_query(now):
    return select(Business).where(
        Business.status == "active", Business.slug.is_not(None), Business.kind == "service",
        Business.plan_active_until.is_not(None), Business.plan_active_until > now,
    )


def _visible_business(db, slug: str, now) -> Business:
    biz = db.scalars(_visible_query(now).where(Business.slug == (slug or "").strip().lower())).first()
    if biz is None:
        raise ToolError(f"No bookable CENTRA business found with slug '{slug}'. Use search_businesses first.")
    return biz


def _parse_date(value: str) -> date_cls:
    v = (value or "").strip()
    try:
        return date_cls.fromisoformat(v)
    except ValueError:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
            raise ToolError(f"{v} isn't a real calendar date. Check the day and the month.")
        raise ToolError("Dates must be in YYYY-MM-DD format, e.g. 2026-10-28.")


def _service_ids(service_ids) -> list[int]:
    """Numeric ids, each at most once (repeats used to be dropped silently)."""
    try:
        ids = [int(x) for x in (service_ids or [])]
    except (TypeError, ValueError):
        raise ToolError("service_ids must be a list of numeric service ids from get_business.")
    repeated = sorted({i for i in ids if ids.count(i) > 1})
    if repeated:
        raise ToolError(f"Service id(s) {', '.join(map(str, repeated))} listed more than once. A service can appear "
                        "once per booking; to book the same service twice, make two bookings.")
    return ids


def _hours_text(minutes: int) -> str:
    h, m = divmod(int(minutes), 60)
    return f"{h} h {m} min" if h and m else (f"{h} h" if h else f"{m} min")


def _explain(db, biz: Business, err: AppError, ids: list[int], d: date_cls) -> str:
    """Agent-friendly detail for the engine's customer-worded errors."""
    if err.code == "service_unavailable":
        rows = {s.id: s for s in db.scalars(select(Service).where(Service.id.in_(ids))).all()} if ids else {}
        why = []
        for i in ids:
            sv = rows.get(i)
            if sv is None or sv.business_id != biz.id:
                why.append(f"{i} is not a service of {biz.name}")
            elif not sv.shown:
                why.append(f"{i} ({sv.name}) is hidden by the business")
            elif engine.suspended_on(sv, d):
                why.append(f"{i} ({sv.name}) is not offered on {d.isoformat()}")
        if why:
            return "These services can't be booked: " + "; ".join(why) + ". Use the service ids from get_business."
    if err.code == "bad_staff":
        staff = [st for st in db.scalars(select(Staff).where(Staff.business_id == biz.id, Staff.shown.is_(True))
                                         .order_by(Staff.id)).all() if not engine.suspended_on(st, d)]
        valid = ", ".join(f"'{st.id}' ({st.name})" for st in staff)
        return (f"That staff id isn't valid for {biz.name}. Valid staff ids: {valid}, or 'any'." if staff else
                f"{biz.name} has no staff to choose from; use 'any'.")
    return err.message


def _norm(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", (text or "").lower().replace("&", " and ")).split())


def name_score(query: str, name: str) -> float:
    """How well a customer's spelling of a name matches a business name (0..1). Forgives typos and partials."""
    q, n = _norm(query), _norm(name)
    if not q or not n:
        return 0.0
    if q == n:
        return 1.0
    if q in n or n in q:
        return 0.9
    ratio = SequenceMatcher(None, q, n).ratio()
    qt, nt = set(q.split()), set(n.split())
    tokens = len(qt & nt) / len(qt)
    fuzzy_tokens = sum(1 for w in qt if any(SequenceMatcher(None, w, x).ratio() >= 0.8 for x in nt)) / len(qt)
    if fuzzy_tokens == 1.0:
        return max(ratio, 0.9)  # every word the customer said is in the name (typos allowed)
    return max(ratio, 0.85 * tokens, 0.8 * fuzzy_tokens)


NAME_MATCH = 0.72


def _area_tokens(area: str) -> list[str]:
    return [t for t in _norm(area).split() if len(t) > 2]


AREA_FUZZY = 0.9


def _close(a: str, b: str) -> bool:
    """Same word, or a near-miss spelling of a longer word (Kukatpali ~ Kukatpally)."""
    return a == b or (len(a) >= 5 and len(b) >= 5 and SequenceMatcher(None, a, b).ratio() >= AREA_FUZZY)


def _place_hit(local: list[str], places: list[str]) -> bool:
    """Do the customer's area words point at one of these (normalised) place strings?"""
    if any(t in " | ".join(places) for t in local):
        return True
    words = {w for p in places for w in p.split()}
    if any(_close(t, w) for t in local for w in words):
        return True
    compact = "".join(local)  # "banjara hills" and "banjarahills" are the same place
    for p in places:
        pc = p.replace(" ", "")
        if len(compact) >= 5 and len(pc) >= 5 and (compact in pc or pc in compact or _close(compact, pc)):
            return True
    return False


def area_match(biz: Business, area: str) -> str:
    """'listed area' (one of the owner's chosen areas) > 'address' > 'same city' > ''."""
    tokens = _area_tokens(area)
    if not tokens:
        return ""
    city = _norm(biz.city)
    local = [t for t in tokens if t != city]
    if not local:  # the customer gave only the city
        return "same city" if city else ""
    listed = [_norm(a) for a in (biz.areas or []) if _norm(a)]
    if listed and _place_hit(local, listed):
        return "listed area"
    if _place_hit(local, [_norm(biz.address)]):
        return "address"
    if city and any(t == city or t in city for t in tokens):
        return "same city"
    return ""


def _synonyms() -> dict[str, list[str]]:
    """shared/config/search_synonyms.json: everyday word -> catalog words. Missing or broken file = no synonyms."""
    try:
        data = load_json_config("search_synonyms")
    except Exception:  # noqa: BLE001  (a bad hand edit must not break search)
        log.warning("search_synonyms.json missing or invalid; searching without synonyms")
        return {}
    out: dict[str, list[str]] = {}
    for key, vals in (data or {}).items():
        if key.startswith("_") or not isinstance(vals, list):
            continue
        out[_norm(key)] = [w for v in vals for w in _norm(str(v)).split()]
    return out


def _word_hit(word: str, words: set[str]) -> bool:
    """Whole-word match. 4+ letter words may also match a word start ('dent' -> 'dental', 'haircuts' ->
    'haircut'), but never the middle of a word, so 'car' no longer matches 'healthcare'."""
    if word in words:
        return True
    if len(word) < 4:
        return False
    return any(len(x) >= 4 and (x.startswith(word) or (word.startswith(x) and len(x) >= len(word) - 1))
               for x in words)


def _logged(fn):
    """One log line per tool call: tool name, outcome (ok / tool_error / crash) and time taken.
    Arguments are not logged (they hold customer names, emails and phone numbers)."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        start, outcome = time_mod.perf_counter(), "ok"
        try:
            return fn(*args, **kwargs)
        except ToolError as e:
            outcome = "tool_error"
            log.info("mcp tool %s refused: %s", fn.__name__, e,
                     extra={"event": "mcp.tool_refused", "tool": fn.__name__})
            raise
        except Exception:
            outcome = "crash"
            log.exception("mcp tool %s crashed", fn.__name__, extra={"event": "mcp.tool_crash", "tool": fn.__name__})
            raise
        finally:
            log.info("mcp tool %s %s", fn.__name__, outcome,
                     extra={"event": "mcp.tool", "tool": fn.__name__, "outcome": outcome,
                            "ms": round((time_mod.perf_counter() - start) * 1000)})
    return wrapper


def _limit(bucket: str, limit: int, per: int) -> None:
    try:
        rate_check(f"mcp:{bucket}", limit, per)
    except AppError:
        raise ToolError("Too many requests right now. Please wait a minute and try again.")


def _summary(biz: Business) -> dict:
    s = get_settings()
    return {
        "slug": biz.slug, "name": biz.name, "type": biz.business_type, "category": biz.category,
        "area": (biz.areas or [biz.city])[0], "search_areas": biz.areas or [],
        "address": engine.full_address(biz), "city": biz.city, "phone": biz.phone,
        "hours": f"{label_12h(biz.open_time)} – {label_12h(biz.close_time)}",
        "open_days": biz.working_days or [], "booking_page": f"{s.base_url}/{biz.slug}",
    }


def _ratings_text(r: dict | None) -> dict:
    """Customer star ratings (1-5), only from verified customers who visited, sent a private link afterwards."""
    if not r or not r.get("count"):
        return {"count": 0, "note": "No ratings yet."}
    return {"count": r["count"], "overall": r["overall"], "started_on_time": r["onTime"],
            "valued_customers_time": r["valued"], "honoured_booking": r["honoured"],
            "would_book_again": r["again"],
            "note": "Average stars out of 5 from customers who verified their phone and visited."}


# ------------------------------------------------------------------ product stores (pickup)
STORE_PRODUCTS_SHOWN = 60
PAY_TEXT = {
    "shop": "Pay at the store when collecting.",
    "upi": "After the store accepts, pay by UPI straight to the store from the order link, then tap \"I've paid\".",
    "centra": "After the store accepts, pay online on the order link (UPI, card, netbanking).",
}
CLOSE_TEXT = {"not_accepted": "the store didn't accept it in time", "not_paid": "it wasn't paid in time",
              "not_collected": "it wasn't collected in time"}


def _store_for(db, slug: str) -> Business:
    """Same rule as the public store page: an active product store."""
    biz = db.scalars(select(Business).where(Business.slug == (slug or "").strip().lower())).first()
    if biz is None or biz.status != "active" or biz.kind != "product":
        raise ToolError(f"No CENTRA store found with slug '{slug}'. Use search_items first.")
    return biz


def _item(p: dict) -> dict:
    return {"product_id": p["id"], "item": p["label"], "category": p["category"], "price_inr": p["price"],
            "available": p["available"]}


def _order_token(order_link: str) -> str:
    raw = (order_link or "").strip()
    m = re.search(r"[?&]token=([^&#\s]+)", raw)
    from urllib.parse import unquote
    return unquote(m.group(1)) if m else raw


def _when(iso_dt) -> str:
    return fmt_local(iso_dt) if iso_dt else ""


def _pickup_status(o) -> tuple[str, str]:
    """(plain status, what the customer does next) for an order."""
    s = get_settings()
    st, pay = o.status, o.pay_status
    if st == "requested":
        return ("Waiting for the store to accept",
                f"The store accepts by {_when(o.accept_by)} (India time) and may lower quantities if something is "
                "short. Watch the order link.")
    if st in ("accepted", "ready"):
        ready = " The order is packed and ready." if st == "ready" else ""
        if o.pay_mode in ("upi", "centra") and pay == "pending":
            how = "by UPI to the store, then tap \"I've paid\"" if o.pay_mode == "upi" else "online"
            return ("Accepted: waiting for payment",
                    f"Pay ₹{o.total_paise / 100:,.2f} {how} on the order link by {_when(o.pay_by)} (India time), or "
                    f"the order is cancelled.{ready}")
        if pay == "claimed":
            return ("Accepted: UPI payment being checked by the store",
                    f"Collect by {_when(o.collect_by)} (India time): show the pickup QR from the order link at the "
                    f"counter.{ready}")
        paid = "Paid. " if pay == "paid" else f"Pay ₹{o.total_paise / 100:,.2f} at the store. "
        return ("Accepted: ready to collect" if st == "ready" or pay == "paid" or o.pay_mode == "shop" else "Accepted",
                f"{paid}Collect by {_when(o.collect_by)} (India time): show the pickup QR from the order link at "
                f"the counter.{ready}")
    if st == "collected":
        return "Collected", "Nothing to do: the order was handed over."
    if st == "declined":
        return "Declined by the store", f"The store couldn't fill it ({o.close_reason}). Try another store."
    if st == "cancelled":
        return "Cancelled", "Nothing to do."
    if st == "expired":
        why = CLOSE_TEXT.get(o.close_reason, o.close_reason)
        money = " The online payment was refunded." if pay == "refunded" else ""
        return "Expired", f"The order closed because {why}.{money}"
    return st, ""


def _pickup_result(db, biz: Business, o, token: str) -> dict:
    v = store_pickup.customer_view(db, biz, o)
    status, next_step = _pickup_status(o)
    lines = []
    for i in v["items"]:
        line = {"item": i["name"], "price_inr": i["price"], "qty_ordered": i["requested"]}
        if o.status == "collected":
            line["qty_handed_over"] = i["collected"]
        elif o.status in ("accepted", "ready") or (o.status in ("cancelled", "expired") and o.accepted_at):
            line["qty_confirmed_by_store"] = i["accepted"]
        lines.append(line)
    out = {"order_code": o.code, "status": status, "store": biz.name, "store_slug": biz.slug,
           "address": v["store"]["address"], "store_phone": biz.phone, "items": lines,
           "total_inr": o.total_paise / 100, "payment": PAY_TEXT.get(o.pay_mode, ""),
           "payment_status": v["payLabel"], "order_link": f"{get_settings().base_url}/pickup?token={token}",
           "next_step": next_step}
    if o.status in ("collected",) and o.paid_paise > o.total_paise:
        out["refund_inr"] = (o.paid_paise - o.total_paise) / 100
    return out


def build_server() -> MCPServer:
    instructions = INSTRUCTIONS.replace("{HOLD}", str(get_settings().booking_hold_minutes))  # BOOKING_HOLD_MINUTES
    mcp = MCPServer(name="CENTRA", title="CENTRA bookings and pickup", version="1.0.0", instructions=instructions,
                    website_url=get_settings().base_url)

    @mcp.tool(description="Find bookable CENTRA businesses NEAR the customer. `area` is REQUIRED: the customer's "
                          "current area/locality and city (ask them first). `query` is optional free text: a service "
                          "or type such as 'haircut', 'salon', 'spa', 'dental', 'car detailing', 'photography'. "
                          "If the customer names a specific business, use find_business instead.")
    @_logged
    def search_businesses(area: str = "", query: str = "", limit: int = 10) -> dict:
        _limit("search", 120, 60)
        now = utcnow()
        limit = max(1, min(int(limit or 10), 25))
        if not _area_tokens(area):
            return {"businesses": [], "count": 0, "needs_location": True,
                    "note": "Ask the customer for their current area/locality and city, then search again with it "
                            "as `area`. If they named a specific business, use find_business."}
        words = [w for w in _norm(query).split() if len(w) > 1]
        syn = _synonyms() if words else {}
        wanted = [{w, *syn.get(w, [])} for w in words]  # each search word with its synonyms
        rank = {"listed area": 0, "address": 1, "same city": 2}
        with session_factory()() as db:
            rows = db.scalars(_visible_query(now)).all()
            extra: dict[int, list[str]] = {}  # service names and staff roles, per business
            if words and rows:
                ids = [b.id for b in rows]
                for bid, name in db.execute(select(Service.business_id, Service.name).where(
                        Service.business_id.in_(ids), Service.shown.is_(True))).all():
                    extra.setdefault(bid, []).append(_norm(name))
                for bid, role in db.execute(select(Staff.business_id, Staff.role).where(
                        Staff.business_id.in_(ids), Staff.shown.is_(True))).all():
                    extra.setdefault(bid, []).append(_norm(role))
            found = []
            for b in rows:
                where = area_match(b, area)
                if not where:
                    continue
                hits = 0
                if words:
                    hay = set(" ".join([_norm(b.name), _norm(b.business_type), _norm(b.category)]
                                       + extra.get(b.id, [])).split())
                    hits = sum(1 for alts in wanted if any(_word_hit(a, hay) for a in alts))
                    if not hits:
                        continue
                found.append((rank[where], -hits, where, b))
            found.sort(key=lambda x: (x[0], x[1]))  # nearest first, then most search words matched
            top = found[:limit]
            scores = ratings_for(db, [b.id for _, _, _, b in top])
            out = [{**_summary(b), "ratings": _ratings_text(scores.get(b.id)), "match": where,
                    "offers": [o["label"] for o in (offers_svc.view(x) for x in offers_svc.offers_of(db, b.id))]}
                   for _, _, where, b in top]
        log.info("mcp search results=%s", len(out))
        return {"businesses": out, "count": len(out),
                "area_matched": any(x["match"] != "same city" for x in out),
                "note": "Suggest 'listed area' matches first; use the addresses to judge which is nearest." if out else
                        "No CENTRA businesses found for that area. Try a nearby area, the city name, or another service."}

    @mcp.tool(description="Find a business the customer NAMED (spelling mistakes and partial names are fine). "
                          "Optionally pass the customer's `area` to narrow it down. Returns status 'found', "
                          "'ambiguous' (ask the customer which area) or 'not_found'.")
    @_logged
    def find_business(name: str, area: str = "") -> dict:
        _limit("find", 120, 60)
        now = utcnow()
        with session_factory()() as db:
            rows = db.scalars(_visible_query(now)).all()
            scored = sorted(((name_score(name, b.name), b) for b in rows), key=lambda x: -x[0])
            scored = [(sc, b) for sc, b in scored if sc >= NAME_MATCH]
            if scored:
                best = scored[0][0]
                scored = [(sc, b) for sc, b in scored if sc >= best - 0.1]
            cands = [b for _, b in scored]
            narrowed = False
            if area and len(cands) > 1:
                in_area = [b for b in cands if area_match(b, area) in ("listed area", "address")]
                if in_area:
                    cands, narrowed = in_area, True
            if not cands:
                return {"status": "not_found", "note": f"No CENTRA business matches '{name}'. Offer to search near the "
                                                       "customer's location with search_businesses instead."}
            if len(cands) == 1:
                return {"status": "found", "business": _summary(cands[0])}
            matches = [_summary(b) for b in cands[:10]]
            areas = ", ".join(f"{m['name']} in {m['area']}" for m in matches)
            return {"status": "ambiguous", "matches": matches,
                    "note": f"Several businesses match{' in that area' if narrowed else ''}: {areas}. "
                            "Ask the customer which one (by area) and use its slug."}

    @mcp.tool(description="Get one business's services (use the ids when checking availability or booking), "
                          "durations, prices (only if the business shows them), staff, opening hours, closed "
                          "dates in the booking window and deposit/cancellation rules.")
    @_logged
    def get_business(slug: str) -> dict:
        _limit("business", 120, 60)
        now = utcnow()
        from services.booking.router import public_business

        with session_factory()() as db:
            biz = _visible_business(db, slug, now)
            data = public_business(db, biz, now)
            shifts = {st.id: st for st in db.scalars(select(Staff).where(Staff.business_id == biz.id)).all()}
            db.commit()
        staff = []
        for s in data["staff"]:
            entry = {"id": str(s["id"]), "name": s["name"], "role": s["role"]}
            st = shifts.get(s["id"]) if s["id"] != "any" else None
            if st is not None:  # shifts and breaks explain gaps in the free times
                entry.update(working_days=st.working_days or [], hours=f"{st.start_time}–{st.end_time}",
                             break_time=(f"{st.break_start}–{st.break_end}" if st.break_start and st.break_end
                                         else None))
            staff.append(entry)
        if data["depositMode"] == "centra":
            deposit = {"required": True, "kind": "centra", "percent": data["depositPercent"],
                       "paid_to": "CENTRA, online", "goes_to_business": "when the customer checks in with their PIN",
                       "full_refund_if_cancelled_minutes_before": data["lateCancelMinutes"]}
        elif data["depositEnabled"]:
            deposit = {"required": True, "kind": "upi", "percent": data["depositPercent"],
                       "full_refund_if_cancelled_hours_before": data["refundWindowHours"]}
        else:
            deposit = {"required": False}
        return {
            **_summary(biz),
            "services": [{"id": s["id"], "name": s["name"], "minutes": s["minutes"], "price_inr": s["price"]}
                         for s in data["services"]],
            "prices_shown": data["prices"], "multiple_services_per_booking": data["allowMultiple"],
            "staff": staff,
            "booking_window": data["window"], "closed_dates": data["closedDates"],
            "deposit": deposit,
            "policies": data["terms"],
            "ratings": _ratings_text(data["ratings"]),
            "offers": [{"percent": o["percent"], "days": o["days"], "from": o["start"], "until": o["end"],
                        "applies_to": "the whole bill, when the appointment starts in this window"}
                       for o in data["offers"]],
        }

    @mcp.tool(description="Free start times for the chosen services on a date (YYYY-MM-DD, India time). "
                          "staff is a staff id from get_business, or 'any'. Times are 24-hour HH:MM.")
    @_logged
    def check_availability(slug: str, service_ids: list[int], date: str, staff: str = "any") -> dict:
        _limit("availability", 120, 60)
        now = utcnow()
        d = _parse_date(date)
        ids = _service_ids(service_ids)
        with session_factory()() as db:
            biz = _visible_business(db, slug, now)
            try:
                data = engine.availability(db, biz, ids, str(staff or "any"), d, now)
            except AppError as e:
                raise ToolError(_explain(db, biz, e, ids, d))
            db.commit()
        if data.get("outside_window"):
            lo, hi = engine.window(now)
            return {"date": d.isoformat(), "slots": [], "note": engine.outside_window_message(d, lo, hi)}
        if data.get("closed"):
            return {"date": d.isoformat(), "slots": [], "note": "The business is closed on this date."}
        slots = data["slots"]
        if data.get("too_long"):
            who = "this staff member's" if str(staff or "any") != "any" else "the"
            note = (f"These services take {_hours_text(data['duration_min'])} in total, but {who} longest "
                    f"uninterrupted working period here is {_hours_text(data['longest_window_min'])} (shifts and "
                    "breaks split the day), so this can't be booked online on any day. Suggest the customer "
                    "contacts the business directly, or books fewer services at once.")
        else:
            note = "" if slots else ("This staff member is unavailable on this date; try 'any' or another date."
                                     if str(staff) != "any" else "No free times on this date; try another day.")
        return {"date": d.isoformat(), "slots": [{"time": s["time"], "label": s["label"], "period": s["period"],
                                                  **({"offer_percent": s["offer"]} if s.get("offer") else {})}
                                                 for s in slots], "note": note}

    @mcp.tool(description="Book an appointment. Only call after the user has confirmed the business, services, "
                          "date, time and staff, and given their name, email and phone. date is YYYY-MM-DD and "
                          "time is HH:MM (24-hour, India time) and must be one of the times from "
                          "check_availability. Returns the booking code and a manage link for the customer.")
    @_logged
    def create_booking(slug: str, service_ids: list[int], date: str, time: str, customer_name: str,
                       customer_email: str, customer_phone: str, staff: str = "any", note: str = "") -> dict:
        _limit("book", 30, 600)
        now = utcnow()
        d = _parse_date(date)
        ids = _service_ids(service_ids)
        s = get_settings()
        with session_factory()() as db:
            biz = _visible_business(db, slug, now)
            nb = engine.NewBooking(service_ids=ids, staff=str(staff or "any"), date=d,
                                   time=(time or "").strip(), name=customer_name, email=customer_email,
                                   phone=customer_phone, note=(note or "")[:500], source="ai")
            try:
                b, token = engine.create_booking(db, biz, nb, now)
                payment = engine.after_create(db, biz, b, token, now)
            except AppError as e:
                db.rollback()
                raise ToolError(_explain(db, biz, e, ids, d))
            view = engine.booking_public_view(db, biz, b)
            db.commit()
        log.info("mcp booking created business=%s booking=%s status=%s", biz.id, view["code"], view["status"],
                 extra={"event": "mcp.booking_created", "business_id": biz.id, "booking": view["code"]})
        result = {
            "booking_code": view["code"], "status": view["status_label"], "business": biz.name,
            "address": engine.full_address(biz), "business_phone": biz.phone,
            "date": view["date"], "time": view["time"], "time_label": label_12h(view["time"]),
            "staff": view["staff"], "services": [x["name"] for x in view["services"]],
            "manage_link": f"{s.base_url}/manage?token={token}",
        }
        if view["discount_percent"]:
            result["offer"] = (f"{view['discount_percent']}% off the whole bill (quiet-hour offer)"
                               + (f"; bill after the offer ₹{view['total']:,.2f}" if biz.show_pricing else ""))
        if payment and payment.get("method") == "razorpay":
            result["deposit_due_inr"] = payment["amount"] / 100
            result["deposit_kind"] = "centra"
            result["next_step"] = (f"Pay ₹{payment['amount'] / 100:,.2f} now ({payment['percent']}%) to CENTRA to hold "
                                   f"the slot: the customer opens the manage link within {s.booking_hold_minutes} minutes and pays there. "
                                   f"It goes to {biz.name} when they arrive and tell the business their check-in PIN "
                                   "(shown on the manage page and in the confirmation email after paying). Full refund "
                                   f"if they cancel at least {payment['late_cancel_minutes']} minutes before, or if "
                                   f"{biz.name} cancels. No refund if they cancel later or don't come. Pay the rest "
                                   f"(₹{payment['rest_inr']:,.2f}) at {biz.name}. Not confirmed until paid.")
        elif payment:
            result["deposit_due_inr"] = payment["amount"] / 100
            result["deposit_upi"] = {"upi_id": payment["upi_id"], "payee": payment["payee"],
                                     "note": payment["note"], "upi_link": payment["upi_link"]}
            result["next_step"] = (f"A deposit of ₹{payment['amount'] / 100:,.2f} is required, paid by UPI straight to "
                                   f"{payment['payee']} ({payment['upi_id']}). The slot is held for {s.booking_hold_minutes} minutes. The "
                                   "customer pays in any UPI app (upi_link opens it on a phone), then opens the "
                                   "manage link and taps \"I've paid\". The business confirms once the money "
                                   "arrives; until then the booking is not confirmed.")
        else:
            result["next_step"] = "Confirmed. The customer can view, reschedule or cancel with the manage link."
        return result

    # ---------------------------------------------------------------- product stores (pickup)
    @mcp.tool(description="Find local CENTRA STORES (kirana / grocery, medical (over the counter only), stationery, "
                          "bakery) that have an item IN STOCK NOW, for pickup. `item` is what the customer wants "
                          "(e.g. 'toor dal', 'parle g', 'notebook', 'cake'). `area` is REQUIRED: the customer's "
                          "current area/locality and city (ask them first). Returns stores with matching items, "
                          "product ids, prices and how many are available.")
    @_logged
    def search_items(item: str, area: str = "", city: str = "") -> dict:
        _limit("store-search", 60, 60)
        if not _area_tokens(area) and not (city or "").strip():
            return {"stores": [], "count": 0, "needs_location": True,
                    "note": "Ask the customer for their current area/locality and city, then search again with it "
                            "as `area`."}
        with session_factory()() as db:
            res = store_search.search_items(db, item or "", area=area or "", city=city or "")
        base = get_settings().base_url
        stores = [{"slug": r["slug"], "name": r["name"], "areas": r["areas"], "address": r["address"],
                   "hours": r["hours"], "match": r["match"] or "other area", "store_page": f"{base}/{r['slug']}",
                   "items": [_item(p) for p in r["items"]]} for r in res["results"]]
        log.info("mcp store search results=%s", len(stores))
        return {"stores": stores, "count": len(stores),
                "note": ("Suggest 'listed area' stores first; use the addresses to judge which is nearest. Use "
                         "get_store to see a store's full list." if stores else
                         "No CENTRA store has that item in stock right now. Try a simpler name (e.g. 'dal' instead "
                         "of a brand), a nearby area, or the city.")}

    @mcp.tool(description="One store's products for pickup: product ids, prices, how many are available now, and "
                          "how payment works at this store. Optional `query` narrows the list (e.g. 'biscuits', "
                          f"'milk'); at most {STORE_PRODUCTS_SHOWN} products are returned.")
    @_logged
    def get_store(slug: str, query: str = "") -> dict:
        _limit("store-view", 60, 60)
        s = get_settings()
        with session_factory()() as db:
            biz = _store_for(db, slug)
            store_pickup.expire_due(db, utcnow(), biz.id)
            db.commit()
            page = store_search.store_page(db, biz, store_pickup.pay_mode(biz), s)
        words = [w for w in " ".join((query or "").lower().split()).split() if len(w) >= 2]
        prods = [p for p in page["products"] if p["available"] > 0]
        if words:
            prods = [p for p in prods if all(w in f"{p['label']} {p['category']}".lower() for w in words)]
        shown = prods[:STORE_PRODUCTS_SHOWN]
        out = {"slug": page["slug"], "name": page["name"], "type": page["type"], "address": page["address"],
               "areas": page["areas"], "phone": page["phone"], "open_days": page["days"], "hours": page["hours"],
               "payment": PAY_TEXT.get(page["payMode"], ""),
               "rules": (f"The store accepts within {s.pickup_accept_minutes} minutes and may lower quantities. "
                         + (f"Pay within {s.pickup_pay_minutes} minutes of acceptance. " if page["payMode"] != "shop"
                            else "") + f"Collect within {s.pickup_collect_hours} hours."),
               "categories": page["categories"], "products": [_item(p) for p in shown],
               "store_page": f"{s.base_url}/{page['slug']}"}
        if len(prods) > len(shown):
            out["note"] = (f"{len(prods)} products match; only {len(shown)} are listed. Use `query` to narrow "
                           "(an item name or a category above).")
        elif not prods:
            out["note"] = "Nothing matching is available at this store right now."
        return out

    @mcp.tool(description="Place a PICKUP order at a store. Only call after the customer has confirmed the store, "
                          "the items and quantities and the estimated total, and given their name, email and phone. "
                          "`items` is a list of {product_id, qty} using ids from search_items / get_store. Returns "
                          "the order code and the order link the customer uses to follow, pay, see the pickup QR or "
                          "cancel.")
    @_logged
    def create_pickup_order(slug: str, items: list[dict], customer_name: str, customer_email: str,
                            customer_phone: str, note: str = "") -> dict:
        _limit("pickup-order", 30, 600)
        lines = []
        for ln in items or []:
            if not isinstance(ln, dict):
                raise ToolError("Each item must be {product_id, qty}.")
            lines.append({"product_id": ln.get("product_id"), "qty": ln.get("qty", 1)})
        with session_factory()() as db:
            biz = _store_for(db, slug)
            try:
                o, token = store_pickup.create_order(db, biz, lines, customer_name, customer_phone, customer_email,
                                                     (note or "")[:300], utcnow())
            except AppError as e:
                db.rollback()
                raise ToolError(e.message)
            db.commit()
            db.refresh(o)
            result = _pickup_result(db, biz, o, token)
        log.info("mcp pickup order created business=%s order=%s", biz.id, o.code,
                 extra={"event": "mcp.pickup_created", "source": "ai", "business_id": biz.id, "order": o.code})
        result["total_inr_estimate"] = result.pop("total_inr")
        result["next_step"] = (f"{result['next_step']} {result['payment']} Give the customer the order code and the "
                               "order link: they follow the order, pay (if needed), show the pickup QR and can cancel "
                               "there.")
        return result

    @mcp.tool(description="Where a pickup order stands, from the customer's order link (or its token): status, "
                          "items (with any quantities the store lowered), total, payment status and what to do "
                          "next. Never returns the pickup code: the customer sees it on the order link.")
    @_logged
    def get_pickup_order(order_link: str) -> dict:
        _limit("pickup-status", 60, 600)
        token = _order_token(order_link)
        with session_factory()() as db:
            try:
                o = store_pickup.order_by_token(db, token)
            except AppError as e:
                raise ToolError(e.message)
            biz = db.get(Business, o.business_id)
            if biz is None:
                raise ToolError("This order link isn't valid.")
            store_pickup.expire_due(db, utcnow(), biz.id)
            db.commit()
            db.refresh(o)
            return _pickup_result(db, biz, o, token)

    return mcp


def transport_security() -> TransportSecuritySettings:
    """Only accept requests addressed to our own host (protects against DNS rebinding)."""
    from urllib.parse import urlparse

    host = urlparse(get_settings().base_url).netloc
    hosts = {host, "localhost:*", "127.0.0.1:*", "testserver"}
    origins = {get_settings().base_url, "https://claude.ai", "https://chatgpt.com", "https://chat.openai.com",
               "http://localhost:*", "http://127.0.0.1:*"}
    return TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=sorted(hosts),
                                     allowed_origins=sorted(origins))
