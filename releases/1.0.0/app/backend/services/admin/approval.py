"""
services/admin/approval.py
--------------------------
CENTRA approves every new business before it can pay its plan and go live.

Business.approval:
  ""         an older row from before approvals existed: counts as approved once it is past the draft stage
             (it was already live), and as not yet submitted while it is still a draft
  pending    the owner submitted the sign-up details; waiting for the CENTRA admin
  approved   the admin checked the details; the owner can now pay
  rejected   the admin turned it down (approval_note says why); the owner can edit and submit again

If the owner changes a checked detail (MATERIAL below) after approval and before paying, the business goes
back to "pending", so the admin never approves one UPI id or address and ends up with another.
Service lists, prices, staff and hours can change without a new review.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from app_platform.config import get_settings
from app_platform.logger import get_logger
from dbhandlers.models import Business, User
from services.auth.email_sender import send_email

log = get_logger("admin.approval")

MATERIAL = ("name", "slug", "kind", "category", "business_type", "address", "city", "phone", "upi_id", "upi_name",
            "pickup_payment")


def is_approved(biz: Business) -> bool:
    return biz.approval == "approved" or (biz.approval == "" and biz.status != "draft")


def changed_fields(biz: Business, clean_business: dict) -> list[str]:
    """Checked details that differ between the saved business and newly validated wizard data."""
    return [k for k in MATERIAL if k in clean_business and (getattr(biz, k) or "") != (clean_business[k] or "")]


def mark_pending(db: Session, biz: Business, now: datetime) -> None:
    biz.approval, biz.approval_note, biz.approval_at = "pending", "", None
    db.flush()
    alert_admin(db, biz)
    log.info("business submitted for approval business=%s", biz.id,
             extra={"event": "approval.pending", "business_id": biz.id})


def alert_admin(db: Session, biz: Business) -> None:
    """Best effort email to ALERT_EMAIL. The admin panel's queue is the source of truth."""
    to = get_settings().alert_email
    if not to:
        return
    owner = db.get(User, biz.owner_user_id)
    send_email(to, f"CENTRA: new business to approve: {biz.name}",
               "\n".join(["A business is waiting for approval in the CENTRA admin panel.", "",
                          f"Business: {biz.name}", f"Type: {biz.business_type} ({biz.kind})", f"City: {biz.city}",
                          f"Owner: {owner.name if owner else ''}", "", "Open /admin to review it."]),
               critical=False)


def email_owner(db: Session, biz: Business, subject: str, body: str) -> None:
    owner = db.get(User, biz.owner_user_id)
    if owner:
        send_email(owner.email, subject, body, critical=False)
