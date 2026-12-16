"""
services/payments/centra_deposit.py
-----------------------------------
The CENTRA booking deposit: the customer pays CENTRA_DEPOSIT_PERCENT (default 10%) of the bill (after any
quiet-hour offer) to CENTRA through Razorpay, and the rest at the shop.

Switch: CENTRA_DEPOSIT_ENABLED (default off). It applies to a business only
when the switch is on AND the business has a Razorpay Route linked account
(Business.linked_account_id). Owner-entered (manual) bookings never take it.
Businesses without a linked account keep their own UPI deposit setting.

Where the money goes (Payment.settlement):
  paid            -> a transfer of (deposit - Razorpay fee) to the business's
                     linked account is created ON HOLD          -> "held"
  check-in PIN    -> hold released, the business is paid          -> "released"
  customer cancels >= LATE_CANCEL_MINUTES (15) before the start,
  or the business cancels / denies / closes                       -> full refund, transfer reversed -> "refunded"
  customer cancels later, or no check-in by end + CHECKIN_GRACE_HOURS (12)
                  -> transfer reversed, CENTRA keeps the deposit  -> "kept_by_centra"
If Razorpay can't be reached, the step is parked ("transfer_pending",
"release_pending", "keep_pending") and retried by the daily job.
The hold also carries on_hold_until = appointment end + 7 days as a safety
net: if every retry failed, Razorpay settles to the business on its own.

The check-in PIN is never stored: it is derived from the booking's secret
manage nonce, shown to the customer (manage page + confirmation email) and
never to the owner. 5 wrong tries lock check-in for that booking.
"""
from __future__ import annotations

import hashlib
import hmac
import math
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app_platform.config import get_settings
from app_platform.errors import AppError, bad_request
from app_platform.logger import get_logger
from app_platform.timeutil import to_local
from dbhandlers.models import Booking, Business, Customer, Payment
from services.payments import gateway
from services.payments.gateway import GatewayError

log = get_logger("payments.centra_deposit")

MAX_PIN_TRIES = 5
HOLD_SAFETY_DAYS = 7
# Bookings whose deposit is still in play (not cancelled / refunded / already forfeited by a late cancel).
LIVE_STATUSES = ("requested", "confirmed", "completed", "no_show")


def active_for(biz: Business) -> bool:
    return bool(get_settings().centra_deposit_enabled and biz.linked_account_id)


def percent() -> int:
    return get_settings().centra_deposit_percent


def amount_for(total_paise: int) -> int:
    return math.ceil(total_paise * percent() / 100) if total_paise > 0 else 0


def pin_for(b: Booking) -> str:
    """The 4-digit check-in PIN, derived (HMAC) from the booking's secret nonce. Not stored anywhere."""
    if not b.manage_nonce:
        raise AppError(500, "pin_unavailable", "This booking has no check-in PIN.")
    digest = hmac.new(get_settings().secret_key.encode(), f"pin|{b.code}|{b.manage_nonce}".encode(),
                      hashlib.sha256).hexdigest()
    return f"{int(digest[:8], 16) % 10000:04d}"


def payment_for(db: Session, b: Booking, statuses: tuple[str, ...] = ("paid",)) -> Payment | None:
    return db.scalars(select(Payment).where(Payment.booking_id == b.id, Payment.kind == "deposit",
                                            Payment.status.in_(statuses)).order_by(Payment.id.desc())).first()


def _event(name: str, b: Booking, **extra) -> dict:
    return {"event": f"deposit.{name}", "business_id": b.business_id, "booking": b.code, **extra}


def _unix(dt: datetime) -> int:
    from datetime import timezone

    return int(dt.replace(tzinfo=timezone.utc).timestamp())


# ------------------------------------------------------------------ paying
def checkout(db: Session, biz: Business, b: Booking, now: datetime) -> dict:
    """Razorpay Checkout details for an awaiting-payment CENTRA deposit. Re-uses the open order."""
    p = payment_for(db, b, ("created",))
    if p is None:
        order_id = gateway.create_order(b.deposit_paise, receipt=f"dep-{b.code}",
                                        notes={"kind": "deposit", "booking": b.code, "business": str(biz.id)})
        p = Payment(business_id=biz.id, kind="deposit", booking_id=b.id, order_id=order_id,
                    amount_paise=b.deposit_paise)
        db.add(p)
        db.flush()
        log.info("deposit order created booking=%s amount=%s", b.code, b.deposit_paise,
                 extra=_event("order", b, amount_paise=b.deposit_paise))
    rest = max(b.total_paise - b.deposit_paise, 0)
    return {"method": "razorpay", "order_id": p.order_id, "amount": b.deposit_paise, "currency": "INR",
            "amount_inr": b.deposit_paise / 100, "rest_inr": rest / 100, "percent": percent(),
            "key": gateway.public_key(), "mock": gateway.is_mock(), "name": "CENTRA",
            "description": f"{percent()}% booking deposit · {biz.name} · {b.code}",
            "business": biz.name, "late_cancel_minutes": get_settings().late_cancel_minutes,
            "hold_expires_at": b.hold_expires_at.isoformat() + "Z" if b.hold_expires_at else None}


