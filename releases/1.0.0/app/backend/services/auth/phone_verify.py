"""
services/auth/phone_verify.py
-----------------------------
Business phone verification by WhatsApp one-time code, and the rule that
one phone number belongs to one business.

Flow (sign-up wizard, or Business profile when the number changes):
  send_code(phone)          -> 6-digit code on WhatsApp (services/auth/otp.py rules:
                               hashed, 10 minutes, one use, 5 wrong tries, 60 s cooldown,
                               5 sends per hour per number)
  confirm_code(phone, code) -> business.phone = that number, phone_verified_at = now
  enforce(new_phone)        -> called before a phone number is saved (checkout, profile):
                               * the number must not belong to another business (BLOCKED)
                               * with PHONE_VERIFY_REQUIRED=true it must be the verified number
                               * a changed number loses its verified mark

"Belongs to another business": any other non-draft business with the same
number, plus draft businesses that verified it. Numbers are compared by
their last 10 digits, so "+91 98765 43210", "09876543210" and
"9876543210" are the same number. Placeholder numbers made of one repeated
digit (the demo listings use +91 00000 00000) are ignored.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app_platform.config import get_settings
from app_platform.errors import bad_request, conflict
from app_platform.logger import get_logger, mask_phone
from dbhandlers.models import Business
from services.auth import whatsapp_sender
from services.auth.otp import issue_otp, verify_otp

log = get_logger("phone")
PURPOSE = "business_phone"


def phone_key(raw: str | None) -> str:
    digits = "".join(c for c in (raw or "") if c.isdigit())
    return digits[-10:] if len(digits) >= 10 else digits


def normalize_mobile(raw: str) -> str:
    """Indian mobile number -> +91XXXXXXXXXX (what WhatsApp needs). Raises a friendly error otherwise."""
    digits = "".join(c for c in (raw or "") if c.isdigit())
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if len(digits) != 10 or digits[0] not in "6789":
        raise bad_request("Enter a 10-digit Indian mobile number that has WhatsApp.", code="bad_phone")
    return "+91" + digits


def phone_taken(db: Session, raw: str, exclude_business_id: int | None) -> bool:
    key = phone_key(raw)
    if len(key) < 10 or len(set(key)) == 1:  # too short, or a placeholder like 0000000000 (demo listings)
        return False
    rows = db.execute(select(Business.id, Business.phone, Business.status, Business.phone_verified_at)).all()
    for bid, phone, status, verified_at in rows:
        if bid == exclude_business_id or phone_key(phone) != key:
            continue
        if status != "draft" or verified_at is not None:
            return True
    return False


def _taken_error() -> Exception:
    return conflict("This phone number is already registered to another business on CENTRA. Use a different "
                    f"number, or contact support at {get_settings().support_email}.", code="phone_taken")


def send_code(db: Session, biz: Business, raw: str) -> str:
    phone = normalize_mobile(raw)
    if phone_taken(db, phone, biz.id):
        log.info("phone verification refused: number taken business=%s phone=%s", biz.id, mask_phone(phone),
                 extra={"event": "phone.taken", "business_id": biz.id})
        raise _taken_error()
    code = issue_otp(db, PURPOSE, phone, ref=str(biz.id), what="phone number")
    whatsapp_sender.send_otp(phone, code)
    log.info("phone code issued business=%s phone=%s", biz.id, mask_phone(phone),
             extra={"event": "otp.issued", "channel": "whatsapp", "business_id": biz.id})
    return phone


def confirm_code(db: Session, biz: Business, raw: str, code: str, now: datetime) -> str:
    phone = normalize_mobile(raw)
    verify_otp(db, PURPOSE, phone, code, ref=str(biz.id), channel="WhatsApp message")
    if phone_taken(db, phone, biz.id):
        raise _taken_error()
    biz.phone, biz.phone_verified_at = phone, now
    db.flush()
    log.info("phone verified business=%s phone=%s", biz.id, mask_phone(phone),
             extra={"event": "phone.verified", "business_id": biz.id})
    return phone


def enforce(db: Session, biz: Business, new_raw: str) -> None:
    """Call BEFORE biz.phone is overwritten with new_raw."""
    if phone_taken(db, new_raw, biz.id):
        raise _taken_error()
    same = bool(biz.phone) and phone_key(new_raw) == phone_key(biz.phone)
    if get_settings().phone_verify_required and not (same and biz.phone_verified_at):
        raise bad_request("Verify this phone number on WhatsApp first: tap “Send code” next to it.",
                          code="phone_unverified")
    if not same:
        biz.phone_verified_at = None
