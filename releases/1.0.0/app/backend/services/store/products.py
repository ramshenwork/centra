"""
services/store/products.py
--------------------------
A store's own items (table products) and how they get in quickly:
- pick from the shared list (search and tick, or the store pack for the store type),
- scan a barcode with the phone ("scan many": scanning an item you already have adds 1 to its stock),
- type it in,
- CSV upload (name, barcode, price, stock, mrp, brand, size, category).

Stock is an exact count. reserved_qty is held for accepted pickup orders; customers can order only
available = stock_qty - reserved_qty (never below 0). A product is shown to customers only when it is
active AND has a price.
"""
from __future__ import annotations

import csv
import io

from sqlalchemy import select
from sqlalchemy.orm import Session

from app_platform.errors import bad_request, conflict
from app_platform.logger import get_logger
from dbhandlers.database import utcnow
from dbhandlers.models import Business, CatalogItem, Product
from services.business.access import owned
from services.store import catalog

log = get_logger("store.products")

MAX_PRODUCTS = 5000
MAX_STOCK = 100_000
MAX_PRICE_PAISE = 10_000_000      # ₹1,00,000 per unit
MAX_CSV_ROWS = 2000
MAX_CSV_BYTES = 1_000_000
CSV_COLUMNS = ["name", "barcode", "price", "stock", "mrp", "brand", "size", "category"]


def available(p: Product) -> int:
    return max(p.stock_qty - p.reserved_qty, 0)


def listed(p: Product) -> bool:
    """Shown to customers."""
    return bool(p.active and p.price_paise > 0)


def view(p: Product) -> dict:
    return {"id": p.id, "name": p.name, "brand": p.brand, "size": p.size, "category": p.category,
            "barcode": p.barcode, "label": catalog.label(p.name, p.brand, p.size),
            "price": p.price_paise / 100, "mrp": p.mrp_paise / 100 if p.mrp_paise else None,
            "stock": p.stock_qty, "reserved": p.reserved_qty, "available": available(p), "active": p.active,
            "listed": listed(p), "catalogId": p.catalog_item_id}


def products_of(db: Session, biz_id: int, include_inactive: bool = True) -> list[Product]:
    stmt = select(Product).where(Product.business_id == biz_id)
    if not include_inactive:
        stmt = stmt.where(Product.active.is_(True))
    return db.scalars(stmt.order_by(Product.name, Product.id)).all()


# ------------------------------------------------------------------ validation
def _money(value, label: str, required: bool = False) -> int:
    if value in (None, ""):
        if required:
            raise bad_request(f"Enter the {label}.", code="bad_price")
        return 0
    try:
        paise = int(round(float(value) * 100))
    except (TypeError, ValueError):
        raise bad_request(f"The {label} must be a number.", code="bad_price")
    if paise < 0 or paise > MAX_PRICE_PAISE:
        raise bad_request(f"Enter a valid {label} (₹0 to ₹1,00,000).", code="bad_price")
    return paise


def _stock(value) -> int:
    if value in (None, ""):
        return 0
    try:
        n = int(float(value))
    except (TypeError, ValueError):
        raise bad_request("Stock must be a whole number.", code="bad_stock")
    if not 0 <= n <= MAX_STOCK:
        raise bad_request(f"Stock must be between 0 and {MAX_STOCK:,}.", code="bad_stock")
    return n


def _check_limit(db: Session, biz: Business, adding: int = 1) -> None:
    count = len(db.scalars(select(Product.id).where(Product.business_id == biz.id)).all())
    if count + adding > MAX_PRODUCTS:
        raise bad_request(f"A store can list up to {MAX_PRODUCTS:,} products.", code="product_limit")


def _own_by_catalog(db: Session, biz_id: int, catalog_id: int) -> Product | None:
    return db.scalars(select(Product).where(Product.business_id == biz_id,
                                            Product.catalog_item_id == catalog_id)).first()


def own_by_barcode(db: Session, biz_id: int, barcode: str) -> Product | None:
    if not barcode:
        return None
    return db.scalars(select(Product).where(Product.business_id == biz_id, Product.barcode == barcode)).first()


def _from_catalog(biz: Business, c: CatalogItem, price: int, mrp: int, stock: int) -> Product:
    return Product(business_id=biz.id, catalog_item_id=c.id, name=c.name, brand=c.brand, size=c.size,
                   category=c.category, barcode=c.barcode or "", price_paise=price, mrp_paise=mrp, stock_qty=stock)


