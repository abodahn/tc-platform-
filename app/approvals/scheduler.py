# -*- coding: utf-8 -*-
"""
Procurement background pass, on its own clock (owner request 2026-11-28).

Before this the overdue checks ran only when somebody opened /procurement (or
the notification poller of a signed-in browser). Now one pass runs:
  * every INTERVAL seconds from a daemon thread, started once per worker process
    on its first request (gunicorn --preload forks after create_app(), and a
    thread started before fork() does not survive into the worker);
  * on POST /api/cron/tick (routes/api.py), because a free Render instance
    sleeps and its thread sleeps with it — .github/workflows/cron-tick.yml.

Every sweep is already idempotent on its own DB stamp; the 'sweep' lease in
proc_job_runs (atomic UPDATE ... WHERE expires_at < now) only stops two
processes running a pass AT THE SAME TIME. A sweep that fails is logged and the
pass moves on; nothing here may raise into a request or kill the thread.

On in production; off in tests / TC_ENV=development unless TC_SCHEDULER=1.
TC_SCHEDULER=0 turns the thread off everywhere (the tick endpoint still works).
"""
import logging
import os
import socket
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

from app.db import get_db

log = logging.getLogger("tc.procurement.scheduler")

INTERVAL = 900          # 15 min between passes per process
FIRST_DELAY = 60        # let the schema bootstrap finish first
LEASE_SECONDS = 600     # a crashed pass frees the lease after this
JOB = "sweep"
_FMT = "%Y-%m-%d %H:%M:%S"


def _sweeps():
    from app.approvals import services as svc, aging, delivery, digest
    return (("escalations", svc.run_escalations),
            ("aging_alerts", aging.run_aging_alerts),
            ("quote_wait", svc.run_quote_wait_sweep),
            ("overdue_deliveries", delivery.run_overdue_alerts),
            ("weekly_digest", digest.maybe_send_weekly))


def _stamp(dt):
    return dt.strftime(_FMT)


def claim(holder, seconds=LEASE_SECONDS, now=None):
    """Take the lease if it is free or expired. True for exactly one caller."""
    now = now or datetime.now(timezone.utc)
    conn = get_db()
    try:
        conn.execute("INSERT OR IGNORE INTO proc_job_runs (job, expires_at) VALUES (?, '')", (JOB,))
        cur = conn.execute(
            "UPDATE proc_job_runs SET holder=?, expires_at=?, ran_at=? "
            "WHERE job=? AND COALESCE(expires_at,'') < ?",
            (holder, _stamp(now + timedelta(seconds=seconds)), _stamp(now), JOB, _stamp(now)))
        conn.commit()
        return (cur.rowcount or 0) == 1
    finally:
        conn.close()


def release(holder):
    conn = get_db()
    try:
        conn.execute("UPDATE proc_job_runs SET expires_at='' WHERE job=? AND holder=?", (JOB, holder))
        conn.commit()
    finally:
        conn.close()


def run_pass():
    """One pass of every sweep under the lease. {sweep: result} or None when
    another process holds the lease."""
    holder = "%s:%d:%s" % (socket.gethostname(), os.getpid(), uuid.uuid4().hex[:8])
    if not claim(holder):
        return None
    out = {}
    try:
        for name, fn in _sweeps():
            try:
                out[name] = fn()
            except Exception:                                # noqa: BLE001
                log.warning("scheduled sweep %s failed", name, exc_info=True)
                out[name] = "error"
                try:   # PostgreSQL: an aborted transaction must not poison the next sweep
                    get_db().rollback()
                except Exception:                            # noqa: BLE001
                    pass
    finally:
        try:
            release(holder)
        except Exception:                                    # noqa: BLE001
            log.warning("scheduler lease release failed", exc_info=True)
    return out


def enabled(app):
    flag = (os.getenv("TC_SCHEDULER") or "").strip()
    if flag in ("0", "1"):
        return flag == "1"
    return not app.testing and os.getenv("TC_ENV", "development").lower() == "production"


_STATE = {"pid": None}
_LOCK = threading.Lock()


def _loop(app):
    time.sleep(FIRST_DELAY)
    while True:
        try:
            if getattr(app, "_db_ready", False):
                with app.app_context():   # its teardown hands the PG connection back
                    run_pass()
        except Exception:                                    # noqa: BLE001
            log.warning("scheduler pass failed", exc_info=True)
        time.sleep(INTERVAL)


def start(app):
    """Start the pass thread once per process (keyed by pid, so a fork restarts it)."""
    with _LOCK:
        if _STATE["pid"] == os.getpid():
            return False
        _STATE["pid"] = os.getpid()
    threading.Thread(target=_loop, args=(app,), name="tc-proc-scheduler", daemon=True).start()
    return True
