"""
services/payments/upi_plan.py
-----------------------------
Plan payments by UPI straight to CENTRA's own UPI id (PLAN_PAYMENT_METHOD=upi). No gateway, no fee.

  1. checkout / renew  -> order(): a pending Subscription + a Payment (method "upi", status "created",
                          order_id "upi_<random>"), and CENTRA's UPI id, amount, UPI link and QR
  2. owner pays in their UPI app, then enters the 12-digit UPI reference -> claim()
                          payment_id = the reference (unique: the same reference can't be used twice),
                          claimed_at = now; the admin is alerted
  3. the CENTRA admin checks the bank account, then
       received      -> services.payments.service.mark_paid(): the usual activation (plan period, status active)
       not received  -> not_received(): payment failed, reference cleared, owner emailed; they can pay again

CENTRA can't see UPI payments: a reference is only a claim until the admin finds the money in the bank.
This is CENTRA's own income (the shop pays CENTRA for its plan); no customer money passes through it.
"""
from __future__ import annotations

import re
import secrets
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app_platform.config import get_settings
from app_platform.errors import AppError, bad_request, conflict, not_found
from app_platform.logger import get_logger
from dbhandlers.models import Business, Payment, Subscription, User
from services.auth.email_sender import send_email
from services.booking import upi

log = get_logger("payments.upi_plan")
REF_RE = re.compile(r"^\d{12}$")
CLAIM_URL = "/api/payments/upi-claim"


def enabled() -> bool:
    return get_settings().plan_payment_method == "upi"


def checking(db: Session, business_id: int) -> Payment | None:
    """A plan payment the owner says they made, still waiting for the admin."""
    return db.scalars(select(Payment).where(
        Payment.business_id == business_id, Payment.kind == "subscription", Payment.method == "upi",
        Payment.status == "created", Payment.claimed_at.is_not(None))).first()


def order(db: Session, biz: Business, owner_user_id: int, q, now: datetime) -> dict:
    s = get_settings()
    if not s.centra_upi_id:
        raise AppError(503, "plan_upi_unset", "Plan payments are being set up. Please contact CENTRA support.")
    if checking(db, biz.id):
        raise conflict("Your last plan payment is still being checked by CENTRA. You'll get an email once it's "
                       "confirmed.", code="plan_payment_checking")
    for old in db.scalars(select(Payment).where(       # an unpaid, unclaimed earlier attempt is replaced
            Payment.business_id == biz.id, Payment.kind == "subscription", Payment.method == "upi",
            Payment.status == "created", Payment.claimed_at.is_(None))).all():
        old.status = "failed"
        sub = db.get(Subscription, old.subscription_id) if old.subscription_id else None
        if sub and sub.status == "pending":
            sub.status = "failed"
    sub = Subscription(business_id=biz.id, owner_user_id=owner_user_id, plan=q.plan, billing=q.billing,
                       amount_paise=q.amount_paise, months=q.months, free_months=q.free_months)
    db.add(sub)
    db.flush()
    p = Payment(business_id=biz.id, kind="subscription", subscription_id=sub.id, method="upi",
                order_id=f"upi_{secrets.token_hex(8)}", amount_paise=q.amount_paise)
    db.add(p)
    db.flush()
    payee = s.centra_upi_name or "CENTRA"
    note = f"CENTRA plan {biz.slug or biz.id}"
    link = upi.pay_link(s.centra_upi_id, payee, q.amount_paise, note)
    log.info("upi plan order business=%s amount=%s", biz.id, q.amount_paise,
             extra={"event": "plan_upi.order", "business_id": biz.id})
    return {"method": "upi", "order_id": p.order_id, "amount": q.amount_paise, "amount_inr": q.amount_paise / 100,
            "currency": "INR", "upi_id": s.centra_upi_id, "payee": payee, "note": note, "upi_link": link,
            "qr": upi.qr_data_uri(link), "claim_url": CLAIM_URL, "name": "CENTRA",
            "description": f"{q.plan} plan · {q.billing}", "plan": q.plan, "billing": q.billing,
            "months": q.months, "free_months": q.free_months, "mock": False}


def clean_ref(value: str) -> str:
    v = "".join((value or "").split())
    if not REF_RE.match(v):
        raise bad_request("Enter the 12-digit UPI reference (UTR) shown in your UPI app after paying.",
                          code="bad_upi_ref")
    return v


def claim(db: Session, biz: Business, order_id: str, ref: str, now: datetime) -> dict:
    ref = clean_ref(ref)
    p = db.scalars(select(Payment).where(Payment.order_id == order_id, Payment.business_id == biz.id,
                                         Payment.kind == "subscription", Payment.method == "upi")).first()
    if p is None:
        raise not_found("Payment not found.")
    if p.status == "paid":
        return {"status": "paid", "already": True}
    if p.status != "created":
        raise bad_request("This payment request is closed. Start the payment again.", code="payment_closed")
    if p.claimed_at is not None:
        return {"status": "checking", "already": True}
    if db.scalars(select(Payment).where(Payment.payment_id == ref)).first():
        raise conflict("This UPI reference has already been used. Check the number in your UPI app.",
                       code="upi_ref_used")
    p.payment_id, p.claimed_at = ref, now
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise conflict("This UPI reference has already been used. Check the number in your UPI app.",
                       code="upi_ref_used")
    to = get_settings().alert_email
    if to:
        send_email(to, f"CENTRA: plan payment to check: {biz.name}",
                   f"{biz.name} says they paid ₹{p.amount_paise / 100:,.2f} to CENTRA's UPI id.\n"
                   f"UPI reference: {ref}\n\nCheck the bank account, then mark it in /admin.", critical=False)
    log.info("upi plan claimed business=%s payment=%s", biz.id, p.id,
             extra={"event": "plan_upi.claimed", "business_id": biz.id})
    return {"status": "checking", "already": False}


def not_received(db: Session, p: Payment) -> str:
    """The admin couldn't find the money. Returns the reference that was given (for the action log)."""
    ref = p.payment_id or ""
    p.status, p.payment_id, p.claimed_at = "failed", None, None
    sub = db.get(Subscription, p.subscription_id) if p.subscription_id else None
    if sub and sub.status == "pending":
        sub.status = "failed"
    db.flush()
    biz = db.get(Business, p.business_id)
    owner = db.get(User, biz.owner_user_id) if biz else None
    if owner:
        send_email(owner.email, "CENTRA: we couldn't find your plan payment",
                   f"We couldn't find your UPI payment of ₹{p.amount_paise / 100:,.2f} (reference {ref}) in "
                   "CENTRA's account. If money left your account, reply with a screenshot of the payment. "
                   "Otherwise you can pay again from CENTRA.", critical=False)
    return ref
