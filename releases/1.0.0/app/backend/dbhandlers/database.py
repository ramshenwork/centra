"""
dbhandlers/database.py
----------------------
Builds the SQLAlchemy engine from DATABASE_URL.

- Production: Supabase Postgres. Use the "postgresql+psycopg://" form.
  Supabase's transaction pooler (port 6543) does not support prepared
  statements, so they are switched off below.
- Development / tests: SQLite file under shared/data/.

The app connects with a server-side role, which bypasses Supabase row
level security. Tenant isolation is therefore enforced in the app on
every query (see services/business/access.py) and checked by the
preflight tests.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Iterator

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app_platform.config import get_settings


class Base(DeclarativeBase):
    pass


_engine: Engine | None = None
_SessionLocal: sessionmaker | None = None


def utcnow() -> datetime:
    """All stored datetimes are naive UTC."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _make_engine(url: str) -> Engine:
    if url.startswith("postgres://"):
        url = "postgresql+psycopg://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    if url.startswith("sqlite"):
        engine = create_engine(url, connect_args={"check_same_thread": False})

        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_conn, _):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA journal_mode=WAL")
            cur.close()

        return engine
    return create_engine(
        url,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=5,
        connect_args={"prepare_threshold": None},
    )


def init_engine(url: str | None = None) -> Engine:
    global _engine, _SessionLocal
    url = url or get_settings().database_url
    _engine = _make_engine(url)
    _SessionLocal = sessionmaker(bind=_engine, autoflush=False, expire_on_commit=False)
    return _engine


def get_engine() -> Engine:
    if _engine is None:
        init_engine()
    return _engine  # type: ignore[return-value]


# Columns added after a table already existed (e.g. in Supabase). create_all() only creates
# missing TABLES, never missing columns, so each new column is added here once. Safe to run on
# every start: a column that already exists is skipped.
ADDED_COLUMNS = [
    ("businesses", "areas", {"postgresql": "JSON NOT NULL DEFAULT '[]'::json", "sqlite": "JSON NOT NULL DEFAULT '[]'"}),
    ("businesses", "upi_id", {"postgresql": "VARCHAR(100) NOT NULL DEFAULT ''", "sqlite": "VARCHAR(100) NOT NULL DEFAULT ''"}),
    ("businesses", "upi_name", {"postgresql": "VARCHAR(100) NOT NULL DEFAULT ''", "sqlite": "VARCHAR(100) NOT NULL DEFAULT ''"}),
    ("businesses", "phone_verified_at", {"postgresql": "TIMESTAMP NULL", "sqlite": "DATETIME NULL"}),
    ("bookings", "upi_ref", {"postgresql": "VARCHAR(40) NOT NULL DEFAULT ''", "sqlite": "VARCHAR(40) NOT NULL DEFAULT ''"}),
    ("bookings", "verified_phone", {"postgresql": "VARCHAR(16) NOT NULL DEFAULT ''", "sqlite": "VARCHAR(16) NOT NULL DEFAULT ''"}),
    ("bookings", "customer_phone_verified_at", {"postgresql": "TIMESTAMP NULL", "sqlite": "DATETIME NULL"}),
    ("bookings", "deposit_mode", {"postgresql": "VARCHAR(10) NOT NULL DEFAULT ''", "sqlite": "VARCHAR(10) NOT NULL DEFAULT ''"}),
    ("bookings", "checked_in_at", {"postgresql": "TIMESTAMP NULL", "sqlite": "DATETIME NULL"}),
    ("bookings", "checkin_attempts", {"postgresql": "INTEGER NOT NULL DEFAULT 0", "sqlite": "INTEGER NOT NULL DEFAULT 0"}),
    ("bookings", "discount_percent", {"postgresql": "INTEGER NOT NULL DEFAULT 0", "sqlite": "INTEGER NOT NULL DEFAULT 0"}),
    ("bookings", "offer_id", {"postgresql": "INTEGER NULL", "sqlite": "INTEGER NULL"}),
    ("payments", "transfer_id", {"postgresql": "VARCHAR(64) NOT NULL DEFAULT ''", "sqlite": "VARCHAR(64) NOT NULL DEFAULT ''"}),
    ("payments", "fee_paise", {"postgresql": "INTEGER NOT NULL DEFAULT 0", "sqlite": "INTEGER NOT NULL DEFAULT 0"}),
    ("payments", "settlement", {"postgresql": "VARCHAR(20) NOT NULL DEFAULT ''", "sqlite": "VARCHAR(20) NOT NULL DEFAULT ''"}),
    ("businesses", "kind", {"postgresql": "VARCHAR(10) NOT NULL DEFAULT 'service'", "sqlite": "VARCHAR(10) NOT NULL DEFAULT 'service'"}),
    ("businesses", "pickup_payment", {"postgresql": "VARCHAR(10) NOT NULL DEFAULT 'shop'", "sqlite": "VARCHAR(10) NOT NULL DEFAULT 'shop'"}),
    ("payments", "pickup_order_id", {"postgresql": "INTEGER NULL REFERENCES pickup_orders(id) ON DELETE SET NULL", "sqlite": "INTEGER NULL"}),
    ("businesses", "approval", {"postgresql": "VARCHAR(12) NOT NULL DEFAULT ''", "sqlite": "VARCHAR(12) NOT NULL DEFAULT ''"}),
    ("businesses", "approval_note", {"postgresql": "VARCHAR(255) NOT NULL DEFAULT ''", "sqlite": "VARCHAR(255) NOT NULL DEFAULT ''"}),
    ("businesses", "approval_at", {"postgresql": "TIMESTAMP NULL", "sqlite": "DATETIME NULL"}),
    ("businesses", "strikes", {"postgresql": "INTEGER NOT NULL DEFAULT 0", "sqlite": "INTEGER NOT NULL DEFAULT 0"}),
    ("payments", "method", {"postgresql": "VARCHAR(10) NOT NULL DEFAULT ''", "sqlite": "VARCHAR(10) NOT NULL DEFAULT ''"}),
    ("payments", "claimed_at", {"postgresql": "TIMESTAMP NULL", "sqlite": "DATETIME NULL"}),
    ("sessions", "admin_verified_at", {"postgresql": "TIMESTAMP NULL", "sqlite": "DATETIME NULL"}),
    ("bookings", "upi_claimed_at", {"postgresql": "TIMESTAMP NULL", "sqlite": "DATETIME NULL"}),
    ("bookings", "upi_reminder_sent", {"postgresql": "BOOLEAN NOT NULL DEFAULT FALSE", "sqlite": "BOOLEAN NOT NULL DEFAULT 0"}),
]


