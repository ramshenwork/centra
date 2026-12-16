"""
services/reviews/service.py
---------------------------
Star ratings for businesses, and feedback about CENTRA itself. Both come
from ONE private link that is sent only after a real visit.

Who can rate (all must hold):
  1. The customer verified their WhatsApp number from the booking's manage
     link before the appointment (verify_customer_phone).
  2. The booking was made online or through an AI assistant (not entered by
     the owner), and its phone is not the business's own phone.
  3. The appointment has ended and the booking is confirmed or completed
     (not cancelled, rejected, expired, a no-show or still unpaid).

Daily (services/jobs/scheduler.py, after 10:00 India time):
  send_review_invites  bookings that ended in the last 3 days -> one private
                       link each, by email and WhatsApp. If no channel worked,
                       it is retried on the next daily run (up to 3 days).
                       Also deletes links used or expired more than 30 days ago.
  send_feedback_digest new CENTRA feedback -> one email to SUPPORT_EMAIL; the
                       suggestion texts are wiped only after it was sent.

The link (/review?t=...) works once and for 7 days. On submit the business
stars go to `reviews` and the CENTRA stars + suggestion go to
`centra_feedback`. Neither table stores the booking or the customer.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta

from sqlalchemy import and_, delete, exists, func, or_, select, update
from sqlalchemy.orm import Session

from app_platform.config import get_settings
from app_platform.errors import AppError, bad_request, not_found
from app_platform.logger import get_logger, mask_phone
from app_platform.timeutil import fmt_local, to_local
from dbhandlers.models import Booking, Business, CentraFeedback, Customer, Review, ReviewInvite
from services.auth import whatsapp_sender
from services.auth.email_sender import send_email
from services.auth.otp import issue_otp, verify_otp
from services.auth.passwords import token_hash
from services.auth.phone_verify import normalize_mobile, phone_key

log = get_logger("reviews")

PHONE_PURPOSE = "customer_phone"
RATEABLE_SOURCES = ("online", "ai")
VERIFY_STATUSES = ("awaiting_payment", "requested", "confirmed")
INVITE_STATUSES = ("confirmed", "completed")
INVITE_LOOKBACK = timedelta(days=3)
LINK_DAYS = 7
CLEANUP_AFTER = timedelta(days=30)
SUGGESTION_MAX = 1000
QUESTIONS = ("onTime", "valued", "honoured", "again")


# ------------------------------------------------------------ customer phone verification
def review_status(b: Booking) -> dict:
    """What the manage page needs to show the 'rate this visit later' box."""
    return {"eligible": b.source in RATEABLE_SOURCES, "verified": b.customer_phone_verified_at is not None,
            "available": whatsapp_sender.codes_deliverable()}


def _verify_target(db: Session, b: Booking) -> str:
    if b.source not in RATEABLE_SOURCES:
        raise bad_request("Ratings aren't available for this booking.", code="not_rateable")
    if b.status not in VERIFY_STATUSES:
        raise bad_request("This booking can no longer be changed.", code="booking_closed")
    if not whatsapp_sender.codes_deliverable():
        raise AppError(503, "whatsapp_unavailable", "WhatsApp verification isn't available yet. Please try later.")
    c = db.get(Customer, b.customer_id)
    return normalize_mobile(c.phone if c else "")


def send_customer_code(db: Session, b: Booking) -> str:
    phone = _verify_target(db, b)
    code = issue_otp(db, PHONE_PURPOSE, phone, ref=b.code, what="phone number")
    whatsapp_sender.send_otp(phone, code)
    log.info("customer phone code issued booking=%s phone=%s", b.code, mask_phone(phone),
             extra={"event": "otp.issued", "channel": "whatsapp", "booking": b.code})
    return mask_phone(phone)


def verify_customer_phone(db: Session, b: Booking, code: str, now: datetime) -> None:
    phone = _verify_target(db, b)
    verify_otp(db, PHONE_PURPOSE, phone, code, ref=b.code, channel="WhatsApp message")
    b.verified_phone, b.customer_phone_verified_at = phone, now
    db.flush()
    log.info("customer phone verified booking=%s phone=%s", b.code, mask_phone(phone),
             extra={"event": "phone.customer_verified", "booking": b.code, "business_id": b.business_id})


# ------------------------------------------------------------ public scores
def _avg(v) -> float:
    return round(float(v), 1) if v is not None else 0.0


def ratings_for(db: Session, business_ids: list[int]) -> dict[int, dict]:
    """{business_id: {count, onTime, valued, honoured, again, overall}} for businesses with ratings."""
    if not business_ids:
        return {}
    rows = db.execute(
        select(Review.business_id, func.count(Review.id), func.avg(Review.on_time), func.avg(Review.time_valued),
               func.avg(Review.honoured), func.avg(Review.book_again))
        .where(Review.business_id.in_(business_ids)).group_by(Review.business_id)
    ).all()
    out = {}
    for bid, count, a, b, c, d in rows:
        parts = [_avg(a), _avg(b), _avg(c), _avg(d)]
        out[bid] = {"count": int(count), "onTime": parts[0], "valued": parts[1], "honoured": parts[2],
                    "again": parts[3], "overall": round(sum(parts) / 4, 1)}
    return out


def ratings_of(db: Session, business_id: int) -> dict:
    return ratings_for(db, [business_id]).get(business_id, {"count": 0})


# ------------------------------------------------------------ daily: send links
def _invite_text(biz: Business, b: Booking, link: str) -> tuple[str, str]:
    subject = f"How was your visit to {biz.name}?"
    body = (f"Thanks for booking {biz.name} with CENTRA ({fmt_local(b.start_at)}, booking {b.code}).\n\n"
            "Four quick star questions help other people choose businesses that respect their booked time:\n\n"
            f"    {link}\n\n"
            f"This private link works once and expires in {LINK_DAYS} days. Your answers are anonymous: "
            "the business sees only averages.")
    return subject, body


def send_review_invites(db: Session, now: datetime) -> dict:
    s = get_settings()
    invited = exists().where(ReviewInvite.booking_id == Booking.id)
    rows = db.scalars(select(Booking).where(
        Booking.status.in_(INVITE_STATUSES), Booking.source.in_(RATEABLE_SOURCES),
        Booking.customer_phone_verified_at.is_not(None), Booking.verified_phone != "",
        Booking.end_at <= now, Booking.end_at > now - INVITE_LOOKBACK, ~invited,
    ).order_by(Booking.end_at)).all()
    sent = skipped = unsent = 0
    for b in rows:
        biz = db.get(Business, b.business_id)
        if biz is None or biz.status != "active":
            skipped += 1
            continue
        if phone_key(b.verified_phone) == phone_key(biz.phone):
            log.info("review link skipped (owner's own number) booking=%s", b.code,
                     extra={"event": "review.invite_skipped", "booking": b.code, "reason": "owner_phone"})
            skipped += 1
            continue
        token = secrets.token_urlsafe(24)
        link = f"{s.base_url}/review?t={token}"
        c = db.get(Customer, b.customer_id)
        channels = []
        subject, body = _invite_text(biz, b, link)
        if c and c.email and send_email(c.email, subject, body, critical=False):
            channels.append("email")
        if whatsapp_sender.send_review_request(b.verified_phone, biz.name, token):
            channels.append("whatsapp")
        if not channels:
            unsent += 1
            log.warning("review link not delivered (no working channel) booking=%s; retried next run", b.code,
                        extra={"event": "review.invite_unsent", "booking": b.code, "business_id": biz.id})
            continue
        db.add(ReviewInvite(booking_id=b.id, business_id=biz.id, token_hash=token_hash(token),
                            channels=",".join(channels), sent_at=now, expires_at=now + timedelta(days=LINK_DAYS)))
        db.commit()  # one booking at a time, so a crash later never re-sends these
        sent += 1
        log.info("review link sent booking=%s channels=%s", b.code, ",".join(channels),
                 extra={"event": "review.invite_sent", "booking": b.code, "business_id": biz.id})
    removed = db.execute(delete(ReviewInvite).where(or_(
        and_(ReviewInvite.used_at.is_not(None), ReviewInvite.used_at < now - CLEANUP_AFTER),
        ReviewInvite.expires_at < now - CLEANUP_AFTER,
    ))).rowcount or 0
    db.commit()
    return {"candidates": len(rows), "sent": sent, "skipped": skipped, "unsent": unsent, "links_deleted": removed}


# ------------------------------------------------------------ the private link
def _invite(db: Session, token: str, now: datetime) -> ReviewInvite:
    inv = db.scalars(select(ReviewInvite).where(ReviewInvite.token_hash == token_hash(token or ""))).first()
    if inv is None:
        raise not_found("This link isn't valid.")
    if inv.used_at is not None:
        raise AppError(410, "review_used", "Thanks, this visit has already been rated.")
    if inv.expires_at <= now:
        raise AppError(410, "review_expired", "This rating link has expired.")
    return inv


def review_page(db: Session, token: str, now: datetime) -> dict:
    inv = _invite(db, token, now)
    biz = db.get(Business, inv.business_id)
    b = db.get(Booking, inv.booking_id)
    loc = to_local(b.start_at)
    return {"business": biz.name, "type": biz.business_type,
            "services": [i.name for i in b.items], "date": loc.date().isoformat(), "time": loc.strftime("%H:%M"),
            "expires_at": inv.expires_at.isoformat() + "Z"}


def _stars(value, name: str) -> int | None:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 5:
        raise bad_request("Each answer must be 1 to 5 stars.", code="bad_stars", field=name)
    return value


def submit_review(db: Session, token: str, answers: dict, ease, suggestion: str, now: datetime) -> dict:
    inv = _invite(db, token, now)
    stars = {q: _stars(answers.get(q), q) for q in QUESTIONS}
    given = [q for q in QUESTIONS if stars[q] is not None]
    if given and len(given) != len(QUESTIONS):
        raise bad_request("Please answer all four questions about the business, or none.", code="incomplete")
    ease = _stars(ease, "ease")
    suggestion = (suggestion or "").strip()[:SUGGESTION_MAX]
    if not given and ease is None and not suggestion:
        raise bad_request("Choose some stars before sending.", code="empty_review")
    # Claim the link atomically: a double click or two tabs can only submit once.
    claimed = db.execute(update(ReviewInvite).where(ReviewInvite.id == inv.id, ReviewInvite.used_at.is_(None))
                         .values(used_at=now)).rowcount
    if claimed != 1:
        raise AppError(410, "review_used", "Thanks, this visit has already been rated.")
    if given:
        db.add(Review(business_id=inv.business_id, on_time=stars["onTime"], time_valued=stars["valued"],
                      honoured=stars["honoured"], book_again=stars["again"], created_at=now))
    if ease is not None or suggestion:
        db.add(CentraFeedback(ease_stars=ease, suggestion=suggestion, created_at=now))
    db.flush()
    log.info("review submitted business=%s rated=%s centra_feedback=%s", inv.business_id, bool(given),
             ease is not None or bool(suggestion),
             extra={"event": "review.submitted", "business_id": inv.business_id})
    return {"ok": True}


# ------------------------------------------------------------ daily: CENTRA feedback email
def send_feedback_digest(db: Session, now: datetime) -> dict:
    rows = db.scalars(select(CentraFeedback).where(CentraFeedback.emailed_at.is_(None))
                      .order_by(CentraFeedback.created_at)).all()
    if not rows:
        return {"new": 0, "emailed": False}
    stars = [r.ease_stars for r in rows if r.ease_stars is not None]
    texts = [r for r in rows if r.suggestion]
    lines = [f"New CENTRA feedback: {len(rows)} response(s).", ""]
    if stars:
        lines.append(f"\"Was booking with CENTRA easy?\" average {sum(stars) / len(stars):.1f} / 5 "
                     f"from {len(stars)} rating(s).")
    else:
        lines.append("No ease ratings in this batch.")
    lines += ["", f"Suggestions ({len(texts)}):"]
    for r in texts:
        lines += ["", f"- {to_local(r.created_at).strftime('%d %b %Y %H:%M')} IST", "  " + r.suggestion.replace("\n", "\n  ")]
    if not texts:
        lines.append("(none)")
    lines += ["", "These suggestions are deleted from CENTRA now that this email was sent. They are anonymous: "
                  "no customer, business or booking is attached."]
    s = get_settings()
    ok = send_email(s.support_email, f"CENTRA feedback digest ({len(rows)})", "\n".join(lines), critical=False)
    if not ok:
        log.warning("feedback digest not sent; %s response(s) kept for the next run", len(rows),
                    extra={"event": "feedback.digest_unsent", "pending": len(rows)})
        return {"new": len(rows), "emailed": False}
    for r in rows:
        r.emailed_at, r.suggestion = now, ""
    db.commit()
    log.info("feedback digest sent responses=%s suggestions=%s", len(rows), len(texts),
             extra={"event": "feedback.digest_sent", "responses": len(rows), "suggestions": len(texts)})
    return {"new": len(rows), "emailed": True}
