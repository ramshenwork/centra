"""
services/reviews/router.py
--------------------------
POST /api/public/manage/phone/send     {token}        WhatsApp code to the booking's phone
POST /api/public/manage/phone/verify   {token, code}  -> booking may get a rating link after the visit
GET  /api/public/review?t=                            what the private rating page shows
POST /api/public/review                {t, onTime, valued, honoured, again, ease, suggestion}

The manage token is the booking's secret link (valid until the appointment);
the review token is the private one-time link sent after the visit.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app_platform.errors import AppError
from dbhandlers.database import get_db, utcnow
from middlewares.rate_limit import limit_ip
from services.booking import engine
from services.reviews import service

router = APIRouter(tags=["reviews"])


class PhoneSendIn(BaseModel):
    token: str


class PhoneVerifyIn(BaseModel):
    token: str
    code: str


class ReviewIn(BaseModel):
    t: str
    onTime: int | None = None
    valued: int | None = None
    honoured: int | None = None
    again: int | None = None
    ease: int | None = None
    suggestion: str = ""


@router.post("/api/public/manage/phone/send")
def phone_send(body: PhoneSendIn, request: Request, db: Session = Depends(get_db)):
    limit_ip(request, "customer-phone-send", 10, 3600)
    b = engine.booking_by_token(db, body.token, utcnow())
    masked = service.send_customer_code(db, b)
    db.commit()
    return {"ok": True, "phone": masked}


@router.post("/api/public/manage/phone/verify")
def phone_verify(body: PhoneVerifyIn, request: Request, db: Session = Depends(get_db)):
    limit_ip(request, "customer-phone-verify", 30, 600)
    now = utcnow()
    b = engine.booking_by_token(db, body.token, now)
    try:
        service.verify_customer_phone(db, b, body.code, now)
    except AppError:
        db.commit()  # keep the wrong-attempt count
        raise
    db.commit()
    return {"ok": True, "review": service.review_status(b)}


@router.get("/api/public/review")
def review_get(t: str, request: Request, db: Session = Depends(get_db)):
    limit_ip(request, "review", 60, 600)
    return service.review_page(db, t, utcnow())


@router.post("/api/public/review")
def review_post(body: ReviewIn, request: Request, db: Session = Depends(get_db)):
    limit_ip(request, "review-submit", 20, 600)
    answers = {"onTime": body.onTime, "valued": body.valued, "honoured": body.honoured, "again": body.again}
    result = service.submit_review(db, body.t, answers, body.ease, body.suggestion, utcnow())
    db.commit()
    return result