def ensure_columns() -> list[str]:
    from sqlalchemy import inspect, text

    engine = get_engine()
    insp = inspect(engine)
    tables = set(insp.get_table_names())
    added = []
    with engine.begin() as conn:
        for table, column, ddl in ADDED_COLUMNS:
            if table in tables and column not in {c["name"] for c in insp.get_columns(table)}:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl[engine.dialect.name]}"))
                added.append(f"{table}.{column}")
    return added


def create_all() -> list[str]:
    from dbhandlers import models  # noqa: F401  (importing registers the tables)
    _ = models

    Base.metadata.create_all(get_engine())
    return ensure_columns() + ensure_row_security()


def ensure_row_security() -> list[str]:
    """Postgres (Supabase) only: switch on row level security for every app table that lacks it.

    Supabase can serve tables in the public schema through its own REST API; with RLS on and no
    policies, that API can read or change nothing. The app is unaffected: it connects as the
    tables' owner, which RLS does not apply to (RLS is not FORCEd). Safe to run on every start.
    Returns e.g. ["rls:reviews"] for tables it changed."""
    from sqlalchemy import text

    engine = get_engine()
    if engine.dialect.name != "postgresql":
        return []
    names = sorted(Base.metadata.tables)
    changed = []
    with engine.begin() as conn:
        rows = conn.execute(text(
            "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = current_schema() AND c.relkind = 'r' AND NOT c.relrowsecurity "
            "AND c.relname = ANY(:names)"), {"names": names}).scalars().all()
        for table in rows:
            conn.execute(text(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY'))
            changed.append(f"rls:{table}")
    return changed


def session_factory() -> sessionmaker:
    if _SessionLocal is None:
        init_engine()
    return _SessionLocal  # type: ignore[return-value]


def get_db() -> Iterator[Session]:
    """FastAPI dependency: one session per request, committed by the handler."""
    db = session_factory()()
    try:
        yield db
    finally:
        db.close()


def is_postgres() -> bool:
    return get_engine().dialect.name == "postgresql"
