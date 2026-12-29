"""
services/store/pickup.py
------------------------
Pickup orders at product stores. One source of truth for the public store page, the customer's order link
and the owner's dashboard.

Flow
  customer orders (only what is available online)          -> requested   (store has PICKUP_ACCEPT_MINUTES)
  store accepts, may lower quantities ("only 1 left")       -> accepted    (units reserved; customer is told)
     pay mode "shop":   customer pays at the counter
     pay mode "upi":    customer pays the store's UPI id within PICKUP_PAY_MINUTES, taps "I've paid";
                        the owner confirms Received / Not received (CENTRA can't see UPI payments)
     pay mode "centra": customer pays online (Razorpay); the money is held (Route) until collection
  store taps "Ready" (optional)                             -> ready
  customer shows the pickup QR / code, owner scans it       -> collected   (stock and reservation go down;
     missing items can be ticked: the total drops, and the difference is refunded (online) or owed (UPI))
Side exits: declined (store), cancelled (customer / store), expired (not accepted / not paid / not collected
within PICKUP_COLLECT_HOURS). Every exit releases the reserved units.

Reserving uses one conditional UPDATE per line (stock - reserved >= qty), inside a per-store lock, so two
orders can never both get the last unit. The pickup code is derived (HMAC) from the order's secret nonce and
never stored or shown in the owner's lists; 5 wrong codes lock collection for that order.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

import segno
from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from app_platform.config import get_settings
from app_platform.errors import AppError, bad_request, conflict, not_found, too_many
from app_platform.logger import get_logger, mask_email
from app_platform.timeutil import fmt_local
from dbhandlers.models import Business, Payment, PickupItem, PickupOrder, Product
from services.auth.passwords import token_hash, validate_email
from services.booking import upi
from services.booking.engine import _business_lock, _lock_business_row
from services.payments import gateway
from services.payments.gateway import GatewayError
from services.store import catalog
from services.store.products import available, listed

log = get_logger("store.pickup")

MAX_LINES = 50
MAX_QTY = 99
MAX_CODE_TRIES = 5
HOLD_SAFETY_DAYS = 7
OPEN = ("requested", "accepted", "ready")
CLOSED = ("collected", "declined", "cancelled", "expired")
STATUS_LABELS = {"requested": "Waiting for the store", "accepted": "Accepted", "ready": "Ready for pickup",
                 "collected": "Collected", "declined": "Declined", "cancelled": "Cancelled", "expired": "Expired"}
PAY_LABELS = {"none": "Pay at the store", "pending": "Waiting for payment", "claimed": "Customer says paid: check UPI",
              "paid": "Paid", "refunded": "Refunded", "refund_due": "Refund due from the store"}
_CODE_CHARS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


def _event(name: str, o: PickupOrder, **extra) -> dict:
    return {"event": f"pickup.{name}", "business_id": o.business_id, "order": o.code, **extra}


def online_active(biz: Business) -> bool:
    return bool(get_settings().pickup_online_enabled and biz.linked_account_id)


def pay_mode(biz: Business) -> str:
    """The payment method a new order gets. Falls back to paying at the store when the chosen one can't work."""
    if biz.pickup_payment == "centra" and online_active(biz):
        return "centra"
    if biz.pickup_payment == "upi" and biz.upi_id:
        return "upi"
    return "shop"


# ------------------------------------------------------------------ secrets
def manage_token(o: PickupOrder) -> str:
    if not o.manage_nonce:
        o.manage_nonce = secrets.token_hex(16)
    raw = hmac.new(get_settings().secret_key.encode(), f"pickup|{o.code}|{o.manage_nonce}".encode(),
                   hashlib.sha256).digest()
    token = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    o.manage_token_hash = token_hash(token)
    return token


def collect_code(o: PickupOrder) -> str:
    """6-digit pickup code shown to the customer (with the QR). Derived, never stored."""
    digest = hmac.new(get_settings().secret_key.encode(), f"collect|{o.code}|{o.manage_nonce}".encode(),
                      hashlib.sha256).hexdigest()
    return f"{int(digest[:10], 16) % 1_000_000:06d}"


def qr_text(o: PickupOrder) -> str:
    return f"CENTRA-PICKUP:{o.code}:{collect_code(o)}"


def parse_scan(raw: str) -> tuple[str, str]:
    """Reads a scanned QR ("CENTRA-PICKUP:PK-ABC234:123456") or a typed "PK-ABC234 123456"."""
    text = " ".join((raw or "").strip().upper().replace(":", " ").split())
    parts = [p for p in text.split(" ") if p and p != "CENTRA-PICKUP"]
    code = next((p for p in parts if p.startswith("PK-")), "")
    pin = next((p for p in parts if p.isdigit() and len(p) == 6), "")
    if not code or not pin:
        raise bad_request("Scan the customer's pickup QR, or type the order code and the 6-digit pickup code.",
                          code="bad_scan")
    return code, pin


def order_by_token(db: Session, token: str) -> PickupOrder:
    if not token:
        raise not_found("This order link isn't valid.")
    o = db.scalars(select(PickupOrder).where(PickupOrder.manage_token_hash == token_hash(token))).first()
    if o is None:
        raise not_found("This order link isn't valid.")
    return o


