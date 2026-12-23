"""
services/store/router.py
------------------------
Product stores. Dashboard routes use owner_ctx (the signed-in owner's own store, never an id from the browser)
and owned() for every row id. Public routes are the store page, pickup orders and cross-store search.

Dashboard (/api/dashboard/store, stores only)
GET    /catalog?q=&category=          shared product list search
GET    /products                      the store's products
POST   /products                      add one (from the list, or a new item); scan-many adds go through /scan-add
POST   /products/bulk                 add several shared items (search-and-tick)
POST   /products/pack                 add the starter pack for the store type
PUT    /products/{id}                 edit price / stock / MRP / barcode / name / show-hide
DELETE /products/{id}                 hide
POST   /scan                          what a barcode is (own product / shared item / unknown)
POST   /scan-add                      scan-many: +qty stock for an own product
POST   /import                        CSV upload
GET    /import-template               CSV template
GET    /pickups                       open orders + last 30 days
POST   /pickups/{id}/accept           {lines:[{item_id, qty}]}
POST   /pickups/{id}/decline          {reason}
POST   /pickups/{id}/ready
POST   /pickups/{id}/payment          {action: received | not_received | refunded}  (UPI orders)
POST   /pickups/{id}/cancel
POST   /pickups/verify                {code}  scanned QR or typed "PK-XXXXXX 123456"
POST   /pickups/{id}/collect          {code, missing:[{item_id, qty}]}
PUT    /settings                      {pickupPayment}

Public
GET  /api/public/stores/{slug}
POST /api/public/stores/{slug}/orders
GET  /api/public/pickup?token=
POST /api/public/pickup/cancel        {token}
POST /api/public/pickup/claim         {token, ref}   "I've paid" by UPI
POST /api/public/pickup/pay           {token}        online checkout (when switched on)
GET  /api/public/search?q=&area=&city=
"""
from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, File, Request, UploadFile
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app_platform.config import get_settings
from app_platform.errors import AppError, bad_request, not_found
from app_platform.logger import get_logger
from dbhandlers.database import get_db, utcnow
from dbhandlers.models import Business, PickupOrder
from middlewares.rate_limit import limit_ip
from services.business.access import Ctx, owned, owner_ctx
from services.store import catalog, pickup, products, search

log = get_logger("store")
dash = APIRouter(prefix="/api/dashboard/store", tags=["store"])
public = APIRouter(tags=["store-public"])


def store_ctx(ctx: Ctx = Depends(owner_ctx)) -> Ctx:
    if ctx.business.kind != "product":
        raise not_found("This page is for product stores.")
    return ctx


# ------------------------------------------------------------------ schemas
class ProductIn(BaseModel):
    catalog_id: int | None = None
    name: str = ""
    brand: str = ""
    size: str = ""
    category: str = ""
    barcode: str = ""
    price: float | str | None = None
    mrp: float | str | None = None
    stock: int | str | None = None


class ProductEdit(BaseModel):
    name: str | None = None
    brand: str | None = None
    size: str | None = None
    category: str | None = None
    barcode: str | None = None
    price: float | str | None = None
    mrp: float | str | None = None
    stock: int | str | None = None
    active: bool | None = None


class BulkIn(BaseModel):
    catalog_ids: list[int]


class BarcodeIn(BaseModel):
    barcode: str
    qty: int = 1


class LineIn(BaseModel):
    item_id: int
    qty: int


class AcceptIn(BaseModel):
    lines: list[LineIn] = []


class ReasonIn(BaseModel):
    reason: str = ""


class ActionIn(BaseModel):
    action: str


class CodeIn(BaseModel):
    code: str


class CollectIn(BaseModel):
    code: str
    missing: list[LineIn] = []


class StoreSettingsIn(BaseModel):
    pickupPayment: str


class OrderLineIn(BaseModel):
    product_id: int
    qty: int


class OrderIn(BaseModel):
    items: list[OrderLineIn]
    name: str
    phone: str
    email: str
    note: str = ""


class TokenIn(BaseModel):
    token: str


class ClaimIn(BaseModel):
    token: str
    ref: str = ""


# ------------------------------------------------------------------ dashboard: products
@dash.get("/catalog")
def catalog_search(q: str = "", category: str = "", ctx: Ctx = Depends(store_ctx)):
    have = set(ctx.db.scalars(select(products.Product.catalog_item_id).where(
        products.Product.business_id == ctx.business.id, products.Product.active.is_(True))).all())
    return {"items": [{**catalog.view(c), "inStore": c.id in have} for c in catalog.search(ctx.db, q, category)],
            "categories": catalog.categories(ctx.db)}


@dash.get("/products")
def list_products(ctx: Ctx = Depends(store_ctx)):
    rows = products.products_of(ctx.db, ctx.business.id)
    return {"products": [products.view(p) for p in rows], "packAvailable": bool(catalog.pack_keys(ctx.business.business_type))}


