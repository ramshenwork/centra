"""
wiring/pages.py
---------------
Serves the HTML pages. URL map:

/                   sign-in (landing page)
/signup             business sign-up wizard
/forgot-password    password reset by email OTP
/dashboard          business management (signed-in owners only)
/manage?token=...   customer's booking management link
/review?t=...       private after-visit rating link (never linked from any page; not indexed)
/terms              terms and conditions
/stores             find an item at nearby stores (cross-store search)
/pickup?token=...   customer's pickup order link
/<slug>             a business's public booking page (product stores: the store page)
"""
from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app_platform.config import FRONTEND_DIR
from dbhandlers.database import get_db
from dbhandlers.models import Business, User
from services.auth.sessions import optional_user
from services.business.access import business_for_user

router = APIRouter(include_in_schema=False)
PAGES = FRONTEND_DIR / "pages"
NO_CACHE = {"Cache-Control": "no-cache"}


def page(name: str, status: int = 200) -> FileResponse:
    return FileResponse(PAGES / name, status_code=status, headers=NO_CACHE, media_type="text/html")


@router.get("/health")
def health():
    return {"ok": True}


@router.get("/ready")
def ready(db: Session = Depends(get_db)):
    try:
        db.execute(text("SELECT 1"))
    except Exception:  # noqa: BLE001
        return JSONResponse({"ready": False, "database": False}, status_code=503)
    missing = [p for p in ("signin.html", "signup.html", "management.html", "booking.html", "store.html") if not (PAGES / p).exists()]
    if missing:
        return JSONResponse({"ready": False, "missing_pages": missing}, status_code=503)
    return {"ready": True, "database": True}


@router.get("/")
def signin_page(db: Session = Depends(get_db), user: User | None = Depends(optional_user)):
    if user is not None:
        from services.admin.auth import is_admin_email

        if is_admin_email(user.email):
            return RedirectResponse("/admin", status_code=303)
        biz = business_for_user(db, user)
        return RedirectResponse("/dashboard" if biz and biz.status != "draft" else "/signup", status_code=303)
    return page("signin.html")


@router.get("/signup")
def signup_page():
    return page("signup.html")


@router.get("/forgot-password")
def forgot_page():
    return page("forgot.html")


@router.get("/terms")
def terms_page():
    """The CENTRA deposit numbers in the terms follow the settings (CENTRA_DEPOSIT_PERCENT etc.)."""
    from app_platform.config import get_settings

    s = get_settings()
    html = (PAGES / "terms.html").read_text(encoding="utf-8")
    for key, value in (("{{PICKUP_ACCEPT_MINUTES}}", s.pickup_accept_minutes), ("{{PICKUP_PAY_MINUTES}}", s.pickup_pay_minutes),
                       ("{{PICKUP_COLLECT_HOURS}}", s.pickup_collect_hours),
                       ("{{DEPOSIT_PERCENT}}", s.centra_deposit_percent),
                       ("{{LATE_CANCEL_MINUTES}}", s.late_cancel_minutes),
                       ("{{CHECKIN_GRACE_HOURS}}", s.checkin_grace_hours)):
        html = html.replace(key, str(value))
    return HTMLResponse(html, headers=NO_CACHE)


@router.get("/dashboard")
def dashboard_page(db: Session = Depends(get_db), user: User | None = Depends(optional_user)):
    if user is None:
        return RedirectResponse("/", status_code=303)
    biz = business_for_user(db, user)
    if biz is None or biz.status == "draft":
        return RedirectResponse("/signup", status_code=303)
    return page("management.html")


@router.get("/admin")
def admin_page():
    """The CENTRA admin panel. The page is public HTML; every API behind it checks ADMIN_EMAILS + the code."""
    resp = page("admin.html")
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["X-Robots-Tag"] = "noindex"
    return resp


@router.get("/manage")
def manage_page():
    return page("booking.html")


@router.get("/stores")
def stores_page():
    return page("store.html")


@router.get("/pickup")
def pickup_page():
    resp = page("store.html")
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


@router.get("/review")
def review_page():
    resp = page("review.html")
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


@router.get("/favicon.ico")
def favicon():
    return HTMLResponse("", status_code=204)


@router.get("/{slug}")
def booking_page(slug: str, db: Session = Depends(get_db)):
    biz = db.scalars(select(Business).where(Business.slug == slug.lower())).first()
    if biz is None or biz.status != "active":
        return page("notfound.html", 404)
    return page("store.html" if biz.kind == "product" else "booking.html")
