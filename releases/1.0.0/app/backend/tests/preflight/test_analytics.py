"""Owner insights: busy-hours heatmap, quiet-hour suggestions, area comparison."""
from datetime import timedelta

from tests.conftest import signup_business


def _past_bookings(slug, slots):
    """slots: [(days_ago, "HH:MM", minutes, status)] -> bookings in the past (India time)."""
    from app_platform.timeutil import local_now, local_to_utc
    from dbhandlers.database import session_factory, utcnow
    from dbhandlers.models import Booking, Business, Customer
    today = local_now(utcnow()).date()
    with session_factory()() as db:
        biz = db.query(Business).filter_by(slug=slug).one()
        cust = Customer(business_id=biz.id, name="P", email=f"p-{slug}@y.com", phone="9876543210")
        db.add(cust)
        db.flush()
        for i, (ago, hhmm, minutes, status) in enumerate(slots):
            d = today - timedelta(days=ago)
            start = local_to_utc(d, hhmm)
            db.add(Booking(business_id=biz.id, code=f"T{slug[:6]}{i:04d}", customer_id=cust.id, start_at=start,
                           end_at=start + timedelta(minutes=minutes), local_date=d, status=status))
        db.commit()
        return today


def _days_ago_for_weekday(today, weekday, count):
    """The last `count` dates (as days-ago) that fall on `weekday` (0=Mon), inside the 8-week window."""
    out, ago = [], 1
    while len(out) < count:
        if (today - timedelta(days=ago)).weekday() == weekday:
            out.append(ago)
        ago += 1
    return out


def test_heatmap_is_booked_minutes_over_open_minutes(app_client):
    from app_platform.timeutil import local_now
    from dbhandlers.database import utcnow
    c = app_client
    signup_business(c, "h1@x.com", "an-heat")                    # no staff: one chair, open 09:00-19:00 daily
    today = local_now(utcnow()).date()
    mondays = _days_ago_for_weekday(today, 0, 3)
    _past_bookings("an-heat", [(mondays[0], "10:00", 60, "completed"), (mondays[1], "10:00", 60, "confirmed"),
                               (mondays[2], "10:30", 60, "cancelled"),             # not counted
                               (mondays[2], "12:30", 60, "completed")])            # split 30 + 30
    r = c.get("/api/dashboard/insights")
    assert r.status_code == 200, r.text
    data = r.json()
    mon = data["cells"][0]
    # 8 Mondays x 60 open minutes per hour = 480; 2 x 60 booked at 10:00 -> 25%.
    assert mon[10] == 25 and mon[11] == 0 and mon[12] == round(100 * 30 / 480) and mon[13] == round(100 * 30 / 480)
    assert mon[8] is None and mon[19] is None                     # closed hours have no capacity
    assert data["hours"] == list(range(9, 19)) and data["bookings"] == 3
    assert data["suggestions"]["ready"] is False and data["suggestions"]["needed"] == 20
    assert "walk-ins" in data["note"]


def test_staff_shifts_and_breaks_set_capacity(app_client):
    from services.offers import insights
    from dbhandlers.database import session_factory, utcnow
    from dbhandlers.models import Business, Staff
    c = app_client
    signup_business(c, "h2@x.com", "an-staff")
    with session_factory()() as db:
        biz = db.query(Business).filter_by(slug="an-staff").one()
        db.add_all([Staff(business_id=biz.id, name="A", working_days=["Mon"], start_time="09:00", end_time="13:00",
                          break_start="11:00", break_end="11:30"),
                    Staff(business_id=biz.id, name="B", working_days=["Mon", "Tue"], start_time="10:00",
                          end_time="12:00")])
        db.commit()
        data = insights.heatmap_data(db, biz, utcnow())
    mon, tue = data["cap"][0], data["cap"][1]
    assert mon[9] == 8 * 60 and mon[10] == 8 * 120 and mon[11] == 8 * (30 + 60) and mon[12] == 8 * 60
    assert tue[9] == 0 and tue[10] == 8 * 60 and tue[12] == 0


