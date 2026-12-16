"""
services/offers/insights.py
---------------------------
"When is my shop empty?" for the owner's dashboard (GET /api/dashboard/insights).

Busy-hours heatmap (last 8 full weeks, India time)
  For every weekday x hour:  fill % = booked minutes / staff minutes available.
  - Staff minutes: each staff member's shift on the days they work (weekday,
    not on leave, not suspended, not hidden), clipped to the business's
    opening hours, minus their break. A business with no staff counts its
    opening hours once (one chair). Closed days (closures) count nothing.
  - Booked minutes: requested / confirmed / completed bookings, online,
    AI and owner-entered alike. Walk-ins the owner never records are not
    counted, and the page says so.
Quiet-hour suggestions
  Only once there are at least 20 such bookings in the 8 weeks: runs of 2+
  hours in a row that are under 30% full, grouped when several weekdays share
  the same run.
Area comparison
  The same heatmap averaged over other active businesses of the SAME type in
  the SAME city and SAME main area. Shown only when there are at least 5 of
  them, and only as averages (never any one business's numbers).
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app_platform.timeutil import WEEKDAYS, to_local, to_minutes
from dbhandlers.models import Booking, Business, Staff, StaffLeave
from services.booking.availability import to_min

WEEKS = 8
COUNTED = ("requested", "confirmed", "completed")
QUIET_FILL = 30          # under this % full = quiet
MIN_RUN_HOURS = 2
MIN_BOOKINGS = 20
MIN_PEERS = 5
MAX_PEERS = 50
NOTE = "Based on online and owner-entered bookings; walk-ins you don't record aren't counted."


def _add(grid: list[list[float]], wd: int, start: int, end: int, sign: int = 1) -> None:
    """Spread the minutes [start, end) of one day over that weekday's hour buckets (sign=-1 removes them)."""
    t = max(start, 0)
    end = min(end, 24 * 60)
    while t < end:
        h = t // 60
        nxt = min((h + 1) * 60, end)
        grid[wd][h] += sign * (nxt - t)
        t = nxt


def _window(now: datetime) -> tuple[date, date]:
    today = to_local(now).date()
    return today - timedelta(days=WEEKS * 7), today - timedelta(days=1)


def heatmap_data(db: Session, biz: Business, now: datetime) -> dict:
    """Raw minutes per weekday x hour: {"cap": 7x24, "booked": 7x24, "bookings": n}."""
    from services.booking.engine import closures_for, is_open_day, suspended_on

    lo, hi = _window(now)
    cap = [[0.0] * 24 for _ in range(7)]
    booked = [[0.0] * 24 for _ in range(7)]
    open_min, close_min = to_minutes(biz.open_time), to_minutes(biz.close_time)
    closures = closures_for(db, biz.id)
    staff = db.scalars(select(Staff).where(Staff.business_id == biz.id)).all()
    leaves = defaultdict(set)
    for sid, d in db.execute(select(StaffLeave.staff_id, StaffLeave.leave_date).where(
            StaffLeave.business_id == biz.id, StaffLeave.leave_date >= lo, StaffLeave.leave_date <= hi)).all():
        leaves[d].add(sid)
    d = lo
    while d <= hi:
        if is_open_day(biz, closures, d):
            wd = d.weekday()
            if not staff:
                _add(cap, wd, open_min, close_min)
            for st in staff:
                if (not st.shown or WEEKDAYS[wd] not in (st.working_days or []) or st.id in leaves[d]
                        or suspended_on(st, d)):
                    continue
                s, e = max(to_minutes(st.start_time), open_min), min(to_minutes(st.end_time), close_min)
                if e <= s:
                    continue
                _add(cap, wd, s, e)
                bs, be = to_min(st.break_start), to_min(st.break_end)
                if bs is not None and be is not None and be > bs:
                    bs, be = max(bs, s), min(be, e)
                    if be > bs:
                        _add(cap, wd, bs, be, -1)
        d += timedelta(days=1)
    rows = db.scalars(select(Booking).where(
        Booking.business_id == biz.id, Booking.local_date >= lo, Booking.local_date <= hi,
        Booking.status.in_(COUNTED))).all()
    for b in rows:
        s_loc, e_loc = to_local(b.start_at), to_local(b.end_at)
        start = s_loc.hour * 60 + s_loc.minute
        end = (e_loc.hour * 60 + e_loc.minute) if e_loc.date() == s_loc.date() else 24 * 60
        _add(booked, b.local_date.weekday(), start, end)
    return {"cap": cap, "booked": booked, "bookings": len(rows)}


