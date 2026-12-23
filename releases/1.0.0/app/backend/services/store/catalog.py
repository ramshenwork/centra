"""
services/store/catalog.py
-------------------------
The shared product list (table catalog_items) that every store picks from.

Three layers:
1. Starter list: shared/config/catalog_items.json, copied into the table at startup (seed_starter).
   Names, brands, sizes and categories only: NO barcodes and NO prices (we don't invent either).
2. Grows from stores: an item a store adds that isn't in the list is added for everyone.
3. Barcodes: attached the first time a store scans the real packet and links it to an item.

Prices are never shared between stores: each store sets its own on its own Product row.
"""
from __future__ import annotations

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app_platform.config import load_json_config
from app_platform.errors import bad_request, conflict
from app_platform.logger import get_logger
from dbhandlers.models import Business, CatalogItem

log = get_logger("store.catalog")

MAX_RESULTS = 60


def starter() -> dict:
    return load_json_config("catalog_items")


def store_types() -> list[dict]:
    """[{key, name, icon}] from shared/config/catalog.json (store_types)."""
    return load_json_config("catalog").get("store_types", [])


def store_type(key: str) -> dict | None:
    return next((t for t in store_types() if t["key"] == key), None)


# ------------------------------------------------------------------ barcodes
def clean_barcode(value: str, required: bool = False) -> str:
    """GTIN barcodes (EAN-8, UPC-A, EAN-13, ITF-14): digits only, check digit verified so a mis-scan
    can't be saved. Empty is allowed unless required."""
    code = "".join(ch for ch in str(value or "") if not ch.isspace())
    if not code:
        if required:
            raise bad_request("Scan or type the barcode.", code="bad_barcode")
        return ""
    if not code.isdigit() or len(code) not in (8, 12, 13, 14):
        raise bad_request("That doesn't look like a product barcode (8, 12, 13 or 14 digits).", code="bad_barcode")
    digits = [int(c) for c in code]
    body, check = digits[:-1], digits[-1]
    total = sum(d * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(body)))
    if (10 - total % 10) % 10 != check:
        raise bad_request("That barcode didn't read correctly. Please scan it again.", code="bad_barcode")
    return code


# ------------------------------------------------------------------ seeding
def seed_starter(db: Session) -> int:
    """Copies starter items that aren't in the table yet (matched by their key). Safe on every start."""
    try:
        items = starter().get("items", [])
    except RuntimeError:
        return 0
    have = set(db.scalars(select(CatalogItem.starter_key).where(CatalogItem.starter_key.is_not(None))).all())
    added = 0
    for it in items:
        key = it.get("key")
        if not key or key in have:
            continue
        db.add(CatalogItem(name=it["name"][:120], brand=(it.get("brand") or "")[:60], size=(it.get("size") or "")[:30],
                           category=(it.get("category") or "")[:40], source="starter", starter_key=key[:80]))
        have.add(key)
        added += 1
    if added:
        db.commit()
    return added


def pack_keys(type_key: str) -> list[str]:
    """Starter keys pre-ticked for a store type (the 'store pack')."""
    try:
        items = starter().get("items", [])
    except RuntimeError:
        return []
    return [it["key"] for it in items if it.get("pack") and type_key in (it.get("types") or [])]


# ------------------------------------------------------------------ reading
def view(c: CatalogItem) -> dict:
    return {"id": c.id, "name": c.name, "brand": c.brand, "size": c.size, "category": c.category,
            "barcode": c.barcode or "", "label": label(c.name, c.brand, c.size)}


def label(name: str, brand: str = "", size: str = "") -> str:
    base = name if (not brand or name.lower().startswith(brand.lower())) else f"{brand} {name}"
    return f"{base} · {size}" if size else base


def categories(db: Session) -> list[str]:
    return [c for c in db.scalars(select(CatalogItem.category).distinct().order_by(CatalogItem.category)).all() if c]


def search(db: Session, q: str = "", category: str = "", limit: int = MAX_RESULTS) -> list[CatalogItem]:
    stmt = select(CatalogItem)
    words = [w for w in (q or "").lower().split() if w][:6]
    for w in words:
        like = f"%{w}%"
        stmt = stmt.where(or_(func.lower(CatalogItem.name).like(like), func.lower(CatalogItem.brand).like(like),
                              func.lower(CatalogItem.size).like(like), CatalogItem.barcode == w))
    if category:
        stmt = stmt.where(CatalogItem.category == category)
    return db.scalars(stmt.order_by(CatalogItem.times_used.desc(), CatalogItem.name).limit(min(limit, MAX_RESULTS))).all()


def by_barcode(db: Session, code: str) -> CatalogItem | None:
    return db.scalars(select(CatalogItem).where(CatalogItem.barcode == code)).first() if code else None


# ------------------------------------------------------------------ growing
def add_item(db: Session, biz: Business, name: str, brand: str = "", size: str = "", category: str = "",
             barcode: str = "") -> CatalogItem:
    """A store adds an item that isn't in the shared list. Re-uses an existing row with the same barcode or the
    same name + brand + size instead of creating a duplicate."""
    name = " ".join((name or "").split())[:120]
    if len(name) < 2:
        raise bad_request("Enter the product name.", code="bad_name")
    brand, size = " ".join((brand or "").split())[:60], " ".join((size or "").split())[:30]
    category = " ".join((category or "").split())[:40]
    barcode = clean_barcode(barcode)
    if barcode:
        found = by_barcode(db, barcode)
        if found:
            return found
    same = db.scalars(select(CatalogItem).where(
        func.lower(CatalogItem.name) == name.lower(), func.lower(CatalogItem.brand) == brand.lower(),
        func.lower(CatalogItem.size) == size.lower())).first()
    if same:
        if barcode and not same.barcode:
            same.barcode = barcode
        return same
    c = CatalogItem(name=name, brand=brand, size=size, category=category, barcode=barcode or None, source="store",
                    added_by_business_id=biz.id)
    db.add(c)
    db.flush()
    log.info("catalog item added by store business=%s item=%s", biz.id, c.id,
             extra={"event": "catalog.added", "business_id": biz.id, "item": c.id, "barcode": bool(barcode)})
    return c


def link_barcode(db: Session, c: CatalogItem, barcode: str, biz: Business) -> None:
    """First store to scan a real packet attaches its barcode to a shared item that has none."""
    barcode = clean_barcode(barcode, required=True)
    other = by_barcode(db, barcode)
    if other and other.id != c.id:
        raise conflict(f"That barcode already belongs to {label(other.name, other.brand, other.size)}.",
                       code="barcode_taken")
    if c.barcode and c.barcode != barcode:
        raise conflict("That product already has a different barcode. Add this one as a separate product.",
                       code="barcode_mismatch")
    if not c.barcode:
        c.barcode = barcode
        log.info("barcode linked business=%s item=%s", biz.id, c.id,
                 extra={"event": "catalog.barcode_linked", "business_id": biz.id, "item": c.id})
