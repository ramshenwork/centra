"""
services/jobs/scheduler.py
--------------------------
A small built-in daily timer (no extra service, no external cron).

Every 5 minutes the app checks whether today's jobs (India date) are due:
after 10:00 India time each job runs once per day. The `job_runs` table
row (name + India date, unique) is the claim, so a restart or a second
running copy of the app never runs a job twice. A failed job is retried
after an hour; a run stuck as "running" for 2 hours is taken over.

Jobs, in order:
  review_invites   private rating links for visits that just happened
  feedback_digest  the daily CENTRA feedback email to SUPPORT_EMAIL
  deposit_settlement  CENTRA deposits: retry parked Razorpay steps; keep deposits with no check-in

Every tick (5 minutes) it also closes pickup orders whose timers ran out (run_pickup_timers); the store
pages do the same whenever they are opened, so a timer is never more than a few minutes late.
And every tick it checks UPI deposits the customer marked paid but the owner hasn't answered
(run_upi_deadlines): a reminder half-way through UPI_OWNER_CONFIRM_HOURS, a CENTRA dispute at the end.

Every run logs job.started / job.finished / job.failed with its counts.
Switch it off with SCHEDULER_ENABLED=false (tests do, and call run_due_jobs).
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta

from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import IntegrityError

from app_platform.logger import get_logger
from app_platform.timeutil import local_now
from dbhandlers.database import session_factory, utcnow
from dbhandlers.models import JobRun
from services.payments import centra_deposit
from services.reviews import service as reviews

log = get_logger("jobs")
RUN_AFTER_HOUR = 10          # India time
CHECK_EVERY_SECONDS = 300
RETRY_FAILED_AFTER = timedelta(hours=1)
TAKE_OVER_STUCK_AFTER = timedelta(hours=2)
JOBS = (("review_invites", reviews.send_review_invites), ("feedback_digest", reviews.send_feedback_digest),
        ("deposit_settlement", centra_deposit.sweep))


def _claim(db, name: str, now: datetime) -> bool:
    day = local_now(now).date()
    try:
        db.add(JobRun(name=name, run_date=day, started_at=now))
        db.commit()
        return True
    except IntegrityError:
        db.rollback()
    taken = db.execute(update(JobRun).where(
        JobRun.name == name, JobRun.run_date == day,
        or_(and_(JobRun.outcome == "failed", JobRun.finished_at < now - RETRY_FAILED_AFTER),
            and_(JobRun.outcome == "running", JobRun.started_at < now - TAKE_OVER_STUCK_AFTER)),
    ).values(outcome="running", started_at=now, finished_at=None, detail="")).rowcount
    db.commit()
    return taken == 1


def _finish(db, name: str, now: datetime, outcome: str, detail: str) -> None:
    db.execute(update(JobRun).where(JobRun.name == name, JobRun.run_date == local_now(now).date())
               .values(outcome=outcome, finished_at=now, detail=detail[:255]))
    db.commit()


def run_due_jobs(now: datetime | None = None) -> dict:
    """Runs every job that is due and not yet done today. Returns {job: result or 'not due'/'done'/'failed'}."""
    now = now or utcnow()
    if local_now(now).hour < RUN_AFTER_HOUR:
        return {name: "not due" for name, _ in JOBS}
    out = {}
    for name, fn in JOBS:
        with session_factory()() as db:
            if not _claim(db, name, now):
                out[name] = "done"
                continue
            started = time.monotonic()
            log.info("job started %s", name, extra={"event": "job.started", "job": name})
            try:
                result = fn(db, now)
            except Exception as exc:  # noqa: BLE001 - one job failing must not stop the others
                db.rollback()
                log.error("job failed %s: %s", name, type(exc).__name__, exc_info=True,
                          extra={"event": "job.failed", "job": name})
                _finish(db, name, now, "failed", type(exc).__name__)
                out[name] = "failed"
                continue
            ms = int((time.monotonic() - started) * 1000)
            _finish(db, name, now, "ok", str(result))
            log.info("job finished %s %s", name, result, extra={"event": "job.finished", "job": name, "ms": ms,
                                                                  "result": result})
            out[name] = result
    return out


def run_pickup_timers(now: datetime | None = None) -> int:
    """Every tick (not daily): close pickup orders whose accept / pay / collect timer ran out, then retry
    failed store payouts (pickup.retry_payouts)."""
    from services.store import pickup

    with session_factory()() as db:
        n = pickup.sweep(db, now or utcnow())
    with session_factory()() as db:
        paid_out = pickup.retry_payouts(db, now or utcnow())
    if paid_out:
        log.info("pickup payouts retried %s", paid_out, extra={"event": "job.pickup_payouts", "settled": paid_out})
    if n:
        log.info("pickup timers closed %s order(s)", n, extra={"event": "job.pickup_timers", "closed": n})
    return n


def run_upi_deadlines(now: datetime | None = None) -> int:
    """Every tick: services/admin/disputes.sweep_upi_claims. Returns the number of disputes opened."""
    from services.admin import disputes

    with session_factory()() as db:
        n = disputes.sweep_upi_claims(db, now or utcnow())
    if n:
        log.info("upi deposit deadlines opened %s dispute(s)", n, extra={"event": "job.upi_deadlines", "opened": n})
    return n


async def loop() -> None:
    """Started by the app at startup (wiring/app_runtime.py) when SCHEDULER_ENABLED is on."""
    log.info("daily jobs scheduler on (runs after %02d:00 India time)", RUN_AFTER_HOUR,
             extra={"event": "jobs.scheduler_on"})
    while True:
        try:
            await asyncio.to_thread(run_due_jobs)
        except Exception:  # noqa: BLE001 - e.g. database briefly unreachable; try again next tick
            log.error("scheduler tick failed", exc_info=True, extra={"event": "jobs.tick_failed"})
        try:
            await asyncio.to_thread(run_pickup_timers)
        except Exception:  # noqa: BLE001
            log.error("pickup timers tick failed", exc_info=True, extra={"event": "jobs.pickup_timers_failed"})
        try:
            await asyncio.to_thread(run_upi_deadlines)
        except Exception:  # noqa: BLE001
            log.error("upi deadlines tick failed", exc_info=True, extra={"event": "jobs.upi_deadlines_failed"})
        await asyncio.sleep(CHECK_EVERY_SECONDS)
