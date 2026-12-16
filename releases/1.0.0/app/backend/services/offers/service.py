"""
services/offers/service.py
--------------------------
Quiet-hour offers: an owner sets "X% off, these days, from HH:MM to HH:MM".
Up to 3 offers per business, 5-50% each. Every business on every plan can
use them, for every customer.

The offer applies to the WHOLE bill of an online / AI booking whose
appointment STARTS inside the window (start inclusive, end exclusive).
If several offers match, the biggest percent wins. Owner-entered (manual)
bookings never get an offer. The percent is snapshotted on the booking
(Booking.discount_percent / offer_id), so editing or deleting the offer
later doesn't change bookings already made. Booking.total_paise is the
bill AFTER the discount; the BookingItems keep the list prices.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app_platform.errors import bad_request, not_found
from app_platform.logger import get_logger
from app_platform.timeutil import WEEKDAYS, label_12h, to_minutes
from dbhandlers.models import Booking, Offer

log = get_logger("offers")

MAX_OFFERS = 3
MIN_PERCENT, MAX_PERCENT = 5, 50
OFFER_SOURCES = ("online", "ai")


def offers_of(db: Session, business_id: int) -> list[Offer]:
    return db.scalars(select(Offer).where(Offer.business_id == business_id, Offer.active.is_(True))
                      .order_by(Offer.id)).all()


def view(o: Offer) -> dict:
    days = [d for d in WEEKDAYS if d in (o.days or [])]
    return {"id": o.id, "percent": o.percent, "days": days, "start": o.start_time, "end": o.end_time,
            "label": f"{o.percent}% off · {', '.join(days)} · {label_12h(o.start_time)} – {label_12h(o.end_time)}"}


def best_offer(offers: list[Offer], d: date, hhmm: str) -> Offer | None:
    """The biggest offer whose window contains this start time on this date (local)."""
    day = WEEKDAYS[d.weekday()]
    t = to_minutes(hhmm)
    best = None
    for o in offers:
        if day in (o.days or []) and to_minutes(o.start_time) <= t < to_minutes(o.end_time):
            if best is None or o.percent > best.percent:
                best = o
    return best


def discounted(total_paise: int, pct: int) -> int:
    """Bill after the discount, rounded down to whole paise in the customer's favour."""
    return total_paise - (total_paise * pct // 100)


def _validate(percent, days, start: str, end: str) -> tuple[int, list[str], str, str]:
    try:
        pct = int(percent)
    except (TypeError, ValueError):
        raise bad_request("Enter the discount as a whole number.")
    if not (MIN_PERCENT <= pct <= MAX_PERCENT):
        raise bad_request(f"The discount must be between {MIN_PERCENT}% and {MAX_PERCENT}%.")
    clean_days = [d for d in WEEKDAYS if d in (days or [])]
    if not clean_days:
        raise bad_request("Choose at least one day.")
    try:
        s_min, e_min = to_minutes(start), to_minutes(end)
    except (ValueError, AttributeError, TypeError):
        raise bad_request("Choose a valid start and end time.")
    if e_min <= s_min:
        raise bad_request("The end time must be after the start time.")
    return pct, clean_days, f"{s_min // 60:02d}:{s_min % 60:02d}", f"{e_min // 60:02d}:{e_min % 60:02d}"


def create_offer(db: Session, business_id: int, percent, days, start: str, end: str) -> Offer:
    if len(offers_of(db, business_id)) >= MAX_OFFERS:
        raise bad_request(f"You can run up to {MAX_OFFERS} offers. Delete one to add another.", code="offer_limit")
    pct, d, s, e = _validate(percent, days, start, end)
    o = Offer(business_id=business_id, percent=pct, days=d, start_time=s, end_time=e)
    db.add(o)
    db.flush()
    log.info("offer created business=%s percent=%s", business_id, pct,
             extra={"event": "offer.created", "business_id": business_id, "offer": o.id})
    return o


def _owned_offer(db: Session, business_id: int, offer_id: int) -> Offer:
    o = db.get(Offer, offer_id)
    if o is None or o.business_id != business_id or not o.active:
        raise not_found("Offer not found.")
    return o


def update_offer(db: Session, business_id: int, offer_id: int, percent, days, start: str, end: str) -> Offer:
    o = _owned_offer(db, business_id, offer_id)
    o.percent, o.days, o.start_time, o.end_time = _validate(percent, days, start, end)
    db.flush()
    log.info("offer updated business=%s offer=%s", business_id, o.id,
             extra={"event": "offer.updated", "business_id": business_id, "offer": o.id})
    return o


def delete_offer(db: Session, business_id: int, offer_id: int) -> None:
    """Soft delete (active=False) so past bookings can still be counted against it in the results."""
    o = _owned_offer(db, business_id, offer_id)
    o.active = False
    db.flush()
    log.info("offer deleted business=%s offer=%s", business_id, o.id,
             extra={"event": "offer.deleted", "business_id": business_id, "offer": o.id})


def offer_results(db: Session, business_id: int, now: datetime) -> dict:
    """Bookings that used an offer, by appointment date, over the last 30 days."""
    since = (now - timedelta(days=30)).date()
    rows = db.scalars(select(Booking).where(
        Booking.business_id == business_id, Booking.offer_id.is_not(None), Booking.local_date >= since,
        Booking.status.in_(("requested", "confirmed", "completed")))).all()
    revenue = sum(b.total_paise for b in rows)
    listed = sum(sum(i.price_paise for i in b.items) for b in rows)
    return {"bookings": len(rows), "revenue": revenue / 100, "discount": max(listed - revenue, 0) / 100,
            "days": 30}