def _new_code(db: Session) -> str:
    for _ in range(10):
        code = "PK-" + "".join(secrets.choice(_CODE_CHARS) for _ in range(6))
        if db.scalars(select(PickupOrder.id).where(PickupOrder.code == code)).first() is None:
            return code
    raise AppError(500, "code_gen", "Please try again.")


# ------------------------------------------------------------------ views
def _line(i: PickupItem) -> dict:
    return {"id": i.id, "name": i.name, "price": i.price_paise / 100, "requested": i.qty_requested,
            "accepted": i.qty_accepted, "collected": i.qty_collected, "productId": i.product_id}


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() + "Z" if dt else None


def owner_view(o: PickupOrder) -> dict:
    return {"id": o.id, "code": o.code, "customer": o.customer_name, "phone": o.customer_phone,
            "email": o.customer_email, "note": o.note, "status": o.status,
            "statusLabel": STATUS_LABELS.get(o.status, o.status), "payMode": o.pay_mode, "payStatus": o.pay_status,
            "payLabel": PAY_LABELS.get(o.pay_status, o.pay_status), "upiRef": o.upi_ref,
            "total": o.total_paise / 100, "paid": o.paid_paise / 100, "refund": o.refund_paise / 100,
            "requestedTotal": sum(i.price_paise * i.qty_requested for i in o.items) / 100,
            "items": [_line(i) for i in o.items], "created": _iso(o.created_at), "when": fmt_local(o.created_at),
            "acceptBy": _iso(o.accept_by), "payBy": _iso(o.pay_by), "collectBy": _iso(o.collect_by),
            "collectedAt": _iso(o.collected_at), "closeReason": o.close_reason,
            "codeLocked": o.scan_attempts >= MAX_CODE_TRIES}


def customer_view(db: Session, biz: Business, o: PickupOrder) -> dict:
    v = owner_view(o)
    v.pop("codeLocked")
    v["store"] = {"name": biz.name, "slug": biz.slug, "address": ", ".join(x for x in [biz.address, biz.city] if x),
                  "phone": biz.phone}
    collectable = o.status in ("accepted", "ready") and (o.pay_mode == "shop" or o.pay_status in ("paid", "claimed"))
    if collectable:
        v["pickupCode"] = collect_code(o)
        v["pickupQr"] = segno.make(qr_text(o), error="m").svg_data_uri(scale=5, border=2)
    if o.status == "accepted" and o.pay_mode == "upi" and o.pay_status == "pending":
        payee = biz.upi_name or biz.name
        link = upi.pay_link(biz.upi_id, payee, o.total_paise, f"CENTRA {o.code}")
        v["upi"] = {"id": biz.upi_id, "payee": payee, "link": link, "qr": upi.qr_data_uri(link),
                    "note": f"CENTRA {o.code}"}
    v["canCancel"] = o.status in OPEN
    return v


# ------------------------------------------------------------------ creating
def _clean_contact(name: str, phone: str, email: str) -> tuple[str, str, str]:
    name = " ".join((name or "").split())[:120]
    if not name:
        raise bad_request("Enter your name.")
    email = validate_email(email)
    phone = (phone or "").strip()
    digits = "".join(ch for ch in phone if ch.isdigit())
    if not 10 <= len(digits) <= 13:
        raise bad_request("Enter a valid phone number.")
    return name, phone[:32], email


def _check_rate(db: Session, biz: Business, phone: str, email: str, now: datetime) -> None:
    recent = db.scalars(select(PickupOrder.id).where(
        PickupOrder.business_id == biz.id, PickupOrder.created_at > now - timedelta(hours=1),
        or_(PickupOrder.customer_email == email, PickupOrder.customer_phone == phone))).all()
    if len(recent) >= 5:
        raise too_many("Too many orders from these details in the last hour. Please call the store.")


