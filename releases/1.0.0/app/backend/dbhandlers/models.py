"""
dbhandlers/models.py
--------------------
Every table. Every business-owned row carries business_id, and every
query in the dashboard services filters on it.

Money is stored as integer paise (₹1 = 100 paise) so there is never a
rounding error. Datetimes are naive UTC. Business-facing clock times
(opening hours, staff shifts, breaks) are "HH:MM" strings in the
business's local time (Asia/Kolkata).
"""
from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    JSON, Boolean, Date, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from dbhandlers.database import Base, utcnow


# ---------------------------------------------------------------- identity
class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(120))
    phone: Mapped[str] = mapped_column(String(32), default="")
    password_hash: Mapped[str] = mapped_column(String(255))
    email_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    # Lockout ladder state (services/auth/lockout.py)
    failed_attempts: Mapped[int] = mapped_column(Integer, default=0)
    lock_level: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class SessionToken(Base):
    __tablename__ = "sessions"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    # CENTRA admin only: when this session passed the admin one-time code (services/admin/auth.py).
    admin_verified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class PendingSignup(Base):
    """Owner details held until the email OTP is verified; then a User is created."""
    __tablename__ = "pending_signups"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True)
    name: Mapped[str] = mapped_column(String(120))
    phone: Mapped[str] = mapped_column(String(32), default="")
    password_hash: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class OtpCode(Base):
    __tablename__ = "otp_codes"
    id: Mapped[int] = mapped_column(primary_key=True)
    purpose: Mapped[str] = mapped_column(String(32))          # signup | reset | manage_booking | business_phone | customer_phone
    target: Mapped[str] = mapped_column(String(254), index=True)  # lower-cased email, or +91 phone
    ref: Mapped[str] = mapped_column(String(64), default="")  # e.g. booking code
    code_hash: Mapped[str] = mapped_column(String(64))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------- tenancy
