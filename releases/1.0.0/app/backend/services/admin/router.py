"""
services/admin/router.py
------------------------
The CENTRA admin panel API (page: /admin). Only ADMIN_EMAILS accounts; everyone else gets 404.
Every request after the one-time code needs admin_ctx (services/admin/auth.py).

GET  /api/admin/me                                 signed in as admin? code verified?
POST /api/admin/code/send                          email a one-time code to the admin
POST /api/admin/code/verify                        code -> this session may use the panel
GET  /api/admin/overview                           counts for the home screen
GET  /api/admin/businesses?filter=                 pending | approved | rejected | active | suspended | draft | all
GET  /api/admin/businesses/{id}
POST /api/admin/businesses/{id}/approve
POST /api/admin/businesses/{id}/reject             {note}  (shown to the owner)
POST /api/admin/businesses/{id}/strike             {delta: 1 | -1, note}
POST /api/admin/businesses/{id}/suspend            {note}
POST /api/admin/businesses/{id}/unsuspend          {note}
GET  /api/admin/plan-payments                      UPI plan payments to check, and recent ones
POST /api/admin/plan-payments/{id}/received        the money is in CENTRA's bank account -> plan active
POST /api/admin/plan-payments/{id}/not-received    {note}
GET  /api/admin/disputes?status=                   open | resolved | all
POST /api/admin/disputes/{id}/resolve              {decision}
GET  /api/admin/actions                            the last 200 admin actions
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from app_platform.logger import get_logger, mask_email
from dbhandlers.database import utcnow
from middlewares.rate_limit import limit_ip
from services.admin import service
from services.admin.auth import AdminCtx, admin_ctx, admin_user
from services.auth.email_sender import otp_email, send_email
from services.auth.otp import issue_otp, verify_otp

router = APIRouter(prefix="/api/admin", tags=["admin"])
log = get_logger("admin.auth")


class CodeIn(BaseModel):
    code: str


class NoteIn(BaseModel):
    note: str = ""


class StrikeIn(BaseModel):
    delta: int = 1
    note: str = ""


class DecisionIn(BaseModel):
    decision: str = ""


@router.get("/me")
def me(ctx: AdminCtx = Depends(admin_user)):
    return {"email": ctx.user.email, "name": ctx.user.name, "verified": ctx.session.admin_verified_at is not None}


@router.post("/code/send")
def code_send(request: Request, ctx: AdminCtx = Depends(admin_user)):
    limit_ip(request, "admin-code-send", 5, 600)
    email = ctx.user.email.lower()
    code = issue_otp(ctx.db, "admin", email)
    subject, body = otp_email(code, "admin")
    send_email(email, subject, body)              # critical: raises if email can't be sent
    ctx.db.commit()
    log.info("admin code sent to=%s", mask_email(email), extra={"event": "admin.code_sent"})
    return {"ok": True}


@router.post("/code/verify")
def code_verify(body: CodeIn, request: Request, ctx: AdminCtx = Depends(admin_user)):
    limit_ip(request, "admin-code-verify", 10, 600)
    verify_otp(ctx.db, "admin", ctx.user.email.lower(), body.code.strip())
    ctx.session.admin_verified_at = utcnow()
    service.log_action(ctx.db, ctx.user, "sign_in", None)
    ctx.db.commit()
    return {"ok": True}


@router.get("/overview")
def overview(ctx: AdminCtx = Depends(admin_ctx)):
    return service.overview(ctx.db)


@router.get("/businesses")
def businesses(filter: str = "pending", ctx: AdminCtx = Depends(admin_ctx)):  # noqa: A002 - query name
    return {"businesses": service.list_businesses(ctx.db, filter)}


@router.get("/businesses/{business_id}")
def business(business_id: int, ctx: AdminCtx = Depends(admin_ctx)):
    return service.business_detail(ctx.db, business_id)


def _write(request: Request, name: str) -> None:
    limit_ip(request, f"admin-{name}", 60, 300)


@router.post("/businesses/{business_id}/approve")
def approve(business_id: int, request: Request, ctx: AdminCtx = Depends(admin_ctx)):
    _write(request, "approve")
    service.approve(ctx.db, ctx.user, business_id, utcnow())
    ctx.db.commit()
    return {"ok": True}


@router.post("/businesses/{business_id}/reject")
def reject(business_id: int, body: NoteIn, request: Request, ctx: AdminCtx = Depends(admin_ctx)):
    _write(request, "reject")
    service.reject(ctx.db, ctx.user, business_id, body.note, utcnow())
    ctx.db.commit()
    return {"ok": True}


@router.post("/businesses/{business_id}/strike")
def strike(business_id: int, body: StrikeIn, request: Request, ctx: AdminCtx = Depends(admin_ctx)):
    _write(request, "strike")
    n = service.strike(ctx.db, ctx.user, business_id, body.delta, body.note)
    ctx.db.commit()
    return {"ok": True, "strikes": n}


@router.post("/businesses/{business_id}/suspend")
def suspend(business_id: int, body: NoteIn, request: Request, ctx: AdminCtx = Depends(admin_ctx)):
    _write(request, "suspend")
    service.suspend(ctx.db, ctx.user, business_id, body.note)
    ctx.db.commit()
    return {"ok": True}


@router.post("/businesses/{business_id}/unsuspend")
def unsuspend(business_id: int, body: NoteIn, request: Request, ctx: AdminCtx = Depends(admin_ctx)):
    _write(request, "unsuspend")
    service.unsuspend(ctx.db, ctx.user, business_id, body.note)
    ctx.db.commit()
    return {"ok": True}


@router.get("/plan-payments")
def plan_payments(ctx: AdminCtx = Depends(admin_ctx)):
    return service.plan_payments(ctx.db)


@router.post("/plan-payments/{payment_id}/received")
def plan_received(payment_id: int, request: Request, ctx: AdminCtx = Depends(admin_ctx)):
    _write(request, "plan")
    service.plan_received(ctx.db, ctx.user, payment_id, utcnow())
    ctx.db.commit()
    return {"ok": True}


@router.post("/plan-payments/{payment_id}/not-received")
def plan_not_received(payment_id: int, body: NoteIn, request: Request, ctx: AdminCtx = Depends(admin_ctx)):
    _write(request, "plan")
    service.plan_not_received(ctx.db, ctx.user, payment_id, body.note)
    ctx.db.commit()
    return {"ok": True}


@router.get("/disputes")
def disputes(status: str = "open", ctx: AdminCtx = Depends(admin_ctx)):
    return {"disputes": service.list_disputes(ctx.db, status)}


@router.post("/disputes/{dispute_id}/resolve")
def resolve(dispute_id: int, body: DecisionIn, request: Request, ctx: AdminCtx = Depends(admin_ctx)):
    _write(request, "dispute")
    service.resolve_dispute(ctx.db, ctx.user, dispute_id, body.decision, utcnow())
    ctx.db.commit()
    return {"ok": True}


@router.get("/actions")
def actions(ctx: AdminCtx = Depends(admin_ctx)):
    return {"actions": service.actions(ctx.db)}