def create_order(db: Session, biz: Business, lines: list[dict], name: str, phone: str, email: str, note: str,
                 now: datetime) -> tuple[PickupOrder, str]:
    if biz.kind != "product" or biz.status != "active":
        raise not_found("This store isn't taking orders.")
    name, phone, email = _clean_contact(name, phone, email)
    wanted: dict[int, int] = {}
    for ln in lines or []:
        try:
            pid, qty = int(ln.get("product_id")), int(ln.get("qty"))
        except (TypeError, ValueError, AttributeError):
            raise bad_request("Something in your basket isn't valid. Please refresh the page.")
        if not 1 <= qty <= MAX_QTY:
            raise bad_request(f"You can order 1 to {MAX_QTY} of each item.")
        wanted[pid] = wanted.get(pid, 0) + qty
    if not wanted:
        raise bad_request("Your basket is empty.")
    if len(wanted) > MAX_LINES:
        raise bad_request(f"An order can have up to {MAX_LINES} different items.")
    with _business_lock(biz.id):
        _lock_business_row(db, biz.id)
        expire_due(db, now, biz.id)
        _check_rate(db, biz, phone, email, now)
        items = []
        for pid, qty in wanted.items():
            p = db.get(Product, pid)
            if p is None or p.business_id != biz.id or not listed(p):
                raise conflict("An item in your basket is no longer sold here. Please refresh the page.",
                               code="item_gone")
            if available(p) < qty:
                left = available(p)
                raise conflict(f"Only {left} of {p.name} available right now." if left else f"{p.name} just sold out.",
                               code="not_enough", product_id=p.id, available=left)
            items.append(PickupItem(product_id=p.id, name=catalog.label(p.name, p.brand, p.size)[:160],
                                    price_paise=p.price_paise, qty_requested=qty))
        o = PickupOrder(business_id=biz.id, code=_new_code(db), customer_name=name, customer_phone=phone,
                        customer_email=email, note=" ".join((note or "").split())[:300], status="requested",
                        pay_mode=pay_mode(biz), pay_status="none",
                        total_paise=sum(i.price_paise * i.qty_requested for i in items),
                        accept_by=now + timedelta(minutes=get_settings().pickup_accept_minutes))
        o.items = items
        token = manage_token(o)
        db.add(o)
        db.flush()
    from services.notifications.service import notify

    notify(db, biz, "Booking", "New pickup order",
           f"{name} · {len(items)} item{'s' if len(items) != 1 else ''} · ₹{o.total_paise / 100:,.2f} · {o.code} · "
           f"accept within {get_settings().pickup_accept_minutes} min", email_owner=True)
    _email(o, f"Order received: {biz.name}",
           [f"{biz.name} has your pickup order {o.code}. They'll accept it within "
            f"{get_settings().pickup_accept_minutes} minutes.", "", _items_text(o, "requested"), "",
            f"Track or cancel: {_link(token)}"])
    log.info("pickup order created business=%s order=%s customer=%s", biz.id, o.code, mask_email(email),
             extra=_event("created", o, lines=len(items), total_paise=o.total_paise, pay_mode=o.pay_mode))
    return o, token


# ------------------------------------------------------------------ reserving
def _reserve(db: Session, biz_id: int, product_id: int, qty: int) -> bool:
    res = db.execute(update(Product).where(
        Product.id == product_id, Product.business_id == biz_id, Product.active.is_(True),
        Product.stock_qty - Product.reserved_qty >= qty,
    ).values(reserved_qty=Product.reserved_qty + qty).execution_options(synchronize_session=False))
    return res.rowcount == 1


def _release(db: Session, o: PickupOrder) -> None:
    """Gives back every unit an order still holds (accepted, not collected)."""
    if o.status not in ("accepted", "ready"):
        return
    for i in o.items:
        if i.product_id and i.qty_accepted:
            db.execute(update(Product).where(Product.id == i.product_id).values(
                reserved_qty=Product.reserved_qty - i.qty_accepted).execution_options(synchronize_session=False))
            db.execute(update(Product).where(Product.id == i.product_id, Product.reserved_qty < 0).values(
                reserved_qty=0).execution_options(synchronize_session=False))


def accept(db: Session, biz: Business, o: PickupOrder, qty_by_item: dict[int, int], now: datetime) -> PickupOrder:
    """The owner checked the shelf. qty_by_item: {pickup_item_id: qty to give} (missing ids = as requested).
    Every line is reserved or nothing is (savepoint)."""
    s = get_settings()
    with _business_lock(biz.id):
        _lock_business_row(db, biz.id)
        expire_due(db, now, biz.id)
        db.refresh(o)
        if o.status != "requested":
            raise conflict(f"This order is already {STATUS_LABELS.get(o.status, o.status).lower()}.", code="not_requested")
        plan = {}
        for i in o.items:
            q = qty_by_item.get(i.id, i.qty_requested)
            try:
                q = int(q)
            except (TypeError, ValueError):
                raise bad_request("Quantities must be whole numbers.")
            if not 0 <= q <= i.qty_requested:
                raise bad_request(f"Give between 0 and {i.qty_requested} of {i.name}.")
            plan[i.id] = q
        if not any(plan.values()):
            raise bad_request("Nothing is left to give. Decline the order instead.", code="nothing_accepted")
        sp = db.begin_nested()
        for i in o.items:
            q = plan[i.id]
            if q and (not i.product_id or not _reserve(db, biz.id, i.product_id, q)):
                sp.rollback()
                p = db.get(Product, i.product_id) if i.product_id else None
                left = available(p) if p else 0
                raise conflict(f"Only {left} of {i.name} left (counting other accepted orders). "
                               "Lower the quantity, or update your stock.", code="not_enough", item_id=i.id,
                               available=left)
        sp.commit()
        for i in o.items:
            i.qty_accepted = plan[i.id]
        o.total_paise = sum(i.price_paise * i.qty_accepted for i in o.items)
        o.status, o.accepted_at = "accepted", now
        o.pay_status = "none" if o.pay_mode == "shop" else "pending"
        o.pay_by = now + timedelta(minutes=s.pickup_pay_minutes) if o.pay_mode != "shop" else None
        o.collect_by = now + timedelta(hours=s.pickup_collect_hours)
        db.flush()
    changed = any(i.qty_accepted != i.qty_requested for i in o.items)
    pay_line = {"shop": "Pay at the store when you collect.",
                "upi": f"Pay ₹{o.total_paise / 100:,.2f} by UPI within {s.pickup_pay_minutes} minutes using the link below.",
                "centra": f"Pay ₹{o.total_paise / 100:,.2f} online within {s.pickup_pay_minutes} minutes using the link below."}[o.pay_mode]
    _email(o, f"Order accepted: {biz.name}",
           [f"{biz.name} accepted your order {o.code}." + (" Some quantities changed: please check." if changed else ""),
            "", _items_text(o, "accepted"), "", pay_line,
            f"Collect within {s.pickup_collect_hours} hours. Show the pickup QR from your order link at the counter.",
            "", f"Your order: {_link(manage_token(o))}"])
    log.info("pickup order accepted order=%s changed=%s", o.code, changed, extra=_event("accepted", o, changed=changed,
                                                                                       total_paise=o.total_paise))
    return o


