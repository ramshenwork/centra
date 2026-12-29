"""
services/admin/disputes.py
--------------------------
Disputes on service bookings, settled by CENTRA in the admin panel. CENTRA never moves money: it reads the
booking record and both sides, records a decision, and can give the business a strike or suspend it.

Raised by:
  customer  from the booking's manage link (the link itself is the secret; no extra login)
  business  from the booking in the dashboard
  system    sweep_upi_claims(): the customer said "I've paid" a UPI deposit and the owner hasn't answered
            within UPI_OWNER_CONFIRM_HOURS (a reminder goes out half-way)

One open dispute per booking. Pickup orders get disputes later (phase 2).
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app_platform.config import get_settings
from app_platform.errors import bad_request, conflict
from app_platform.logger import get_logger
from dbhandlers.models import Booking, Business, Dispute
from services.auth.email_sender import send_email
from services.notifications.service import notify

log = get_logger("admin.disputes")
MIN_REASON, MAX_REASON = 10, 1000
REPLY_PROMISE = "CENTRA support usually replies within 48 hours."


def open_for(db: Session, booking_id: int) -> Dispute | None:
    return db.scalars(select(Dispute).where(Dispute.booking_id == booking_id, Dispute.status == "open")).first()


def raise_dispute(db: Session, biz: Business, b: Booking, raised_by: str, reason: str, now: datetime) -> Dispute:
    reason = " ".join((reason or "").split())
    if raised_by != "system" and len(reason) < MIN_REASON:
        raise bad_request(f"Tell us what went wrong (at least {MIN_REASON} characters).", code="reason_short")
    reason = reason[:MAX_REASON]
    if open_for(db, b.id):
        raise conflict("There is already an open dispute for this booking. CENTRA will get back to you.",
                       code="dispute_open")
    d = Dispute(business_id=biz.id, booking_id=b.id, raised_by=raised_by, reason=reason, created_at=now)
    db.add(d)
    db.flush()
    if raised_by == "customer":
        notify(db, biz, "System", "Dispute raised", f"A customer raised a dispute about booking {b.code}. "
                                                    "CENTRA will contact you.", email_owner=True)
    to = get_settings().alert_email
    if to:
        send_email(to, f"CENTRA: new dispute ({raised_by}) · {biz.name}",
                   f"Booking {b.code} at {biz.name}\nRaised by: {raised_by}\n\n{reason}\n\nOpen /admin to handle it.",
                   critical=False)
    log.info("dispute raised business=%s booking=%s by=%s", biz.id, b.code, raised_by,
             extra={"event": "dispute.raised", "business_id": biz.id, "booking": b.code, "by": raised_by})
    return d


def sweep_upi_claims(db: Session, now: datetime) -> int:
    """Every scheduler tick: remind owners half-way, open a system dispute at the deadline. Returns disputes opened."""
    hours = get_settings().upi_owner_confirm_hours
    rows = db.scalars(select(Booking).where(
        Booking.status == "awaiting_payment", Booking.deposit_status == "claimed",
        Booking.upi_claimed_at.is_not(None), Booking.upi_claimed_at <= now - timedelta(hours=hours / 2))).all()
    opened = 0
    for b in rows:
        biz = db.get(Business, b.business_id)
        if biz is None:
            continue
        if b.upi_claimed_at <= now - timedelta(hours=hours):
            if open_for(db, b.id) is None:
                raise_dispute(db, biz, b, "system",
                              f"The customer marked the UPI deposit for booking {b.code} as paid "
                              f"(UPI ref {b.upi_ref or 'none'}) and the business hasn't answered within {hours} hours.",
                              now)
                opened += 1
        elif not b.upi_reminder_sent:
            b.upi_reminder_sent = True
            notify(db, biz, "Payment", "Reminder: deposit to check",
                   f"Booking {b.code}: the customer says they paid ₹{b.deposit_paise / 100:,.2f} (UPI ref "
                   f"{b.upi_ref}). Please mark it Received or Not received. If you don't answer within "
                   f"{hours} hours of their message, CENTRA support will step in.", email_owner=True)
    db.commit()
    return opened