# ------------------------------------------------------------------ adding
def add_product(db: Session, biz: Business, data: dict) -> Product:
    """data: catalog_id (pick from the shared list) OR name/brand/size/category (new item);
    plus barcode, price, mrp, stock. Returns the store's product (an existing one is updated, not duplicated)."""
    price, mrp, stock = _money(data.get("price"), "price"), _money(data.get("mrp"), "MRP"), _stock(data.get("stock"))
    barcode = catalog.clean_barcode(data.get("barcode", ""))
    if data.get("catalog_id"):
        c = db.get(CatalogItem, int(data["catalog_id"]))
        if c is None:
            raise bad_request("That item isn't in the product list any more.", code="catalog_missing")
        if barcode:
            catalog.link_barcode(db, c, barcode, biz)
    else:
        c = catalog.add_item(db, biz, data.get("name", ""), data.get("brand", ""), data.get("size", ""),
                             data.get("category", ""), barcode)
    p = _own_by_catalog(db, biz.id, c.id) or own_by_barcode(db, biz.id, c.barcode or barcode)
    if p is not None:
        p.active = True
        if data.get("price") not in (None, ""):
            p.price_paise = price
        if data.get("mrp") not in (None, ""):
            p.mrp_paise = mrp
        if data.get("stock") not in (None, ""):
            p.stock_qty = stock
        if c.barcode and not p.barcode:
            p.barcode = c.barcode
        p.updated_at = utcnow()
        db.flush()
        return p
    _check_limit(db, biz)
    p = _from_catalog(biz, c, price, mrp, stock)
    if barcode and not p.barcode:
        p.barcode = barcode
    c.times_used += 1
    db.add(p)
    db.flush()
    return p


def add_many(db: Session, biz: Business, catalog_ids: list[int]) -> dict:
    """Search-and-tick / store pack: add shared items the store doesn't have yet. Price and stock start at 0;
    the owner fills them in (items without a price aren't shown to customers)."""
    ids = list(dict.fromkeys(int(i) for i in catalog_ids if i))[:MAX_CSV_ROWS]
    have = set(db.scalars(select(Product.catalog_item_id).where(Product.business_id == biz.id)).all())
    new_ids = [i for i in ids if i not in have]
    _check_limit(db, biz, len(new_ids))
    items = db.scalars(select(CatalogItem).where(CatalogItem.id.in_(new_ids))).all() if new_ids else []
    for c in items:
        c.times_used += 1
        db.add(_from_catalog(biz, c, 0, 0, 0))
    db.flush()
    return {"added": len(items), "skipped": len(ids) - len(items)}


def add_pack(db: Session, biz: Business, type_key: str) -> dict:
    keys = catalog.pack_keys(type_key)
    if not keys:
        raise bad_request("There's no starter pack for that store type.", code="no_pack")
    ids = db.scalars(select(CatalogItem.id).where(CatalogItem.starter_key.in_(keys))).all()
    return add_many(db, biz, list(ids))


# ------------------------------------------------------------------ editing
def update_product(db: Session, biz: Business, pid: int, data: dict) -> Product:
    p = owned(db, Product, pid, biz.id)
    if data.get("price") is not None:
        p.price_paise = _money(data["price"], "price")
    if data.get("mrp") is not None:
        p.mrp_paise = _money(data["mrp"], "MRP")
    if data.get("stock") is not None:
        p.stock_qty = _stock(data["stock"])
    if data.get("active") is not None:
        p.active = bool(data["active"])
    if data.get("barcode") is not None:
        code = catalog.clean_barcode(data["barcode"])
        if code and code != p.barcode:
            other = own_by_barcode(db, biz.id, code)
            if other and other.id != p.id:
                raise conflict(f"{other.name} already has that barcode in your store.", code="barcode_taken")
            if p.catalog_item_id:
                c = db.get(CatalogItem, p.catalog_item_id)
                if c is not None and not c.barcode:
                    catalog.link_barcode(db, c, code, biz)
        p.barcode = code
    for field, limit in (("name", 120), ("brand", 60), ("size", 30), ("category", 40)):
        if data.get(field) is not None:
            value = " ".join(str(data[field]).split())[:limit]
            if field == "name" and len(value) < 2:
                raise bad_request("Enter the product name.", code="bad_name")
            setattr(p, field, value)
    p.updated_at = utcnow()
    db.flush()
    return p