def decline(db: Session, biz: Business, o: PickupOrder, reason: str, now: datetime) -> PickupOrder:
    if o.status != "requested":
        raise conflict("Only a new order can be declined. Cancel it instead.", code="not_requested")
    o.status, o.closed_at, o.close_reason = "declined", now, (" ".join((reason or "").split())[:40] or "declined")
    db.flush()
    _email(o, f"Order declined: {biz.name}", [f"Sorry, {biz.name} couldn't take your order {o.code}.",
                                              f"Reason: {o.close_reason}" if reason else "",
                                              "Nothing was charged."])
    log.info("pickup order declined order=%s", o.code, extra=_event("declined", o))
    return o


def mark_ready(db: Session, biz: Business, o: PickupOrder, now: datetime) -> PickupOrder:
    if o.status != "accepted":
        raise conflict("Only an accepted order can be marked ready.", code="not_accepted")
    o.status, o.ready_at = "ready", now
    db.flush()
    _email(o, f"Ready for pickup: {biz.name}", [f"Your order {o.code} is packed and ready at {biz.name}.",
                                                "Show the pickup QR from your order link at the counter.",
                                                "", f"Your order: {_link(manage_token(o))}"])
    return o


# ------------------------------------------------------------------ paying
def claim_upi(db: Session, biz: Business, o: PickupOrder, ref: str, now: datetime) -> PickupOrder:
    ref = upi.clean_ref(ref)
    expire_due(db, now, biz.id)
    db.refresh(o)
    if o.pay_mode != "upi" or o.status not in ("accepted", "ready"):
        raise bad_request("This order isn't waiting for a UPI payment.", code="not_awaiting_payment")
    if o.pay_status == "claimed":
        return o
    if o.pay_status != "pending":
        raise bad_request("This order isn't waiting for a payment.", code="not_awaiting_payment")
    o.pay_status, o.upi_ref = "claimed", ref
    db.flush()
    from services.notifications.service import notify

    notify(db, biz, "Payment", "Pickup payment to check",
           f"Check your UPI app for ₹{o.total_paise / 100:,.2f}" + (f" · UPI ref {ref}" if ref else " · no UPI ref given")
           + f" · {o.customer_name} · {o.code}", email_owner=True)
    log.info("pickup upi claimed order=%s ref_given=%s", o.code, bool(ref), extra=_event("upi_claimed", o))
    return o


def owner_payment(db: Session, biz: Business, o: PickupOrder, action: str, now: datetime) -> PickupOrder:
    """UPI orders: the owner checked their UPI app. received | not_received | refunded."""
    if o.pay_mode != "upi":
        raise bad_request("Only UPI orders are confirmed by hand.", code="not_upi")
    if action == "received":
        if o.pay_status not in ("pending", "claimed") or o.status not in ("accepted", "ready"):
            raise bad_request("This order isn't waiting for a payment.", code="not_awaiting_payment")
        o.pay_status, o.paid_paise, o.paid_at = "paid", o.total_paise, now
    elif action == "not_received":
        if o.pay_status != "claimed":
            raise bad_request("The customer hasn't said they paid.", code="not_claimed")
        _close(db, o, "cancelled", "payment_not_received", now)
        o.pay_status = "none"
        _email(o, f"Order cancelled: {biz.name}", [f"{biz.name} didn't receive your UPI payment for order {o.code}, "
                                                   "so the order was cancelled.",
                                                   "If money left your account, contact the store with your UPI reference."])
    elif action == "refunded":
        if o.pay_status != "refund_due":
            raise bad_request("No refund is due on this order.", code="no_refund_due")
        o.pay_status = "refunded" if o.status != "collected" else "paid"
        _email(o, f"Refund sent: {biz.name}", [f"{biz.name} says it has sent back ₹{o.refund_paise / 100:,.2f} "
                                               f"for order {o.code} by UPI."])
    else:
        raise bad_request("Unknown action.")
    db.flush()
    return o


