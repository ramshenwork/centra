"""
services/admin/dispute_router.py
--------------------------------
Raising a dispute about a service booking (CENTRA settles it in the admin panel).

POST /api/public/manage/dispute                     customer, with the booking's manage token  {token, reason}
POST /api/dashboard/appointments/{bid}/dispute      the business owner                       {reason}
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from dbhandlers.database import get_db, utcnow
from dbhandlers.models import Booking, Business
from middlewares.rate_limit import limit_ip
from services.admin import disputes
from services.booking import engine
from services.business.access import Ctx, owned, owner_ctx

router = APIRouter(tags=["disputes"])


class CustomerDisputeIn(BaseModel):
    token: str
    reason: str = ""


class OwnerDisputeIn(BaseModel):
    reason: str = ""


@router.post("/api/public/manage/dispute")
def customer_dispute(body: CustomerDisputeIn, request: Request, db: Session = Depends(get_db)):
    limit_ip(request, "dispute-customer", 5, 3600)
    now = utcnow()
    b = engine.booking_by_token(db, body.token, now)
    biz = db.get(Business, b.business_id)
    d = disputes.raise_dispute(db, biz, b, "customer", body.reason, now)
    db.commit()
    return {"ok": True, "id": d.id, "message": "Your dispute is with CENTRA support. " + disputes.REPLY_PROMISE}


@router.post("/api/dashboard/appointments/{bid}/dispute")
def owner_dispute(bid: int, body: OwnerDisputeIn, request: Request, ctx: Ctx = Depends(owner_ctx)):
    limit_ip(request, "dispute-owner", 10, 3600)
    b = owned(ctx.db, Booking, bid, ctx.business.id)
    d = disputes.raise_dispute(ctx.db, ctx.business, b, "business", body.reason, utcnow())
    ctx.db.commit()
    return {"ok": True, "id": d.id, "message": "Your dispute is with CENTRA support. " + disputes.REPLY_PROMISE}
