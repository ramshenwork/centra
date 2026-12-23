"""
services/store/search.py
------------------------
Customer-facing reads: one store's page, and "who has this item near me" across stores.
Only active stores, active products with a price, and units available online (stock - reserved) are shown.
Costs, other stores' data and owner details are never returned.
"""
from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app_platform.timeutil import label_12h
from dbhandlers.models import Business, Product
from services.store import catalog
from services.store.products import available, listed

MAX_STORE_ITEMS = 2000
MAX_HITS = 40


def public_product(p: Product) -> dict:
    return {"id": p.id, "name": p.name, "brand": p.brand, "size": p.size, "category": p.category,
            "label": catalog.label(p.name, p.brand, p.size), "price": p.price_paise / 100,
            "mrp": p.mrp_paise / 100 if p.mrp_paise > p.price_paise else None, "available": available(p)}


def store_page(db: Session, biz: Business, pay_mode: str, s) -> dict:
    items = db.scalars(select(Product).where(Product.business_id == biz.id, Product.active.is_(True),
                                             Product.price_paise > 0)
                       .order_by(Product.category, Product.name).limit(MAX_STORE_ITEMS)).all()
    t = catalog.store_type(biz.business_type) or {}
    return {
        "slug": biz.slug, "name": biz.name, "type": t.get("name", biz.category), "icon": t.get("icon", "🛍"),
        "address": ", ".join(x for x in [biz.address, biz.city] if x), "city": biz.city, "areas": biz.areas or [],
        "phone": biz.phone, "logo": biz.logo_url, "days": biz.working_days or [],
        "hours": f"{label_12h(biz.open_time)} – {label_12h(biz.close_time)}",
        "payMode": pay_mode, "acceptMinutes": s.pickup_accept_minutes, "payMinutes": s.pickup_pay_minutes,
        "collectHours": s.pickup_collect_hours,
        "products": [public_product(p) for p in items],
        "categories": sorted({p.category for p in items if p.category}),
    }


def _norm(s: str) -> str:
    return " ".join((s or "").lower().split())


def search_items(db: Session, q: str, area: str = "", city: str = "") -> dict:
    """Stores that have the item available now. Stores listing the customer's area come first."""
    words = [w for w in _norm(q).split() if len(w) >= 2][:6]
    if not words:
        return {"query": q, "results": []}
    stmt = select(Product, Business).join(Business, Business.id == Product.business_id).where(
        Business.kind == "product", Business.status == "active", Product.active.is_(True), Product.price_paise > 0,
        Product.stock_qty > Product.reserved_qty)
    for w in words:
        like = f"%{w}%"
        stmt = stmt.where(func.lower(Product.name + " " + Product.brand + " " + Product.size).like(like))
    if city.strip():
        stmt = stmt.where(func.lower(Business.city).like(f"%{_norm(city)}%"))
    rows = db.execute(stmt.limit(400)).all()
    a = _norm(area)
    stores: dict[int, dict] = {}
    for p, b in rows:
        if not listed(p):
            continue
        entry = stores.get(b.id)
        if entry is None:
            areas = [_norm(x) for x in (b.areas or [])]
            match = "listed area" if a and any(a == x or a in x or x in a for x in areas if x) else ""
            entry = stores[b.id] = {"slug": b.slug, "name": b.name, "city": b.city, "areas": b.areas or [],
                                    "address": ", ".join(x for x in [b.address, b.city] if x),
                                    "hours": f"{label_12h(b.open_time)} – {label_12h(b.close_time)}",
                                    "match": match, "items": []}
        if len(entry["items"]) < 8:
            entry["items"].append(public_product(p))
    results = sorted(stores.values(), key=lambda e: (e["match"] != "listed area", -len(e["items"]), e["name"]))
    return {"query": q, "area": area, "results": results[:MAX_HITS]}