class Business(Base):
    __tablename__ = "businesses"
    id: Mapped[int] = mapped_column(primary_key=True)
    owner_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    slug: Mapped[str | None] = mapped_column(String(60), unique=True, nullable=True)
    name: Mapped[str] = mapped_column(String(120), default="")
    category: Mapped[str] = mapped_column(String(60), default="")
    business_type: Mapped[str] = mapped_column(String(60), default="")
    address: Mapped[str] = mapped_column(String(255), default="")
    city: Mapped[str] = mapped_column(String(80), default="")
    # Up to N (pricing.json limits.search_areas) localities: areas[0] = where the business is,
    # the rest = nearby areas the owner wants to appear in for "near me in <area>" searches.
    areas: Mapped[list] = mapped_column(JSON, default=list)
    phone: Mapped[str] = mapped_column(String(32), default="")
    whatsapp: Mapped[str] = mapped_column(String(32), default="")
    working_days: Mapped[list] = mapped_column(JSON, default=list)   # ["Mon", ...]
    open_time: Mapped[str] = mapped_column(String(5), default="09:00")
    close_time: Mapped[str] = mapped_column(String(5), default="19:00")
    show_pricing: Mapped[bool] = mapped_column(Boolean, default=True)
    allow_multiple: Mapped[bool] = mapped_column(Boolean, default=True)
    default_interval: Mapped[int] = mapped_column(Integer, default=30)
    logo_url: Mapped[str] = mapped_column(String(500), default="")
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft | active | suspended
    signup_draft: Mapped[dict] = mapped_column(JSON, default=dict)    # resume data for the wizard
    deposits_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    deposit_percent: Mapped[int] = mapped_column(Integer, default=10)
    refund_window_hours: Mapped[int] = mapped_column(Integer, default=24)
    plan: Mapped[str] = mapped_column(String(10), default="Base")       # Base | Top
    billing: Mapped[str] = mapped_column(String(10), default="monthly") # monthly | pack
    meta_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    plan_active_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    top_setup_status: Mapped[str] = mapped_column(String(20), default="")  # "" | pending | done
    linked_account_id: Mapped[str] = mapped_column(String(64), default="")  # Razorpay Route
    upi_id: Mapped[str] = mapped_column(String(100), default="")     # deposits are paid straight to this UPI id
    upi_name: Mapped[str] = mapped_column(String(100), default="")   # name the UPI id is registered to
    phone_verified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # WhatsApp OTP
    sound_alerts: Mapped[bool] = mapped_column(Boolean, default=True)
    # "service" (bookings) | "product" (a store: inventory + pickup orders). Existing rows are "service".
    kind: Mapped[str] = mapped_column(String(10), default="service")
    # Stores only: how pickup orders are paid. "shop" (at the counter) | "upi" (store's UPI id, owner confirms)
    # | "centra" (online through Razorpay Route, held until the pickup code is scanned).
    pickup_payment: Mapped[str] = mapped_column(String(10), default="shop")
    # CENTRA approval before the plan can be paid. "" = older row (treated as approved once it is no longer a
    # draft; see services/admin/approval.py) | pending | approved | rejected
    approval: Mapped[str] = mapped_column(String(12), default="")
    approval_note: Mapped[str] = mapped_column(String(255), default="")   # the reason shown when rejected
    approval_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    strikes: Mapped[int] = mapped_column(Integer, default=0)              # given by the CENTRA admin by hand
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Membership(Base):
    __tablename__ = "memberships"
    __table_args__ = (UniqueConstraint("user_id", "business_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(20), default="owner")  # owner only (no staff logins)


# ---------------------------------------------------------------- catalog
class Service(Base):
    __tablename__ = "services"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(String(255), default="")
    price_paise: Mapped[int] = mapped_column(Integer, default=0)
    duration_min: Mapped[int] = mapped_column(Integer, default=30)
    interval_min: Mapped[int] = mapped_column(Integer, default=30)
    shown: Mapped[bool] = mapped_column(Boolean, default=True)
    suspended_until: Mapped[date | None] = mapped_column(Date, nullable=True)
    suspended_forever: Mapped[bool] = mapped_column(Boolean, default=False)
    sort: Mapped[int] = mapped_column(Integer, default=0)


class Staff(Base):
    __tablename__ = "staff"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    role: Mapped[str] = mapped_column(String(80), default="")
    working_days: Mapped[list] = mapped_column(JSON, default=list)
    start_time: Mapped[str] = mapped_column(String(5), default="09:00")
    end_time: Mapped[str] = mapped_column(String(5), default="19:00")
    break_start: Mapped[str] = mapped_column(String(5), default="")
    break_end: Mapped[str] = mapped_column(String(5), default="")
    interval_min: Mapped[int | None] = mapped_column(Integer, nullable=True)
    shown: Mapped[bool] = mapped_column(Boolean, default=True)
    suspended_until: Mapped[date | None] = mapped_column(Date, nullable=True)
    suspended_forever: Mapped[bool] = mapped_column(Boolean, default=False)


class StaffLeave(Base):
    __tablename__ = "staff_leave"
    __table_args__ = (UniqueConstraint("staff_id", "leave_date"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), index=True)
    staff_id: Mapped[int] = mapped_column(ForeignKey("staff.id", ondelete="CASCADE"), index=True)
    leave_date: Mapped[date] = mapped_column(Date)
    reason: Mapped[str] = mapped_column(String(120), default="")


class Closure(Base):
    """
    type = range    -> start_date..end_date inclusive
           weekly   -> weekday (0=Mon .. 6=Sun)
           monthly  -> day_of_month (1..31)
           yearly   -> month + day_of_month (fixed calendar date every year)
           festival -> festival_key, dates looked up in shared/config/festivals.json
    """
    __tablename__ = "closures"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), index=True)
    type: Mapped[str] = mapped_column(String(10))
    label: Mapped[str] = mapped_column(String(80))
    note: Mapped[str] = mapped_column(String(255), default="")
    start_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    end_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    weekday: Mapped[int | None] = mapped_column(Integer, nullable=True)
    day_of_month: Mapped[int | None] = mapped_column(Integer, nullable=True)
    month: Mapped[int | None] = mapped_column(Integer, nullable=True)
    festival_key: Mapped[str] = mapped_column(String(40), default="")