def remove_product(db: Session, biz: Business, pid: int) -> None:
    """Hidden, not deleted: old pickup orders keep their lines, and the owner can add it back."""
    p = owned(db, Product, pid, biz.id)
    p.active = False
    p.updated_at = utcnow()
    db.flush()


# ------------------------------------------------------------------ scanning
def scan_lookup(db: Session, biz: Business, raw: str) -> dict:
    """What a scanned barcode is: one of the store's products, a shared-list item, or unknown."""
    code = catalog.clean_barcode(raw, required=True)
    p = own_by_barcode(db, biz.id, code)
    if p is not None:
        return {"barcode": code, "match": "product", "product": view(p)}
    c = catalog.by_barcode(db, code)
    if c is not None:
        return {"barcode": code, "match": "catalog", "item": catalog.view(c)}
    return {"barcode": code, "match": "unknown"}


def scan_add(db: Session, biz: Business, raw: str, qty: int = 1) -> Product:
    """'Scan many': each scan of an item the store already has adds qty (default 1) to its stock."""
    code = catalog.clean_barcode(raw, required=True)
    if not 1 <= int(qty) <= 1000:
        raise bad_request("Add between 1 and 1,000 at a time.", code="bad_qty")
    p = own_by_barcode(db, biz.id, code)
    if p is None:
        raise bad_request("This barcode isn't in your store yet. Add the product first.", code="not_in_store")
    p.stock_qty = min(p.stock_qty + int(qty), MAX_STOCK)
    p.active = True
    p.updated_at = utcnow()
    db.flush()
    return p


# ------------------------------------------------------------------ CSV
def csv_template() -> str:
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(CSV_COLUMNS)
    w.writerow(["Toor dal (loose, per kg)", "", "150", "20", "", "", "1 kg", "Dal & pulses"])
    return out.getvalue()


def import_csv(db: Session, biz: Business, data: bytes) -> dict:
    """Adds or updates products from a CSV. Each row is applied on its own; bad rows are reported, not fatal.
    A row matches an existing product by barcode (in this store, then the shared list), else by name."""
    if len(data) > MAX_CSV_BYTES:
        raise bad_request("The file is too large (max 1 MB). Split it into smaller files.", code="csv_too_large")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise bad_request("Save the sheet as CSV (UTF-8) and try again.", code="csv_encoding")
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames or "name" not in [f.strip().lower() for f in reader.fieldnames]:
        raise bad_request("The first row must be the column names: " + ", ".join(CSV_COLUMNS) + ".", code="csv_header")
    added = updated = 0
    errors = []
    for n, row in enumerate(reader, start=2):
        if n - 1 > MAX_CSV_ROWS:
            errors.append({"row": n, "error": f"Only the first {MAX_CSV_ROWS:,} rows are read."})
            break
        r = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        if not any(r.values()):
            continue
        sp = db.begin_nested()
        try:
            code = catalog.clean_barcode(r.get("barcode", ""))
            existing = own_by_barcode(db, biz.id, code)
            if existing is None and r.get("name"):
                existing = db.scalars(select(Product).where(Product.business_id == biz.id,
                                                            Product.name == r["name"][:120])).first()
            if existing is not None:
                update_product(db, biz, existing.id, {
                    "price": r.get("price") or None, "mrp": r.get("mrp") or None, "stock": r.get("stock") or None,
                    "active": True, "barcode": code or None})
                updated += 1
            else:
                c = catalog.by_barcode(db, code) if code else None
                payload = {"price": r.get("price"), "mrp": r.get("mrp"), "stock": r.get("stock")}
                if c is not None:
                    payload["catalog_id"] = c.id
                else:
                    payload.update(name=r.get("name", ""), brand=r.get("brand", ""), size=r.get("size", ""),
                                   category=r.get("category", ""), barcode=code)
                add_product(db, biz, payload)
                added += 1
            sp.commit()
        except Exception as exc:  # noqa: BLE001 - one bad row must not stop the rest
            sp.rollback()
            msg = getattr(exc, "message", None) or "This row couldn't be read."
            errors.append({"row": n, "error": msg})
            if len(errors) >= 200:
                errors.append({"row": n, "error": "Too many errors; stopped reading."})
                break
    log.info("csv import business=%s added=%s updated=%s errors=%s", biz.id, added, updated, len(errors),
             extra={"event": "store.csv_import", "business_id": biz.id, "added": added, "updated": updated,
                    "errors": len(errors)})
    return {"added": added, "updated": updated, "errors": errors}