@dash.post("/products")
def add_product(body: ProductIn, ctx: Ctx = Depends(store_ctx)):
    p = products.add_product(ctx.db, ctx.business, body.model_dump())
    ctx.db.commit()
    return {"ok": True, "product": products.view(p)}


@dash.post("/products/bulk")
def add_bulk(body: BulkIn, ctx: Ctx = Depends(store_ctx)):
    out = products.add_many(ctx.db, ctx.business, body.catalog_ids)
    ctx.db.commit()
    return {"ok": True, **out}


@dash.post("/products/pack")
def add_pack(ctx: Ctx = Depends(store_ctx)):
    out = products.add_pack(ctx.db, ctx.business, ctx.business.business_type)
    ctx.db.commit()
    return {"ok": True, **out}


@dash.put("/products/{pid}")
def edit_product(pid: int, body: ProductEdit, ctx: Ctx = Depends(store_ctx)):
    p = products.update_product(ctx.db, ctx.business, pid, body.model_dump(exclude_none=True))
    ctx.db.commit()
    return {"ok": True, "product": products.view(p)}


@dash.delete("/products/{pid}")
def hide_product(pid: int, ctx: Ctx = Depends(store_ctx)):
    products.remove_product(ctx.db, ctx.business, pid)
    ctx.db.commit()
    return {"ok": True}


@dash.post("/scan")
def scan(body: BarcodeIn, ctx: Ctx = Depends(store_ctx)):
    return products.scan_lookup(ctx.db, ctx.business, body.barcode)


@dash.post("/scan-add")
def scan_add(body: BarcodeIn, ctx: Ctx = Depends(store_ctx)):
    p = products.scan_add(ctx.db, ctx.business, body.barcode, body.qty)
    ctx.db.commit()
    return {"ok": True, "product": products.view(p)}


@dash.post("/import")
async def import_csv(request: Request, file: UploadFile = File(...), ctx: Ctx = Depends(store_ctx)):
    limit_ip(request, "store-import", 20, 3600)
    data = await file.read(products.MAX_CSV_BYTES + 1)
    out = products.import_csv(ctx.db, ctx.business, data)
    ctx.db.commit()
    return {"ok": True, **out}


@dash.get("/import-template")
def import_template(ctx: Ctx = Depends(store_ctx)):
    return PlainTextResponse(products.csv_template(), media_type="text/csv",
                             headers={"Content-Disposition": 'attachment; filename="centra-products.csv"'})


# ------------------------------------------------------------------ dashboard: pickups
def _order(ctx: Ctx, oid: int) -> PickupOrder:
    return owned(ctx.db, PickupOrder, oid, ctx.business.id)


@dash.get("/pickups")
def list_pickups(ctx: Ctx = Depends(store_ctx)):
    now = utcnow()
    pickup.expire_due(ctx.db, now, ctx.business.id)
    ctx.db.commit()
    rows = ctx.db.scalars(select(PickupOrder).where(
        PickupOrder.business_id == ctx.business.id,
        or_(PickupOrder.status.in_(pickup.OPEN), PickupOrder.created_at >= now - timedelta(days=30)))
        .order_by(PickupOrder.created_at.desc()).limit(300)).all()
    return {"orders": [pickup.owner_view(o) for o in rows], "payMode": pickup.pay_mode(ctx.business)}


@dash.post("/pickups/{oid}/accept")
def accept(oid: int, body: AcceptIn, ctx: Ctx = Depends(store_ctx)):
    o = pickup.accept(ctx.db, ctx.business, _order(ctx, oid), {ln.item_id: ln.qty for ln in body.lines}, utcnow())
    ctx.db.commit()
    return {"ok": True, "order": pickup.owner_view(o)}


@dash.post("/pickups/{oid}/decline")
def decline(oid: int, body: ReasonIn, ctx: Ctx = Depends(store_ctx)):
    o = pickup.decline(ctx.db, ctx.business, _order(ctx, oid), body.reason, utcnow())
    ctx.db.commit()
    return {"ok": True, "order": pickup.owner_view(o)}


@dash.post("/pickups/{oid}/ready")
def ready(oid: int, ctx: Ctx = Depends(store_ctx)):
    o = pickup.mark_ready(ctx.db, ctx.business, _order(ctx, oid), utcnow())
    ctx.db.commit()
    return {"ok": True, "order": pickup.owner_view(o)}


@dash.post("/pickups/{oid}/payment")
def payment(oid: int, body: ActionIn, ctx: Ctx = Depends(store_ctx)):
    o = pickup.owner_payment(ctx.db, ctx.business, _order(ctx, oid), body.action, utcnow())
    ctx.db.commit()
    return {"ok": True, "order": pickup.owner_view(o)}


@dash.post("/pickups/{oid}/cancel")
def owner_cancel(oid: int, ctx: Ctx = Depends(store_ctx)):
    o = pickup.cancel(ctx.db, ctx.business, _order(ctx, oid), "owner", utcnow())
    ctx.db.commit()
    return {"ok": True, "order": pickup.owner_view(o)}