# ---------------------------------------------------------------- bookings
class Customer(Base):
    __tablename__ = "customers"
    __table_args__ = (UniqueConstraint("business_id", "email"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    email: Mapped[str] = mapped_column(String(254))
    phone: Mapped[str] = mapped_column(String(32))
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Booking(Base):
    __tablename__ = "bookings"
    __table_args__ = (
        Index("ix_bookings_business_start", "business_id", "start_at"),
        Index("ix_bookings_staff_start", "staff_id", "start_at"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), index=True)
    code: Mapped[str] = mapped_column(String(16), unique=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), index=True)
    staff_id: Mapped[int | None] = mapped_column(ForeignKey("staff.id", ondelete="SET NULL"), nullable=True)
    start_at: Mapped[datetime] = mapped_column(DateTime)   # UTC
    end_at: Mapped[datetime] = mapped_column(DateTime)     # UTC
    local_date: Mapped[date] = mapped_column(Date, index=True)
    status: Mapped[str] = mapped_column(String(20), index=True)
    total_paise: Mapped[int] = mapped_column(Integer, default=0)
    deposit_paise: Mapped[int] = mapped_column(Integer, default=0)
    deposit_status: Mapped[str] = mapped_column(String(20), default="not_required")
    upi_ref: Mapped[str] = mapped_column(String(40), default="")  # UPI reference the customer gave when claiming payment
    # UPI deposits: when the customer said "I've paid" (the owner's answer deadline counts from here).
    upi_claimed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    upi_reminder_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    hold_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    refund_window_hours: Mapped[int] = mapped_column(Integer, default=24)  # snapshot at booking time
    note: Mapped[str] = mapped_column(String(500), default="")
    source: Mapped[str] = mapped_column(String(10), default="online")    # online | manual
    manage_nonce: Mapped[str] = mapped_column(String(32), default="")
    manage_token_hash: Mapped[str] = mapped_column(String(64), default="", index=True)
    manage_token_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    reminder_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    # Customer verified their WhatsApp number (manage link) -> may get a rating link after the visit.
    verified_phone: Mapped[str] = mapped_column(String(16), default="")   # +91XXXXXXXXXX that was verified
    customer_phone_verified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # How the deposit is taken: "" (none) | "upi" (straight to the business) | "centra" (10% via Razorpay to CENTRA).
    deposit_mode: Mapped[str] = mapped_column(String(10), default="")
    # CENTRA deposit check-in: the owner enters the customer's 4-digit PIN (derived, never stored).
    checked_in_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    checkin_attempts: Mapped[int] = mapped_column(Integer, default=0)
    # Quiet-hour offer snapshot: the percent taken off the whole bill and which offer gave it.
    discount_percent: Mapped[int] = mapped_column(Integer, default=0)
    offer_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    items: Mapped[list["BookingItem"]] = relationship(cascade="all, delete-orphan", lazy="selectin")


class BookingItem(Base):
    """Snapshot of each service at booking time (later price edits don't change old bookings)."""
    __tablename__ = "booking_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    booking_id: Mapped[int] = mapped_column(ForeignKey("bookings.id", ondelete="CASCADE"), index=True)
    service_id: Mapped[int | None] = mapped_column(ForeignKey("services.id", ondelete="SET NULL"), nullable=True)
    name: Mapped[str] = mapped_column(String(120))
    price_paise: Mapped[int] = mapped_column(Integer, default=0)
    duration_min: Mapped[int] = mapped_column(Integer, default=30)


# ---------------------------------------------------------------- money
class Subscription(Base):
    __tablename__ = "subscriptions"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), index=True)
    owner_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    plan: Mapped[str] = mapped_column(String(10))
    billing: Mapped[str] = mapped_column(String(10))
    amount_paise: Mapped[int] = mapped_column(Integer)
    months: Mapped[int] = mapped_column(Integer)
    free_months: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(10), default="pending")  # pending | active | failed
    period_start: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    period_end: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Payment(Base):
    __tablename__ = "payments"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(15))   # deposit | subscription | pickup
    booking_id: Mapped[int | None] = mapped_column(ForeignKey("bookings.id", ondelete="SET NULL"), nullable=True)
    subscription_id: Mapped[int | None] = mapped_column(ForeignKey("subscriptions.id", ondelete="SET NULL"), nullable=True)
    order_id: Mapped[str] = mapped_column(String(64), unique=True)
    payment_id: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    amount_paise: Mapped[int] = mapped_column(Integer)
    pickup_order_id: Mapped[int | None] = mapped_column(ForeignKey("pickup_orders.id", ondelete="SET NULL"), nullable=True)
    status: Mapped[str] = mapped_column(String(12), default="created")  # created | paid | failed | refunded
    refund_id: Mapped[str] = mapped_column(String(64), default="")
    payout_status: Mapped[str] = mapped_column(String(20), default="")  # deposits: route_held | manual_pending | ""
    # CENTRA deposits only: the held Route transfer to the business and where the money ended up.
    transfer_id: Mapped[str] = mapped_column(String(64), default="")
    fee_paise: Mapped[int] = mapped_column(Integer, default=0)   # Razorpay's fee on the payment (incl. GST)
    # "" | transfer_pending | held | release_pending | released | keep_pending | kept_by_centra | refunded
    settlement: Mapped[str] = mapped_column(String(20), default="")
    # Plan payments: "" (Razorpay) | "upi" (paid to CENTRA's UPI id, confirmed by the admin). For "upi",
    # payment_id holds the 12-digit UPI reference the owner gave, and claimed_at when they gave it.
    method: Mapped[str] = mapped_column(String(10), default="")
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class WebhookEvent(Base):
    __tablename__ = "webhook_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[str] = mapped_column(String(80), unique=True)
    received_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------- notifications