def checkout(db: Session, biz: Business, o: PickupOrder, now: datetime) -> dict:
    """Online (Razorpay) payment for an accepted order. Re-uses the open order."""
    expire_due(db, now, biz.id)
    db.refresh(o)
    if o.pay_mode != "centra" or o.status not in ("accepted", "ready") or o.pay_status != "pending":
        raise bad_request("This order isn't waiting for an online payment.", code="not_awaiting_payment")
    p = db.scalars(select(Payment).where(Payment.pickup_order_id == o.id, Payment.status == "created")).first()
    if p is None:
        order_id = gateway.create_order(o.total_paise, receipt=f"pk-{o.code}",
                                        notes={"kind": "pickup", "order": o.code, "business": str(biz.id)})
        p = Payment(business_id=biz.id, kind="pickup", pickup_order_id=o.id, order_id=order_id,
                    amount_paise=o.total_paise)
        db.add(p)
        db.flush()
    return {"method": "razorpay", "order_id": p.order_id, "amount": p.amount_paise, "currency": "INR",
            "key": gateway.public_key(), "mock": gateway.is_mock(), "name": "CENTRA",
            "description": f"Pickup order {o.code} · {biz.name}"}


def _unix(dt: datetime) -> int:
    return int(dt.replace(tzinfo=timezone.utc).timestamp())


def confirm_payment(db: Session, p: Payment, now: datetime) -> str:
    """Called by payments.mark_paid once an online pickup payment is verified."""
    o = db.get(PickupOrder, p.pickup_order_id)
    biz = db.get(Business, p.business_id)
    if o is None or biz is None:
        return "missing"
    if o.status in ("accepted", "ready") and o.pay_status == "pending" and p.amount_paise == o.total_paise:
        o.pay_status, o.paid_paise, o.paid_at = "paid", p.amount_paise, now
        _hold(biz, o, p)
        from services.notifications.service import notify

        notify(db, biz, "Payment", "Pickup order paid online",
               f"₹{p.amount_paise / 100:,.2f} held by CENTRA until you scan the pickup code · {o.customer_name} · {o.code}")
        db.flush()
        return "paid"
    # Paid for an order that was cancelled / expired meanwhile (or for a stale amount): give it all back.
    try:
        p.refund_id = gateway.refund(p.payment_id, p.amount_paise, reverse_transfers=False)
        p.status, p.settlement = "refunded", "refunded"
    except GatewayError:
        log.error("late pickup payment refund failed order=%s", o.code, extra=_event("refund_failed", o))
        return "refund_failed"
    _email(o, f"Payment refunded: {biz.name}", [f"Your payment for order {o.code} arrived after the order closed, "
                                                "so it has been refunded in full."])
    return "refunded"


def _hold(biz: Business, o: PickupOrder, p: Payment) -> None:
    """Send (amount - Razorpay fee - anything already refunded) to the store's linked account, on hold until
    collection. refund_paise is 0 on the first try; it matters when retry_payouts sends a share late, after a
    shortfall at hand-over was refunded from CENTRA's balance."""
    try:
        fee = gateway.mock_fee(p.amount_paise) if gateway.is_mock() else int(gateway.fetch_payment(p.payment_id).get("fee") or 0)
        p.fee_paise = fee
        share = p.amount_paise - fee - (o.refund_paise or 0)
        if share > 0:
            until = _unix((o.collect_by or o.created_at) + timedelta(days=HOLD_SAFETY_DAYS))
            p.transfer_id = gateway.create_held_transfer(p.payment_id, biz.linked_account_id, share, until,
                                                         {"pickup": o.code})
        p.settlement = "held"
    except GatewayError:
        p.settlement = "transfer_pending"
        log.error("pickup transfer failed order=%s", o.code, extra=_event("failed", o, step="transfer"))


def _paid_payment(db: Session, o: PickupOrder) -> Payment | None:
    return db.scalars(select(Payment).where(Payment.pickup_order_id == o.id, Payment.status == "paid")
                      .order_by(Payment.id.desc())).first()


def _refund_online(db: Session, o: PickupOrder, amount: int) -> None:
    """Gives `amount` back to the customer and pulls the same amount back from the held transfer."""
    p = _paid_payment(db, o)
    if p is None or amount <= 0:
        return
    if amount >= p.amount_paise:
        p.refund_id = gateway.refund(p.payment_id, p.amount_paise, reverse_transfers=bool(p.transfer_id))
        p.status, p.settlement = "refunded", "refunded"
        return
    if p.transfer_id:
        gateway.reverse_transfer(p.transfer_id, amount)
    p.refund_id = gateway.refund(p.payment_id, amount, reverse_transfers=False)


# ------------------------------------------------------------------ closing
def _close(db: Session, o: PickupOrder, status: str, reason: str, now: datetime) -> None:
    _release(db, o)
    o.status, o.closed_at, o.close_reason = status, now, reason[:40]