def fill_cells(data: dict) -> list[list[int | None]]:
    """Fill % per weekday x hour; None where nobody works (no capacity)."""
    out = []
    for wd in range(7):
        row = []
        for h in range(24):
            c = data["cap"][wd][h]
            row.append(None if c <= 0 else min(100, round(100 * data["booked"][wd][h] / c)))
        out.append(row)
    return out


def suggestions(cells: list[list[int | None]], bookings: int) -> dict:
    if bookings < MIN_BOOKINGS:
        return {"ready": False, "needed": MIN_BOOKINGS, "have": bookings, "items": []}
    runs = defaultdict(list)     # (start_h, end_h) -> [(weekday, avg fill)]
    for wd in range(7):
        h = 0
        while h < 24:
            if cells[wd][h] is not None and cells[wd][h] < QUIET_FILL:
                s = h
                while h < 24 and cells[wd][h] is not None and cells[wd][h] < QUIET_FILL:
                    h += 1
                if h - s >= MIN_RUN_HOURS:
                    avg = sum(cells[wd][x] for x in range(s, h)) / (h - s)
                    runs[(s, h)].append((wd, avg))
            else:
                h += 1
    items = []
    for (s, e), days in runs.items():
        avg = sum(a for _, a in days) / len(days)
        items.append({"days": [WEEKDAYS[wd] for wd, _ in sorted(days)], "start": f"{s:02d}:00", "end": f"{e:02d}:00",
                      "fill": round(avg), "hours": e - s})
    items.sort(key=lambda i: (i["fill"], -i["hours"] * len(i["days"])))
    return {"ready": True, "needed": MIN_BOOKINGS, "have": bookings, "items": items[:5]}


def _peers(db: Session, biz: Business) -> list[Business]:
    area = (biz.areas or [""])[0].strip().lower() if biz.areas else ""
    if not (biz.business_type and biz.city and area):
        return []
    rows = db.scalars(select(Business).where(
        Business.id != biz.id, Business.status == "active",
        func.lower(Business.business_type) == biz.business_type.strip().lower(),
        func.lower(Business.city) == biz.city.strip().lower())).all()
    return [b for b in rows if b.areas and str(b.areas[0]).strip().lower() == area][:MAX_PEERS]


def area_comparison(db: Session, biz: Business, now: datetime) -> dict:
    peers = _peers(db, biz)
    base = {"type": biz.business_type, "area": (biz.areas or [""])[0] if biz.areas else "", "city": biz.city,
            "peers": len(peers), "needed": MIN_PEERS}
    if len(peers) < MIN_PEERS:
        return {**base, "available": False, "cells": []}
    sums = [[0.0] * 24 for _ in range(7)]
    counts = [[0] * 24 for _ in range(7)]
    for p in peers:
        for wd, row in enumerate(fill_cells(heatmap_data(db, p, now))):
            for h, v in enumerate(row):
                if v is not None:
                    sums[wd][h] += v
                    counts[wd][h] += 1
    cells = [[round(sums[wd][h] / counts[wd][h]) if counts[wd][h] else None for h in range(24)] for wd in range(7)]
    return {**base, "available": True, "cells": cells}


def _avg(cells: list[list[int | None]]) -> int | None:
    vals = [v for row in cells for v in row if v is not None]
    return round(sum(vals) / len(vals)) if vals else None


def insights(db: Session, biz: Business, now: datetime) -> dict:
    from services.offers.service import offer_results

    data = heatmap_data(db, biz, now)
    cells = fill_cells(data)
    lo, hi = _window(now)
    area = area_comparison(db, biz, now)
    open_h, close_m = to_minutes(biz.open_time) // 60, to_minutes(biz.close_time)
    return {
        "from": lo.isoformat(), "to": hi.isoformat(), "weeks": WEEKS, "days": WEEKDAYS,
        "hours": list(range(open_h, (close_m + 59) // 60)) or list(range(24)),
        "cells": cells, "bookings": data["bookings"], "average": _avg(cells),
        "quietBelow": QUIET_FILL, "suggestions": suggestions(cells, data["bookings"]),
        "area": {**area, "average": _avg(area["cells"]) if area["available"] else None},
        "offerResults": offer_results(db, biz.id, now), "note": NOTE,
    }