def test_suggestions_after_20_bookings(app_client):
    from app_platform.timeutil import local_now
    from dbhandlers.database import utcnow
    c = app_client
    signup_business(c, "h3@x.com", "an-sugg")
    today = local_now(utcnow()).date()
    # Busy mornings (09:00-10:00) on 24 days; everything else empty.
    _past_bookings("an-sugg", [(ago, "09:00", 60, "completed") for ago in range(1, 25)])
    s = c.get("/api/dashboard/insights").json()["suggestions"]
    assert s["ready"] and s["have"] == 24
    top = s["items"][0]
    assert top["start"] == "10:00" and top["end"] == "19:00" and top["fill"] == 0 and len(top["days"]) == 7
    assert today  # (dates are relative to today, India time)


def test_area_comparison_needs_five_peers_and_shows_averages(app_client):
    from dbhandlers.database import session_factory
    from dbhandlers.models import Business
    c = app_client
    signup_business(c, "h4@x.com", "an-area")
    with session_factory()() as db:
        me = db.query(Business).filter_by(slug="an-area").one()
        for i in range(4):
            db.add(Business(owner_user_id=me.owner_user_id, slug=f"peer{i}", name=f"Peer {i}", business_type="Salon",
                            city="hyderabad", areas=["Madhapur"], status="active", working_days=me.working_days,
                            open_time="09:00", close_time="19:00"))
        db.add(Business(owner_user_id=me.owner_user_id, slug="far", name="Far", business_type="Salon",
                        city="Hyderabad", areas=["Kukatpally"], status="active", working_days=me.working_days))
        db.commit()
    area = c.get("/api/dashboard/insights").json()["area"]
    assert area["available"] is False and area["peers"] == 4 and area["cells"] == []
    with session_factory()() as db:
        me = db.query(Business).filter_by(slug="an-area").one()
        db.add(Business(owner_user_id=me.owner_user_id, slug="peer4", name="Peer 4", business_type="salon",
                        city="Hyderabad", areas=["madhapur"], status="active", working_days=me.working_days,
                        open_time="09:00", close_time="19:00"))
        db.commit()
    from app_platform.timeutil import local_now
    from dbhandlers.database import utcnow
    today = local_now(utcnow()).date()
    ago = _days_ago_for_weekday(today, 2, 1)[0]
    _past_bookings("peer4", [(ago, "15:00", 60, "completed")])      # one Wednesday 15:00 at one peer
    area = c.get("/api/dashboard/insights").json()["area"]
    assert area["available"] is True and area["peers"] == 5
    # 1 of 8 Wednesdays full at one of 5 peers: (12.5 rounded -> 12) / 5 peers averaged.
    assert area["cells"][2][15] == round((round(100 * 60 / 480) + 0 * 4) / 5)
    assert "peer4" not in str(area)                                  # averages only, never names


def test_offer_results_count_discount_given(app_client):
    from dbhandlers.database import session_factory
    from dbhandlers.models import Booking, BookingItem, Business, Offer
    c = app_client
    signup_business(c, "h5@x.com", "an-res")
    today = _past_bookings("an-res", [(2, "15:00", 30, "completed"), (3, "15:00", 30, "cancelled")])
    with session_factory()() as db:
        biz = db.query(Business).filter_by(slug="an-res").one()
        o = Offer(business_id=biz.id, percent=20, days=["Mon"], start_time="14:00", end_time="16:00")
        db.add(o)
        db.flush()
        for b in db.query(Booking).filter_by(business_id=biz.id).all():
            b.offer_id, b.discount_percent, b.total_paise = o.id, 20, 40000
            b.items = [BookingItem(name="Cut", price_paise=50000, duration_min=30)]
        db.commit()
    res = c.get("/api/dashboard/insights").json()["offerResults"]
    assert res == {"bookings": 1, "revenue": 400.0, "discount": 100.0, "days": 30}
    assert today
