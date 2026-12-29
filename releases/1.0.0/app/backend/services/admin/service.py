"""
services/admin/service.py
-------------------------
What the CENTRA admin panel reads and does. Every change writes one AdminAction row (log()).
Businesses owned by an ADMIN_EMAILS account are left out of the lists (the admin's own sign-up draft).
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app_platform.config import get_settings
from app_platform.errors import bad_request, not_found
from app_platform.logger import get_logger
from dbhandlers.models import AdminAction, Booking, Business, Customer, Dispute, Payment, User
from services.admin import approval
from services.payments import upi_plan
from services.payments.service import mark_paid

log = get_logger("admin")
FILTERS = ("pending", "approved", "rejected", "active", "suspended", "draft", "all")


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() + "Z" if dt else None


def log_action(db: Session, admin: User, action: str, business_id: int | None, target_type: str = "",
               target_id: int | None = None, note: str = "") -> None:
    db.add(AdminAction(admin_user_id=admin.id, action=action, business_id=business_id, target_type=target_type,
                       target_id=target_id, note=(note or "")[:500]))
    db.flush()
    log.info("admin action %s business=%s target=%s:%s", action, business_id, target_type, target_id,
             extra={"event": f"admin.{action}", "business_id": business_id, "admin": admin.id})


def _visible(q):
    admins = get_settings().admin_emails
    q = q.join(User, User.id == Business.owner_user_id)
    return q.where(func.lower(User.email).not_in(admins)) if admins else q


def _approval_state(biz: Business) -> str:
    if approval.is_approved(biz):
        return "approved"
    return biz.approval or "not_submitted"


def _row(db: Session, biz: Business, owner: User) -> dict:
    return {"id": biz.id, "name": biz.name, "kind": biz.kind, "type": biz.business_type, "city": biz.city,
            "owner": owner.name, "ownerEmail": owner.email, "phone": biz.phone, "status": biz.status,
            "approval": _approval_state(biz), "plan": biz.plan, "planActiveUntil": _iso(biz.plan_active_until),
            "strikes": biz.strikes, "createdAt": _iso(biz.created_at),
            "openDisputes": db.scalar(select(func.count(Dispute.id)).where(Dispute.business_id == biz.id,
                                                                          Dispute.status == "open")) or 0}


def overview(db: Session) -> dict:
    biz = [b for b, _ in db.execute(_visible(select(Business, User))).all()]
    return {"pendingApprovals": sum(1 for b in biz if b.approval == "pending" and b.status == "draft"),
            "planPaymentsToCheck": len(plan_payments(db)["toCheck"]),
            "openDisputes": db.scalar(select(func.count(Dispute.id)).where(Dispute.status == "open")) or 0,
            "activeBusinesses": sum(1 for b in biz if b.status == "active"),
            "suspendedBusinesses": sum(1 for b in biz if b.status == "suspended")}


def list_businesses(db: Session, flt: str) -> list[dict]:
    if flt not in FILTERS:
        raise bad_request("Choose a valid filter.")
    rows = db.execute(_visible(select(Business, User)).order_by(Business.created_at.desc())).all()
    out = []
    for biz, owner in rows:
        a = _approval_state(biz)
        if flt == "all" or (flt in ("pending", "approved", "rejected") and a == flt and
                            (flt != "pending" or biz.status == "draft")) or (flt in ("active", "suspended", "draft")
                                                                             and biz.status == flt):
            out.append(_row(db, biz, owner))
    return out


def _business(db: Session, business_id: int) -> tuple[Business, User]:
    biz = db.get(Business, business_id)
    owner = db.get(User, biz.owner_user_id) if biz else None
    if biz is None or owner is None or owner.email.lower() in get_settings().admin_emails:
        raise not_found("Business not found.")
    return biz, owner


def business_detail(db: Session, business_id: int) -> dict:
    biz, owner = _business(db, business_id)
    actions = db.scalars(select(AdminAction).where(AdminAction.business_id == biz.id)
                         .order_by(AdminAction.id.desc()).limit(50)).all()
    disputes = db.scalars(select(Dispute).where(Dispute.business_id == biz.id).order_by(Dispute.id.desc())).all()
    return {**_row(db, biz, owner), "address": biz.address, "areas": biz.areas or [], "slug": biz.slug,
            "category": biz.category, "ownerPhone": owner.phone, "whatsapp": biz.whatsapp,
            "phoneVerified": bool(biz.phone_verified_at), "upiId": biz.upi_id, "upiName": biz.upi_name,
            "pickupPayment": biz.pickup_payment if biz.kind == "product" else "",
            "depositsEnabled": biz.deposits_enabled, "depositPercent": biz.deposit_percent,
            "refundWindowHours": biz.refund_window_hours, "approvalNote": biz.approval_note,
            "approvalAt": _iso(biz.approval_at),
            "disputes": [_dispute(db, d) for d in disputes],
            "actions": [{"action": a.action, "note": a.note, "at": _iso(a.created_at)} for a in actions]}


def approve(db: Session, admin: User, business_id: int, now: datetime) -> None:
    biz, _ = _business(db, business_id)
    if biz.status != "draft" or biz.approval != "pending":
        raise bad_request("Only a business waiting for approval can be approved.", code="not_pending")
    biz.approval, biz.approval_note, biz.approval_at = "approved", "", now
    log_action(db, admin, "approve", biz.id, "business", biz.id)
    approval.email_owner(db, biz, "CENTRA: your business is approved",
                         f"{biz.name} is approved. Sign in to CENTRA and pay for your plan to go live.")


def reject(db: Session, admin: User, business_id: int, note: str, now: datetime) -> None:
    biz, _ = _business(db, business_id)
    note = " ".join((note or "").split())
    if not note:
        raise bad_request("Write the reason the owner will see.", code="note_required")
    if biz.status != "draft" or biz.approval != "pending":
        raise bad_request("Only a business waiting for approval can be rejected.", code="not_pending")
    biz.approval, biz.approval_note, biz.approval_at = "rejected", note[:255], now
    log_action(db, admin, "reject", biz.id, "business", biz.id, note)
    approval.email_owner(db, biz, "CENTRA: your business needs changes",
                         f"CENTRA couldn't approve {biz.name} yet.\n\nReason: {note}\n\n"
                         "Sign in, fix the details and submit again.")


def strike(db: Session, admin: User, business_id: int, delta: int, note: str) -> int:
    biz, _ = _business(db, business_id)
    if delta not in (1, -1):
        raise bad_request("A strike is added or removed one at a time.")
    if delta == -1 and biz.strikes == 0:
        raise bad_request("This business has no strikes.")
    biz.strikes += delta
    log_action(db, admin, "strike_add" if delta == 1 else "strike_remove", biz.id, "business", biz.id, note)
    return biz.strikes


def suspend(db: Session, admin: User, business_id: int, note: str) -> None:
    biz, _ = _business(db, business_id)
    if biz.status != "active":
        raise bad_request("Only a live business can be suspended.", code="not_active")
    biz.status = "suspended"           # hidden from customers (booking, store, search all need "active")
    log_action(db, admin, "suspend", biz.id, "business", biz.id, note)
    approval.email_owner(db, biz, "CENTRA: your page is suspended",
                         f"{biz.name} is hidden from customers for now." + (f"\n\nReason: {note}" if note else "") +
                         "\n\nYour existing bookings and orders are kept. Contact CENTRA support to resolve this.")


def unsuspend(db: Session, admin: User, business_id: int, note: str) -> None:
    biz, _ = _business(db, business_id)
    if biz.status != "suspended":
        raise bad_request("This business isn't suspended.", code="not_suspended")
    biz.status = "active"
    log_action(db, admin, "unsuspend", biz.id, "business", biz.id, note)


def _payment_row(db: Session, p: Payment) -> dict:
    biz = db.get(Business, p.business_id)
    return {"id": p.id, "businessId": p.business_id, "business": biz.name if biz else "", "amount": p.amount_paise / 100,
            "ref": p.payment_id or "", "status": p.status, "claimedAt": _iso(p.claimed_at),
            "createdAt": _iso(p.created_at), "paidAt": _iso(p.paid_at),
            "renewal": bool(biz and biz.status != "draft")}


def plan_payments(db: Session) -> dict:
    to_check = db.scalars(select(Payment).where(Payment.kind == "subscription", Payment.method == "upi",
                                                Payment.status == "created", Payment.claimed_at.is_not(None))
                          .order_by(Payment.claimed_at)).all()
    recent = db.scalars(select(Payment).where(Payment.kind == "subscription", Payment.method == "upi",
                                              Payment.status.in_(("paid", "failed")))
                        .order_by(Payment.id.desc()).limit(50)).all()
    return {"toCheck": [_payment_row(db, p) for p in to_check], "recent": [_payment_row(db, p) for p in recent]}


def _claimed_upi_payment(db: Session, payment_id: int) -> Payment:
    p = db.get(Payment, payment_id)
    if p is None or p.kind != "subscription" or p.method != "upi":
        raise not_found("Payment not found.")
    if p.status != "created" or p.claimed_at is None:
        raise bad_request("This payment isn't waiting to be checked.", code="not_claimed")
    return p


def plan_received(db: Session, admin: User, payment_id: int, now: datetime) -> None:
    p = _claimed_upi_payment(db, payment_id)
    ref = p.payment_id or ""
    mark_paid(db, p.order_id, ref, now)       # same activation as a Razorpay payment
    log_action(db, admin, "plan_received", p.business_id, "payment", p.id, f"UPI ref {ref}")
    biz = db.get(Business, p.business_id)
    if biz:
        approval.email_owner(db, biz, "CENTRA: payment received",
                             f"We received your plan payment of ₹{p.amount_paise / 100:,.2f}. {biz.name} is live.")


def plan_not_received(db: Session, admin: User, payment_id: int, note: str) -> None:
    p = _claimed_upi_payment(db, payment_id)
    ref = upi_plan.not_received(db, p)
    log_action(db, admin, "plan_not_received", p.business_id, "payment", p.id,
               f"UPI ref {ref}" + (f" · {note}" if note else ""))


def _dispute(db: Session, d: Dispute) -> dict:
    biz = db.get(Business, d.business_id)
    b = db.get(Booking, d.booking_id) if d.booking_id else None
    c = db.get(Customer, b.customer_id) if b else None
    booking = None
    if b:
        booking = {"code": b.code, "status": b.status, "start": _iso(b.start_at), "total": b.total_paise / 100,
                   "deposit": b.deposit_paise / 100, "depositStatus": b.deposit_status, "depositMode": b.deposit_mode,
                   "upiRef": b.upi_ref, "upiClaimedAt": _iso(b.upi_claimed_at), "cancelledAt": _iso(b.cancelled_at),
                   "refundWindowHours": b.refund_window_hours, "createdAt": _iso(b.created_at),
                   "customer": c.name if c else "", "customerPhone": c.phone if c else "",
                   "customerEmail": c.email if c else ""}
    return {"id": d.id, "businessId": d.business_id, "business": biz.name if biz else "",
            "businessPhone": biz.phone if biz else "", "raisedBy": d.raised_by, "reason": d.reason,
            "status": d.status, "decision": d.decision, "createdAt": _iso(d.created_at),
            "resolvedAt": _iso(d.resolved_at), "booking": booking}


def list_disputes(db: Session, status: str) -> list[dict]:
    if status not in ("open", "resolved", "all"):
        raise bad_request("Choose a valid filter.")
    q = select(Dispute).order_by(Dispute.id.desc() if status != "open" else Dispute.id)
    if status != "all":
        q = q.where(Dispute.status == status)
    return [_dispute(db, d) for d in db.scalars(q.limit(200)).all()]


def resolve_dispute(db: Session, admin: User, dispute_id: int, decision: str, now: datetime) -> None:
    d = db.get(Dispute, dispute_id)
    if d is None:
        raise not_found("Dispute not found.")
    if d.status != "open":
        raise bad_request("This dispute is already resolved.", code="already_resolved")
    decision = " ".join((decision or "").split())
    if not decision:
        raise bad_request("Write the decision.", code="decision_required")
    d.status, d.decision, d.resolved_at, d.resolved_by = "resolved", decision[:2000], now, admin.id
    log_action(db, admin, "dispute_resolve", d.business_id, "dispute", d.id, decision)


def actions(db: Session) -> list[dict]:
    rows = db.execute(select(AdminAction, User.email, Business.name)
                      .join(User, User.id == AdminAction.admin_user_id)
                      .outerjoin(Business, Business.id == AdminAction.business_id)
                      .order_by(AdminAction.id.desc()).limit(200)).all()
    return [{"id": a.id, "action": a.action, "admin": email, "business": name or "", "businessId": a.business_id,
             "target": f"{a.target_type}:{a.target_id}" if a.target_type else "", "note": a.note,
             "at": _iso(a.created_at)} for a, email, name in rows]
