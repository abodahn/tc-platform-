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

Every sweep is already idempotent on its own DB stamp, but those stamps are
committed only at the end of a sweep, so two copies of one sweep running at the
same time can both send. The 'sweep' lease in proc_job_runs (atomic UPDATE ...
WHERE expires_at < now) is what stops that: the pass takes it, and so does every
opportunistic trigger (landing page, aging board, notification poller, admin
"escalate now") through exclusive(). A sweep that fails — even on import — is
logged and the pass moves on; nothing here may raise into a request or kill the
thread.

On in production; off in tests / TC_ENV=development unless TC_SCHEDULER=1.
TC_SCHEDULER=0 turns the thread off everywhere (the tick endpoint still works).
"""
import importlib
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
# Well above a worst-case pass (synchronous SMTP, 15 s timeout, up to 3 mails per
# overdue request); release() frees it as soon as the pass ends. A crashed
# holder blocks passes for at most this long.
LEASE_SECONDS = 3600
JOB = "sweep"
_FMT = "%Y-%m-%d %H:%M:%S"


def _lazy(module, fn):
    # imported inside the sweep, so one module that fails to import (e.g. no IANA
    # tz database for the digest) cannot stop the other sweeps
    return lambda: getattr(importlib.import_module("app.approvals." + module), fn)()


def _sweeps():
    return (("escalations", _lazy("services", "run_escalations")),
            # ---- maintenance lane D: due PM work orders (idempotent) + stalled spare-part reminders ----
            ("mnt_parts_pm", lambda: importlib.import_module("app.maintenance.parts_flow").sweep()),
            ("aging_alerts", _lazy("aging", "run_aging_alerts")),
            ("quote_wait", _lazy("services", "run_quote_wait_sweep")),
            ("overdue_deliveries", _lazy("delivery", "run_overdue_alerts")),
            ("weekly_digest", _lazy("digest", "maybe_send_weekly")),
            ("monthly_report", _lazy("monthly_report", "maybe_send_monthly")),
            # queued / retryable market checks: drained in their own thread + lease,
            # so a slow web search never holds this pass
            ("market_checks", _lazy("market_check", "kick")),
            ("budget_deferrals", _lazy("services", "release_deferred")),   # monthly budget

            # --- HR lane A: effective-dated job changes + contract expiry / reminders ---
            ("hrm_lifecycle", lambda: importlib.import_module("app.hrm.core.services").lifecycle_sweep()),
            # ---- HR exits: a leaver's account closes the day after the last working day ----
            ("hrm_exit_access", lambda: importlib.import_module("app.hrm.exit.services").access_sweep()),
            # --- lane B: HR daily attendance build (once per Cairo day; absences -> exceptions) ---
            ("hrm_time_daily_build",
             lambda: importlib.import_module("app.hrm.time.requests").run_daily_build()),
            # ---- HR lane D: day-90 probation-form reminder (P1.4) ----
            ("hrm_day90", lambda: importlib.import_module("app.hrm.onboard.services").remind_day90_sweep()),
            # ---- HR workflow: steps nobody can take, late steps (once per Cairo day) ----
            ("hrm_appr_follow", lambda: importlib.import_module("app.hrm.perf.services").follow_file()),
            ("hrm_wf_overdue", lambda: importlib.import_module("app.hrm.workflow").daily_sweep()),
            # ---- probation: due / overdue / stalled evaluations (once per day) ----
            ("probation_reminders", lambda: importlib.import_module("app.probation.services").maybe_auto_scan()),
            # ---- HR lane J: sent / approved offers past valid_until -> expired ----
            ("hrm_offer_expiry", lambda: importlib.import_module("app.hrm.recruit.extras_j").expire_offers_sweep()),
            # ---- HR lane E: certificate expiry bells (30 days before + lapsed; once per key) ----
            ("hrm_learn_certs", lambda: importlib.import_module("app.hrm.learn.services").cert_sweep()),
            # ---- HR lane E: lifecycle milestone cases (probation / contract end: open, escalate) ----
            ("hrm_perf_lc", lambda: importlib.import_module("app.hrm.perf.services").lc_sweep()),
            # ---- HR lane G: ER appeal windows / answers overdue / hearings, safety + compliance actions, ethics ----
            ("hrm_g_sweep", lambda: importlib.import_module("app.hrm.er.services").sweep()),
            # ---- HR lane H: scheduled news, policy reminders, survey close, birthday / anniversary greetings ----
            ("hrm_engage", lambda: importlib.import_module("app.hrm.engage.services").daily_sweep()),
            # ---- HR lane I: dated HR settings changes take effect; passport-expiry warnings ----
            ("hrm_adm_settings_due", lambda: importlib.import_module("app.hrm.admin.services").apply_due()),
            ("hrm_trv_passports", lambda: importlib.import_module("app.hrm.travel.services").expiry_sweep()),
            # ---- Garments IO: every lane's floor alerts (bottlenecks, DHU, machine stops, CAPA ...) ----
            ("gio_sweep", lambda: importlib.import_module("app.gio.core").sweep_all()),
            # maintenance: SLA breaches + preventive maintenance due (were dashboard-load only)
            ("maintenance_alerts", lambda: importlib.import_module("app.maintenance.notify_flow").sweep()),
            # the four systems' alerts reach the bell (and so Web Push) even when no
            # browser is open to poll /notifications/feed; own thread, throttled
            ("integrated_notifications",
             lambda: importlib.import_module("app.routes.main")._kick_notification_sync()))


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


def exclusive(fn):
    """fn() under the lease; None (fn not run) while anyone else holds it. Every
    caller of a sweep goes through here, so no two copies of a sweep overlap."""
    holder = "%s:%d:%s" % (socket.gethostname(), os.getpid(), uuid.uuid4().hex[:8])
    if not claim(holder):
        return None
    try:
        return fn()
    finally:
        try:
            release(holder)
        except Exception:                                    # noqa: BLE001
            log.warning("scheduler lease release failed", exc_info=True)


def _all_sweeps():
    out = {}
    for name, fn in _sweeps():
        try:
            out[name] = fn()
        except Exception:                                    # noqa: BLE001
            log.warning("scheduled sweep %s failed", name, exc_info=True)
            out[name] = "error"
            try:   # PostgreSQL: an aborted transaction must not poison the next sweep
                get_db().rollback()
            except Exception:                                # noqa: BLE001
                pass
    return out


def run_pass():
    """One pass of every sweep under the lease. {sweep: result} or None when
    another process holds the lease."""
    return exclusive(_all_sweeps)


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