# ------------------------------------------------------------------ holding / releasing / keeping
def hold(db: Session, biz: Business, b: Booking, p: Payment) -> None:
    """After the deposit is captured: send (deposit - fee) to the business's linked account, on hold."""
    if p.transfer_id or p.settlement not in ("", "transfer_pending"):
        return
    try:
        if gateway.is_mock():
            fee = gateway.mock_fee(p.amount_paise)
        else:
            fee = int(gateway.fetch_payment(p.payment_id).get("fee") or 0)
        p.fee_paise = fee
        share = p.amount_paise - fee
        if share <= 0:
            p.settlement = "held"          # nothing left to pass on after the fee; nothing to transfer
            return
        until = _unix(b.end_at + timedelta(days=HOLD_SAFETY_DAYS))
        p.transfer_id = gateway.create_held_transfer(p.payment_id, biz.linked_account_id, share, until,
                                                     {"booking": b.code})
        p.settlement = "held"
        log.info("deposit held for business booking=%s share=%s fee=%s", b.code, share, fee,
                 extra=_event("held", b, share_paise=share, fee_paise=fee))
    except GatewayError:
        p.settlement = "transfer_pending"
        log.error("deposit transfer failed, will retry booking=%s", b.code, extra=_event("failed", b, step="transfer"))


def _share(p: Payment) -> int:
    return max(p.amount_paise - p.fee_paise, 0)


def release(db: Session, biz: Business, b: Booking, p: Payment) -> None:
    """Customer checked in: the business gets its share."""
    try:
        if p.settlement == "transfer_pending":
            hold(db, biz, b, p)
            if p.settlement != "held":
                p.settlement = "release_pending"
                return
        if p.transfer_id:
            gateway.release_transfer(p.transfer_id)
        p.settlement = "released"
        log.info("deposit released to business booking=%s", b.code, extra=_event("released", b))
    except GatewayError:
        p.settlement = "release_pending"
        log.error("deposit release failed, will retry booking=%s", b.code, extra=_event("failed", b, step="release"))


def keep(db: Session, b: Booking, p: Payment, reason: str) -> None:
    """Late cancel or no check-in: pull the held share back; CENTRA keeps the deposit."""
    try:
        if p.transfer_id:
            gateway.reverse_transfer(p.transfer_id, _share(p))
        p.settlement = "kept_by_centra"
        log.info("deposit kept by CENTRA booking=%s reason=%s", b.code, reason, extra=_event("kept", b, reason=reason))
    except GatewayError:
        p.settlement = "keep_pending"
        log.error("deposit reversal failed, will retry booking=%s", b.code, extra=_event("failed", b, step="reverse"))


def refund(db: Session, b: Booking, p: Payment, reason: str) -> None:
    """Full refund to the customer; the held transfer (if any) is reversed in the same call.
    Raises GatewayError if Razorpay refuses, so the caller's cancel does not go through half-done."""
    p.refund_id = gateway.refund(p.payment_id, p.amount_paise, reverse_transfers=bool(p.transfer_id))
    p.status, p.settlement = "refunded", "refunded"
    log.info("deposit refunded booking=%s reason=%s", b.code, reason, extra=_event("refunded", b, reason=reason))


def move_hold(b: Booking, p: Payment | None) -> None:
    """After a reschedule: the safety-net hold date follows the new appointment time (best effort)."""
    if p is None or not p.transfer_id or p.settlement != "held":
        return
    try:
        gateway.move_transfer_hold(p.transfer_id, _unix(b.end_at + timedelta(days=HOLD_SAFETY_DAYS)))
    except GatewayError:
        log.warning("could not move the deposit hold date booking=%s", b.code, extra=_event("failed", b, step="hold_move"))


# ------------------------------------------------------------------ cancelling
def cancel_outcome(b: Booking, by: str, now: datetime) -> str:
    """'refund' or 'keep' for a paid CENTRA deposit being cancelled."""
    if by == "owner":
        return "refund"
    minutes_left = (b.start_at - now) / timedelta(minutes=1)
    return "refund" if minutes_left >= get_settings().late_cancel_minutes else "keep"