def cancel(db: Session, biz: Business, o: PickupOrder, by: str, now: datetime) -> PickupOrder:
    """Customer or owner cancels before collection. Online payments are refunded in full; a UPI payment
    becomes a refund the store owes (CENTRA can't move that money)."""
    with _business_lock(biz.id):
        _lock_business_row(db, biz.id)
        db.refresh(o)
        if o.status not in OPEN:
            raise conflict(f"This order is already {STATUS_LABELS.get(o.status, o.status).lower()}.", code="not_open")
        if o.pay_mode == "centra" and o.pay_status == "paid":
            try:
                _refund_online(db, o, o.paid_paise)
            except GatewayError:
                raise AppError(502, "refund_failed", "The refund couldn't be started. Please try again in a minute.")
            o.pay_status, o.refund_paise = "refunded", o.paid_paise
        elif o.pay_mode == "upi" and o.pay_status in ("paid", "claimed"):
            o.pay_status, o.refund_paise = "refund_due", o.total_paise
        _close(db, o, "cancelled", f"by_{by}", now)
        db.flush()
    from services.notifications.service import notify

    if by == "customer":
        notify(db, biz, "Cancellation", "Pickup order cancelled", f"{o.customer_name} cancelled {o.code}"
               + (" · send the UPI payment back" if o.pay_status == "refund_due" else ""))
    _email(o, f"Order cancelled: {biz.name}",
           [f"Order {o.code} at {biz.name} was cancelled{' by the store' if by == 'owner' else ''}.",
            {"refunded": f"₹{o.refund_paise / 100:,.2f} has been refunded to your payment method.",
             "refund_due": f"{biz.name} will send your ₹{o.refund_paise / 100:,.2f} back by UPI."}.get(o.pay_status, "")])
    log.info("pickup order cancelled order=%s by=%s", o.code, by, extra=_event("cancelled", o, by=by))
    return o


def verify_scan(db: Session, biz: Business, raw: str) -> PickupOrder:
    """The owner scanned / typed the customer's pickup code. Returns the order if the code is right."""
    code, pin = parse_scan(raw)
    o = db.scalars(select(PickupOrder).where(PickupOrder.code == code, PickupOrder.business_id == biz.id)).first()
    if o is None:
        raise not_found("No order with that code at your store.")
    _check_code(db, o, pin)
    return o


def _check_code(db: Session, o: PickupOrder, pin: str) -> None:
    if o.scan_attempts >= MAX_CODE_TRIES:
        raise AppError(429, "code_locked", "Too many wrong pickup codes for this order. Ask the customer to show the "
                                           "QR from their order link, or contact CENTRA support.")
    pin = "".join(ch for ch in (pin or "") if ch.isdigit())
    if not hmac.compare_digest(pin, collect_code(o)):
        o.scan_attempts += 1
        db.flush()
        left = MAX_CODE_TRIES - o.scan_attempts
        log.warning("wrong pickup code order=%s left=%s", o.code, left, extra=_event("code_wrong", o, left=left))
        if left <= 0:
            raise AppError(429, "code_locked", "Too many wrong pickup codes. Collection is locked for this order.")
        raise bad_request(f"That pickup code doesn't match. {left} {'try' if left == 1 else 'tries'} left.",
                          code="code_wrong")


def collect(db: Session, biz: Business, o: PickupOrder, pin: str, missing: dict[int, int], now: datetime) -> PickupOrder:
    """Hand-over at the counter. missing: {pickup_item_id: units not handed over}. Stock and reservations go
    down by what was collected; the total is recalculated; a shortfall on a paid order is refunded (online) or
    owed by the store (UPI). An online payment's held share is then released to the store."""
    with _business_lock(biz.id):
        _lock_business_row(db, biz.id)
        db.refresh(o)
        _check_code(db, o, pin)
        if o.status not in ("accepted", "ready"):
            raise conflict(f"This order is {STATUS_LABELS.get(o.status, o.status).lower()}, so it can't be collected.",
                           code="not_collectable")
        if o.pay_mode == "centra" and o.pay_status != "paid":
            raise conflict("This order hasn't been paid online yet.", code="not_paid")
        if o.pay_mode == "upi" and o.pay_status not in ("paid", "claimed"):
            raise conflict("This order hasn't been paid by UPI yet. Ask the customer to pay, or cancel the order.",
                           code="not_paid")
        give = {}
        for i in o.items:
            try:
                m = int(missing.get(i.id, 0))
            except (TypeError, ValueError):
                raise bad_request("Missing quantities must be whole numbers.")
            if not 0 <= m <= i.qty_accepted:
                raise bad_request(f"Missing for {i.name} must be between 0 and {i.qty_accepted}.")
            give[i.id] = i.qty_accepted - m
        if not any(give.values()):
            raise bad_request("Nothing is being handed over. Cancel the order instead.", code="nothing_collected")
        before = o.total_paise
        for i in o.items:
            i.qty_collected = give[i.id]
            if i.product_id and i.qty_accepted:
                db.execute(update(Product).where(Product.id == i.product_id).values(
                    stock_qty=Product.stock_qty - i.qty_collected,
                    reserved_qty=Product.reserved_qty - i.qty_accepted).execution_options(synchronize_session=False))
                db.execute(update(Product).where(Product.id == i.product_id, Product.stock_qty < 0).values(
                    stock_qty=0).execution_options(synchronize_session=False))
                db.execute(update(Product).where(Product.id == i.product_id, Product.reserved_qty < 0).values(
                    reserved_qty=0).execution_options(synchronize_session=False))
        o.total_paise = sum(i.price_paise * i.qty_collected for i in o.items)
        short = before - o.total_paise
        if o.pay_mode == "upi" and o.pay_status == "claimed":
            o.pay_status, o.paid_paise, o.paid_at = "paid", before, now   # handing over = the owner saw the money
        if short > 0 and o.pay_mode == "centra":
            try:
                _refund_online(db, o, short)
            except GatewayError:
                raise AppError(502, "refund_failed", "The refund for the missing items couldn't be started. "
                                                     "Please try again in a minute.")
            o.refund_paise = short
        elif short > 0 and o.pay_mode == "upi":
            o.refund_paise, o.pay_status = short, "refund_due"
        o.status, o.collected_at = "collected", now
        if o.pay_mode == "centra":
            p = _paid_payment(db, o)
            if p is not None and p.transfer_id:
                try:
                    gateway.release_transfer(p.transfer_id)
                    p.settlement = "released"
                except GatewayError:
                    p.settlement = "release_pending"
                    log.error("pickup release failed order=%s", o.code, extra=_event("failed", o, step="release"))
        db.flush()
    _email(o, f"Collected: {biz.name}", [f"You collected order {o.code} at {biz.name}. Thank you!",
                                         "", _items_text(o, "collected"),
                                         f"₹{o.refund_paise / 100:,.2f} for missing items "
                                         + ("has been refunded." if o.pay_mode == "centra" else "is owed back by the store.")
                                         if o.refund_paise else ""])
    log.info("pickup order collected order=%s short=%s", o.code, short, extra=_event("collected", o, short_paise=short))
    return o


