"""
services/admin/auth.py
----------------------
Who may use the CENTRA admin panel, and how.

1. The account's email must be listed in ADMIN_EMAILS. Anyone else gets "not found", so the panel does not
   reveal that it exists.
2. The admin signs in like any user (POST /api/auth/signin), then proves it again with a one-time code
   emailed to that address (purpose "admin"). The session row records admin_verified_at; every admin
   action needs it. Signing out, or the session expiring (SESSION_HOURS), ends it.

Email must be switched on (EMAIL_BACKEND smtp) for the code to arrive in production. TEST_OTP_CODE, if set,
makes every code predictable: never set it in production.
"""
from __future__ import annotations

from dataclasses import dataclass

from fastapi import Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app_platform.config import get_settings
from app_platform.errors import AppError, not_found
from dbhandlers.database import get_db
from dbhandlers.models import SessionToken, User
from services.auth.passwords import token_hash
from services.auth.sessions import COOKIE_NAME, optional_user


def is_admin_email(email: str) -> bool:
    return bool(email) and email.strip().lower() in get_settings().admin_emails


@dataclass
class AdminCtx:
    db: Session
    user: User
    session: SessionToken


def admin_user(request: Request, db: Session = Depends(get_db),
               user: User | None = Depends(optional_user)) -> AdminCtx:
    """Signed in with an admin email. The one-time code may not be verified yet."""
    if user is None or not is_admin_email(user.email):
        raise not_found()
    token = request.cookies.get(COOKIE_NAME, "")
    row = db.scalars(select(SessionToken).where(SessionToken.token_hash == token_hash(token))).first()
    if row is None:
        raise not_found()
    return AdminCtx(db, user, row)


def admin_ctx(ctx: AdminCtx = Depends(admin_user)) -> AdminCtx:
    """Signed in with an admin email AND this session passed the one-time code."""
    if ctx.session.admin_verified_at is None:
        raise AppError(401, "admin_code_required", "Enter the code we emailed you to open the admin panel.")
    return ctx