# ------------------------------------------------------------------ check-in
def check_in(db: Session, biz: Business, b: Booking, pin: str, now: datetime) -> dict:
    """The owner types the PIN the customer tells them. Right PIN -> the deposit goes to the business.
    Wrong PIN -> counted (the caller commits before re-raising); 5 wrong tries lock check-in."""
    s = get_settings()
    if b.deposit_mode != "centra" or b.deposit_status != "paid":
        raise bad_request("This booking has no CENTRA deposit to check in.", code="no_deposit")
    if b.checked_in_at:
        return {"checked_in": True, "already": True}
    if b.status not in ("requested", "confirmed", "completed"):
        raise bad_request("Only a confirmed booking can be checked in.", code="not_checkable")
    if to_local(now).date() < b.local_date:
        raise bad_request("Check-in opens on the day of the appointment.", code="too_early")
    if now > b.end_at + timedelta(hours=s.checkin_grace_hours):
        raise bad_request(f"Check-in closed {s.checkin_grace_hours} hours after the appointment ended.",
                          code="too_late")
    if b.checkin_attempts >= MAX_PIN_TRIES:
        raise AppError(429, "pin_locked", "Too many wrong PINs. Check-in is locked for this booking; "
                                          "please contact CENTRA support.")
    pin = "".join(ch for ch in (pin or "") if ch.isdigit())
    if not hmac.compare_digest(pin, pin_for(b)):
        b.checkin_attempts += 1
        db.flush()
        left = MAX_PIN_TRIES - b.checkin_attempts
        log.warning("wrong check-in PIN booking=%s tries_left=%s", b.code, left, extra=_event("pin_wrong", b, left=left))
        if left <= 0:
            raise AppError(429, "pin_locked", "Too many wrong PINs. Check-in is locked for this booking; "
                                              "please contact CENTRA support.")
        raise bad_request(f"That PIN doesn't match. {left} {'try' if left == 1 else 'tries'} left.", code="pin_wrong")
    b.checked_in_at = now
    p = payment_for(db, b)
    if p is not None:
        release(db, biz, b, p)
    db.flush()
    log.info("customer checked in booking=%s", b.code, extra=_event("checked_in", b))
    return {"checked_in": True, "already": False, "settlement": p.settlement if p else ""}


# ------------------------------------------------------------------ daily job
def sweep(db: Session, now: datetime) -> str:
    """Retry parked Razorpay steps, then keep the deposit of every booking nobody checked in to within
    CHECKIN_GRACE_HOURS after it ended. Commits after each booking so one failure can't undo the rest."""
    from services.notifications.service import booking_line, notify

    s = get_settings()
    counts = {"retried": 0, "kept": 0}
    parked = db.scalars(select(Payment).where(
        Payment.kind == "deposit", Payment.status == "paid",
        Payment.settlement.in_(("transfer_pending", "release_pending", "keep_pending")))).all()
    for p in parked:
        b, biz = db.get(Booking, p.booking_id), db.get(Business, p.business_id)
        if b is None or biz is None:
            continue
        if p.settlement == "transfer_pending":
            hold(db, biz, b, p)
        elif p.settlement == "release_pending":
            release(db, biz, b, p)
        else:
            keep(db, b, p, "retry")
        counts["retried"] += 1
        db.commit()

    cutoff = now - timedelta(hours=s.checkin_grace_hours)
    due = db.scalars(select(Booking).where(
        Booking.deposit_mode == "centra", Booking.checked_in_at.is_(None), Booking.end_at <= cutoff,
        Booking.deposit_status.in_(("paid", "forfeited")), Booking.status.in_(LIVE_STATUSES))).all()
    for b in due:
        p = payment_for(db, b)
        biz = db.get(Business, b.business_id)
        if p is None or biz is None or p.settlement not in ("held", "transfer_pending"):
            continue
        keep(db, b, p, "no_check_in")
        b.status, b.deposit_status = "deposit_forfeited", "forfeited"
        c = db.get(Customer, b.customer_id)
        notify(db, biz, "Payment", "Deposit not received (no check-in)",
               f"No check-in PIN was entered within {s.checkin_grace_hours} hours, so the deposit stays with CENTRA · "
               + booking_line(b, c.name if c else "", b.items))
        counts["kept"] += 1
        db.commit()
    return f"retried={counts['retried']} kept={counts['kept']}"