# ------------------------------------------------------------------ timers
def expire_due(db: Session, now: datetime, business_id: int | None = None) -> int:
    """Closes orders whose timer ran out and releases their units. Called on page loads and by the scheduler.
    - requested, not accepted by accept_by                  -> expired (not_accepted)
    - accepted, UPI / online still pending after pay_by     -> expired (not_paid)
    - accepted / ready, not collected by collect_by         -> expired (not_collected); an online payment is
      refunded; a UPI payment stays with the store (it's between the customer and the store)
    A UPI order the customer marked paid ("claimed") waits for the owner, like service deposits."""
    stmt = select(PickupOrder).where(PickupOrder.status.in_(OPEN), or_(
        (PickupOrder.status == "requested") & (PickupOrder.accept_by <= now),
        (PickupOrder.pay_status == "pending") & (PickupOrder.pay_by <= now),
        PickupOrder.collect_by <= now))
    if business_id is not None:
        stmt = stmt.where(PickupOrder.business_id == business_id)
    n = 0
    for o in db.scalars(stmt).all():
        if o.status == "requested":
            _close(db, o, "expired", "not_accepted", now)
        elif o.pay_status == "pending" and o.pay_by and o.pay_by <= now:
            _close(db, o, "expired", "not_paid", now)
        elif o.collect_by and o.collect_by <= now:
            if o.pay_mode == "centra" and o.pay_status == "paid":
                try:
                    _refund_online(db, o, o.paid_paise)
                    o.pay_status, o.refund_paise = "refunded", o.paid_paise
                except GatewayError:
                    log.error("no-show refund failed order=%s", o.code, extra=_event("refund_failed", o))
                    continue
            _close(db, o, "expired", "not_collected", now)
        else:
            continue
        n += 1
        log.info("pickup order expired order=%s reason=%s", o.code, o.close_reason,
                 extra=_event("expired", o, reason=o.close_reason))
    if n:
        db.flush()
    return n


def sweep(db: Session, now: datetime) -> int:
    """Scheduler tick: expire every store's overdue orders."""
    n = expire_due(db, now)
    db.commit()
    return n


STUCK_ALERT_AFTER = timedelta(hours=1)       # a payout still failing this long after payment is alerted
_PARKED = ("transfer_pending", "release_pending")


def stuck_payouts(db: Session, paid_before: datetime, paid_after: datetime | None = None) -> list[tuple]:
    """Online pickup payouts still parked (Razorpay failing) whose payment arrived in (paid_after, paid_before].
    Returns [(payment, order, business)], oldest first."""
    stmt = select(Payment).where(Payment.kind == "pickup", Payment.status == "paid",
                                 Payment.settlement.in_(_PARKED), Payment.paid_at <= paid_before)
    if paid_after is not None:
        stmt = stmt.where(Payment.paid_at > paid_after)
    out = []
    for p in db.scalars(stmt.order_by(Payment.paid_at)).all():
        o, biz = db.get(PickupOrder, p.pickup_order_id), db.get(Business, p.business_id)
        if o is not None and biz is not None:
            out.append((p, o, biz))
    return out