@dash.post("/pickups/verify")
def verify(body: CodeIn, request: Request, ctx: Ctx = Depends(store_ctx)):
    limit_ip(request, "pickup-verify", 60, 600)
    try:
        o = pickup.verify_scan(ctx.db, ctx.business, body.code)
    except AppError:
        ctx.db.commit()          # keep the wrong-code count
        raise
    ctx.db.commit()
    return {"ok": True, "order": pickup.owner_view(o)}


@dash.post("/pickups/{oid}/collect")
def collect(oid: int, body: CollectIn, request: Request, ctx: Ctx = Depends(store_ctx)):
    limit_ip(request, "pickup-verify", 60, 600)
    o = _order(ctx, oid)
    code = body.code
    if not code.isdigit():
        code = pickup.parse_scan(code)[1]
    try:
        o = pickup.collect(ctx.db, ctx.business, o, code, {ln.item_id: ln.qty for ln in body.missing}, utcnow())
    except AppError as e:
        if e.code in ("code_wrong", "code_locked"):
            ctx.db.commit()      # keep the wrong-code count; nothing else changed
        raise
    ctx.db.commit()
    return {"ok": True, "order": pickup.owner_view(o)}


@dash.put("/settings")
def store_settings(body: StoreSettingsIn, ctx: Ctx = Depends(store_ctx)):
    biz, mode = ctx.business, body.pickupPayment
    if mode not in ("shop", "upi", "centra"):
        raise bad_request("Choose how customers pay.")
    if mode == "upi" and not (biz.upi_id and biz.upi_name):
        raise bad_request("Add your UPI ID and the name it's registered to first (Payments).", code="upi_required")
    if mode == "centra" and not pickup.online_active(biz):
        raise bad_request("Online payment through CENTRA isn't switched on for your store yet.", code="online_off")
    biz.pickup_payment = mode
    ctx.db.commit()
    log.info("pickup payment mode changed business=%s mode=%s", biz.id, mode,
             extra={"event": "store.pay_mode", "business_id": biz.id, "mode": mode})
    return {"ok": True}


# ------------------------------------------------------------------ public
def _store(db: Session, slug: str) -> Business:
    biz = db.scalars(select(Business).where(Business.slug == slug.lower())).first()
    if biz is None or biz.status != "active" or biz.kind != "product":
        raise not_found("This store page isn't available.")
    return biz


@public.get("/api/public/stores/{slug}")
def store_page(slug: str, db: Session = Depends(get_db)):
    biz = _store(db, slug)
    pickup.expire_due(db, utcnow(), biz.id)
    db.commit()
    return search.store_page(db, biz, pickup.pay_mode(biz), get_settings())


@public.post("/api/public/stores/{slug}/orders")
def place_order(slug: str, body: OrderIn, request: Request, db: Session = Depends(get_db)):
    limit_ip(request, "pickup-order", 20, 3600)
    biz = _store(db, slug)
    o, token = pickup.create_order(db, biz, [ln.model_dump() for ln in body.items], body.name, body.phone,
                                   body.email, body.note, utcnow())
    db.commit()
    return {"ok": True, "code": o.code, "token": token, "order": pickup.customer_view(db, biz, o)}


def _by_token(db: Session, token: str) -> tuple[Business, PickupOrder]:
    o = pickup.order_by_token(db, token)
    biz = db.get(Business, o.business_id)
    if biz is None:
        raise not_found("This order link isn't valid.")
    return biz, o


@public.get("/api/public/pickup")
def pickup_view(token: str, request: Request, db: Session = Depends(get_db)):
    limit_ip(request, "pickup-view", 120, 600)
    biz, o = _by_token(db, token)
    pickup.expire_due(db, utcnow(), biz.id)
    db.commit()
    db.refresh(o)
    return pickup.customer_view(db, biz, o)


@public.post("/api/public/pickup/cancel")
def pickup_cancel(body: TokenIn, request: Request, db: Session = Depends(get_db)):
    limit_ip(request, "pickup-change", 30, 600)
    biz, o = _by_token(db, body.token)
    pickup.cancel(db, biz, o, "customer", utcnow())
    db.commit()
    return pickup.customer_view(db, biz, o)


@public.post("/api/public/pickup/claim")
def pickup_claim(body: ClaimIn, request: Request, db: Session = Depends(get_db)):
    limit_ip(request, "pickup-change", 30, 600)
    biz, o = _by_token(db, body.token)
    pickup.claim_upi(db, biz, o, body.ref, utcnow())
    db.commit()
    return pickup.customer_view(db, biz, o)


@public.post("/api/public/pickup/pay")
def pickup_pay(body: TokenIn, request: Request, db: Session = Depends(get_db)):
    limit_ip(request, "pickup-change", 30, 600)
    biz, o = _by_token(db, body.token)
    out = pickup.checkout(db, biz, o, utcnow())
    db.commit()
    return out


@public.get("/api/public/search")
def search_items(request: Request, q: str = "", area: str = "", city: str = "", db: Session = Depends(get_db)):
    limit_ip(request, "store-search", 60, 60)
    return search.search_items(db, q[:80], area[:60], city[:60])