class Notification(Base):
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), index=True)
    type: Mapped[str] = mapped_column(String(20))   # Booking | Cancellation | System | Summary
    title: Mapped[str] = mapped_column(String(120))
    body: Mapped[str] = mapped_column(String(255), default="")
    unread: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------- quiet-hour offers
class Offer(Base):
    """A percent off the whole bill for online bookings that START inside the window (local time)."""
    __tablename__ = "offers"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), index=True)
    percent: Mapped[int] = mapped_column(Integer)                  # 5-50
    days: Mapped[list] = mapped_column(JSON, default=list)          # ["Mon", ...]
    start_time: Mapped[str] = mapped_column(String(5))              # "HH:MM", window start (inclusive)
    end_time: Mapped[str] = mapped_column(String(5))                # "HH:MM", window end (exclusive)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------- ratings & feedback
class ReviewInvite(Base):
    """One private, one-time rating link per finished booking. Deleted 30 days after use or expiry."""
    __tablename__ = "review_invites"
    id: Mapped[int] = mapped_column(primary_key=True)
    booking_id: Mapped[int] = mapped_column(ForeignKey("bookings.id", ondelete="CASCADE"), unique=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    channels: Mapped[str] = mapped_column(String(40), default="")   # e.g. "email,whatsapp"
    sent_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Review(Base):
    """A customer's star rating of a business (1-5 each). Deliberately holds NO booking or customer link."""
    __tablename__ = "reviews"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), index=True)
    on_time: Mapped[int] = mapped_column(Integer)       # started at the booked time
    time_valued: Mapped[int] = mapped_column(Integer)   # felt their time was valued
    honoured: Mapped[int] = mapped_column(Integer)      # booking honoured as booked
    book_again: Mapped[int] = mapped_column(Integer)    # would book them through CENTRA again
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class CentraFeedback(Base):
    """Feedback about CENTRA itself, from the same private link. No business, booking or customer link.
    The suggestion text is wiped once it has been emailed in the daily digest; the stars stay."""
    __tablename__ = "centra_feedback"
    id: Mapped[int] = mapped_column(primary_key=True)
    ease_stars: Mapped[int | None] = mapped_column(Integer, nullable=True)
    suggestion: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    emailed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class JobRun(Base):
    """One row per daily job per India date: stops a job running twice and records how it went."""
    __tablename__ = "job_runs"
    __table_args__ = (UniqueConstraint("name", "run_date"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(40))
    run_date: Mapped[date] = mapped_column(Date)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    outcome: Mapped[str] = mapped_column(String(20), default="running")   # running | ok | failed
    detail: Mapped[str] = mapped_column(String(255), default="")


# ---------------------------------------------------------------- product stores
class CatalogItem(Base):
    """The shared product list every store picks from. Starter rows come from shared/config/catalog_items.json
    (names only: no barcodes, no prices). A barcode is attached the first time a store scans the real packet;
    stores add missing items, which then appear for every store. Prices are never shared: each store sets its own."""
    __tablename__ = "catalog_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    barcode: Mapped[str | None] = mapped_column(String(20), unique=True, nullable=True)
    name: Mapped[str] = mapped_column(String(120), index=True)
    brand: Mapped[str] = mapped_column(String(60), default="")
    size: Mapped[str] = mapped_column(String(30), default="")          # e.g. "500 g", "1 L", "10 tablets"
    category: Mapped[str] = mapped_column(String(40), default="", index=True)
    source: Mapped[str] = mapped_column(String(10), default="store")   # starter | store
    starter_key: Mapped[str | None] = mapped_column(String(80), unique=True, nullable=True)
    added_by_business_id: Mapped[int | None] = mapped_column(ForeignKey("businesses.id", ondelete="SET NULL"), nullable=True)
    times_used: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Product(Base):
    """One item a store sells. stock_qty is what the owner says is on the shelf; reserved_qty is held for
    accepted pickup orders. Customers can order only stock_qty - reserved_qty."""
    __tablename__ = "products"
    __table_args__ = (UniqueConstraint("business_id", "catalog_item_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), index=True)
    catalog_item_id: Mapped[int | None] = mapped_column(ForeignKey("catalog_items.id", ondelete="SET NULL"), nullable=True)
    name: Mapped[str] = mapped_column(String(120))
    brand: Mapped[str] = mapped_column(String(60), default="")
    size: Mapped[str] = mapped_column(String(30), default="")
    category: Mapped[str] = mapped_column(String(40), default="")
    barcode: Mapped[str] = mapped_column(String(20), default="", index=True)
    price_paise: Mapped[int] = mapped_column(Integer, default=0)
    mrp_paise: Mapped[int] = mapped_column(Integer, default=0)
    stock_qty: Mapped[int] = mapped_column(Integer, default=0)
    reserved_qty: Mapped[int] = mapped_column(Integer, default=0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class PickupOrder(Base):
    """A customer's pickup order. Status: requested -> accepted -> (paid) -> ready -> collected, or
    declined | expired | cancelled. pay_status: none | pending | claimed | paid | refunded | refund_due."""
    __tablename__ = "pickup_orders"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), index=True)
    code: Mapped[str] = mapped_column(String(16), unique=True)
    customer_name: Mapped[str] = mapped_column(String(120))
    customer_phone: Mapped[str] = mapped_column(String(32))
    customer_email: Mapped[str] = mapped_column(String(254))
    note: Mapped[str] = mapped_column(String(300), default="")
    status: Mapped[str] = mapped_column(String(12), index=True, default="requested")
    pay_mode: Mapped[str] = mapped_column(String(10), default="shop")     # snapshot of Business.pickup_payment
    pay_status: Mapped[str] = mapped_column(String(12), default="none")
    upi_ref: Mapped[str] = mapped_column(String(40), default="")
    total_paise: Mapped[int] = mapped_column(Integer, default=0)          # sum of accepted (later collected) lines
    paid_paise: Mapped[int] = mapped_column(Integer, default=0)           # what the customer paid (UPI / online)
    refund_paise: Mapped[int] = mapped_column(Integer, default=0)         # owed back (missing items, cancel)
    manage_nonce: Mapped[str] = mapped_column(String(32), default="")
    manage_token_hash: Mapped[str] = mapped_column(String(64), default="", index=True)
    scan_attempts: Mapped[int] = mapped_column(Integer, default=0)
    accept_by: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    pay_by: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    collect_by: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ready_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    collected_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)   # declined / expired / cancelled
    close_reason: Mapped[str] = mapped_column(String(40), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    items: Mapped[list["PickupItem"]] = relationship(cascade="all, delete-orphan", lazy="selectin",
                                                     order_by="PickupItem.id")


class PickupItem(Base):
    """Snapshot of each line: later price edits don't change an order."""
    __tablename__ = "pickup_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("pickup_orders.id", ondelete="CASCADE"), index=True)
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id", ondelete="SET NULL"), nullable=True)
    name: Mapped[str] = mapped_column(String(160))
    price_paise: Mapped[int] = mapped_column(Integer, default=0)
    qty_requested: Mapped[int] = mapped_column(Integer, default=1)
    qty_accepted: Mapped[int] = mapped_column(Integer, default=0)
    qty_collected: Mapped[int] = mapped_column(Integer, default=0)


# ---------------------------------------------------------------- CENTRA admin
class AdminAction(Base):
    """Every action taken in the CENTRA admin panel. Rows are only ever added."""
    __tablename__ = "admin_actions"
    id: Mapped[int] = mapped_column(primary_key=True)
    admin_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    action: Mapped[str] = mapped_column(String(40))        # approve | reject | plan_received | plan_not_received | ...
    business_id: Mapped[int | None] = mapped_column(ForeignKey("businesses.id", ondelete="SET NULL"),
                                                    nullable=True, index=True)
    target_type: Mapped[str] = mapped_column(String(20), default="")   # business | payment | dispute
    target_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    note: Mapped[str] = mapped_column(String(500), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Dispute(Base):
    """A problem with a booking raised by the customer, the business, or the system (an owner who never
    answered a UPI deposit). CENTRA reads both sides and records a decision; it never moves money."""
    __tablename__ = "disputes"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), index=True)
    booking_id: Mapped[int | None] = mapped_column(ForeignKey("bookings.id", ondelete="SET NULL"),
                                                   nullable=True, index=True)
    raised_by: Mapped[str] = mapped_column(String(10))     # customer | business | system
    reason: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(10), default="open")   # open | resolved
    decision: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    resolved_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