def _stuck_lines(rows: list[tuple], now: datetime) -> list[str]:
    step = {"transfer_pending": "share never sent to the store", "release_pending": "held share not released"}
    lines = []
    for p, o, biz in rows:
        hours = (now - p.paid_at).total_seconds() / 3600 if p.paid_at else 0
        lines.append(f"- {o.code} · {biz.name} ({biz.slug}) · Rs {p.amount_paise / 100:,.2f} · "
                     f"{step.get(p.settlement, p.settlement)} · order {o.status} · stuck {hours:.1f} h · "
                     f"Razorpay payment {p.payment_id}")
    return lines


def _send_stuck_alert(subject: str, intro: str, rows: list[tuple], now: datetime) -> None:
    from services.auth.email_sender import send_email

    body = "\n".join([intro, "", *_stuck_lines(rows, now), "",
                      "CENTRA retries these every 5 minutes. If they keep failing, check the store's Razorpay "
                      "Route linked account and the Razorpay dashboard."])
    send_email(get_settings().alert_email, subject, body, critical=False)


def alert_new_stuck_payouts(db: Session, now: datetime, since: datetime) -> int:
    """Every tick: one email to ALERT_EMAIL for payouts that crossed STUCK_ALERT_AFTER since the last tick."""
    rows = stuck_payouts(db, now - STUCK_ALERT_AFTER, since - STUCK_ALERT_AFTER)
    if rows:
        _send_stuck_alert(f"CENTRA: {len(rows)} store payout(s) failing for over an hour",
                          "These online pickup payouts to stores have failed for over an hour:", rows, now)
        for p, o, _ in rows:
            log.error("pickup payout stuck order=%s", o.code, extra=_event("payout_stuck", o, settlement=p.settlement))
    return len(rows)


def stuck_payout_digest(db: Session, now: datetime) -> str:
    """Daily job: one email to ALERT_EMAIL listing every payout still stuck (no email when there are none)."""
    rows = stuck_payouts(db, now - STUCK_ALERT_AFTER)
    if rows:
        _send_stuck_alert(f"CENTRA daily: {len(rows)} store payout(s) still failing",
                          "Online pickup payouts to stores that are still failing:", rows, now)
    return f"stuck={len(rows)}"


def retry_payouts(db: Session, now: datetime) -> int:
    """Scheduler tick: retry store payouts that Razorpay failed on.
    - transfer_pending: the store's share was never sent. Send it now (held); if the order was already
      collected, release it straight away.
    - release_pending: the share was sent but releasing it at collection failed. Release it now.
    Only paid online pickup payments are touched; service deposits have their own retry (centra_deposit.sweep).
    Each payment is committed on its own, so one failure can't undo the others. Returns how many were settled."""
    parked = db.scalars(select(Payment.id).where(
        Payment.kind == "pickup", Payment.status == "paid",
        Payment.settlement.in_(("transfer_pending", "release_pending")))).all()
    done = 0
    for pid in parked:
        p = db.get(Payment, pid)
        biz = db.get(Business, p.business_id) if p else None
        if p is None or biz is None:
            continue
        with _business_lock(biz.id):
            _lock_business_row(db, biz.id)
            db.refresh(p)
            o = db.get(PickupOrder, p.pickup_order_id)
            if o is None or p.status != "paid" or p.settlement not in ("transfer_pending", "release_pending"):
                db.rollback()
                continue
            if o.status not in ("accepted", "ready", "collected"):
                # Closed without collection but the money wasn't refunded: needs a person, not a payout.
                log.error("pickup payout skipped order=%s status=%s", o.code, o.status,
                          extra=_event("failed", o, step="retry_skipped"))
                db.rollback()
                continue
            if p.settlement == "transfer_pending":
                if not biz.linked_account_id:
                    db.rollback()
                    continue
                _hold(biz, o, p)                       # sets held, or leaves transfer_pending on failure
                if p.settlement == "held" and o.status == "collected":
                    p.settlement = "release_pending" if p.transfer_id else "released"
            if p.settlement == "release_pending":
                try:
                    gateway.release_transfer(p.transfer_id)
                    p.settlement = "released"
                except GatewayError:
                    log.error("pickup release retry failed order=%s", o.code, extra=_event("failed", o, step="release"))
            if p.settlement in ("held", "released"):
                done += 1
                log.info("pickup payout retried order=%s settlement=%s", o.code, p.settlement,
                         extra=_event("payout_retried", o, settlement=p.settlement))
            db.commit()
    return done


# ------------------------------------------------------------------ helpers
def _link(token: str) -> str:
    return f"{get_settings().base_url}/pickup?token={token}"


def _items_text(o: PickupOrder, stage: str) -> str:
    qty = {"requested": "qty_requested", "accepted": "qty_accepted", "collected": "qty_collected"}[stage]
    rows = [f"- {getattr(i, qty)} × {i.name} @ ₹{i.price_paise / 100:,.2f}" for i in o.items if getattr(i, qty)]
    total = sum(i.price_paise * getattr(i, qty) for i in o.items)
    return "\n".join(rows + [f"Total: ₹{total / 100:,.2f}"])


def _email(o: PickupOrder, subject: str, lines: list[str]) -> None:
    from services.auth.email_sender import send_email

    send_email(o.customer_email, subject, "\n".join(x for x in lines if x is not None), critical=False)
