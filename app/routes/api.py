"""
TC Platform — JSON API.

  GET  /api/health             platform self health (public, lightweight)
  GET  /api/status             live status of every integrated system (auth)
  GET  /api/status/<key>       live status of one system (auth)
  POST /api/integrations/sync  update integrated-system URLs (admin creds; used
                               by GO_ONLINE.ps1 to push fresh tunnel URLs)
  POST /api/maintenance/machine-event  one TC Terminal machine event, from the LAN
                               bridge (X-TC-Token = TC_MACHINE_EVENT_TOKEN)
  POST /api/cron/tick          one procurement background pass (X-TC-Cron-Token =
                               TC_CRON_TOKEN; 404 while that is unset)
"""
import hmac
import os
import re
import sys
from flask import Blueprint, jsonify, request, current_app
from werkzeug.security import check_password_hash

from config import Config
from app import maint_mode
from app.db import get_db, log_audit, pg_host_kind, pg_internal_failure, pg_db_region
from app.accounts import services as accsvc
from app.auth import login_required
from app.security import has_permission
from app.services import health as health_svc

bp = Blueprint("api", __name__, url_prefix="/api")


@bp.route("/health")
def health():
    """Platform self-health (public, no auth). Always returns HTTP 200 so the
    Render health check passes; reports DB connectivity in the payload.
    Engine-agnostic: a tiny SELECT 1 works on both SQLite and PostgreSQL."""
    # This is Render's healthCheckPath, and Render gives it FIVE SECONDS. It used
    # to open a database connection and run a query — measured at 1.7s when the
    # service is idle and far worse while it is booting or under load. So the
    # health check timed out, Render declared the deploy failed and replaced the
    # instance, and no new code could ship. A health check must not depend on the
    # slow thing it is reporting on.
    #
    # The default answer is now local and instant: the schema bootstrap records
    # whether it reached the database, and that is what gets reported. Pass
    # ?deep=1 for a real probe with timings — for diagnosis, never for monitoring.
    import time
    deep = request.args.get("deep") in ("1", "true", "yes")
    t_conn = t_query = None
    pooled = None
    if deep:
        db_ok = False
        try:
            t0 = time.perf_counter()
            conn = get_db()
            t_conn = round((time.perf_counter() - t0) * 1000)
            pooled = getattr(conn, "_pooled", None)
            try:
                t1 = time.perf_counter()
                conn.execute("SELECT 1").fetchone()
                t_query = round((time.perf_counter() - t1) * 1000)
                db_ok = True
            finally:
                conn.close()
        except Exception:
            db_ok = False
    else:
        # No round trip: the bootstrap thread already knows, and a request that
        # rendered a page proves reachability better than another SELECT 1 does.
        db_ok = bool(getattr(current_app, "_db_ready", False))
    engine = "postgresql" if (Config.DATABASE_URL or "").startswith(("postgres://", "postgresql://")) else "sqlite"
    return jsonify({
        "ok": True,
        "service": "tc-platform",
        "tz": Config.TC_TZ,
        # Never anything but 200/online for the boot window itself: a service that
        # is up but still bootstrapping is starting, not broken, and failing the
        # check here is what took the deploys down.
        "status": "online" if db_ok else "starting",
        "database": "connected" if db_ok else ("unreachable" if deep else "pending"),
        # Whether the app is actually SERVING pages, which is not the same
        # question as whether a probe can reach the database: the schema
        # bootstrap may still be pending, in which case every data page returns
        # the 503 "database unavailable" screen. Ops needs both facts.
        "schema_ready": bool(getattr(current_app, "_db_ready", False)),
        # ?maintenance=1 is that page asking whether it may reload. The host's own
        # check gets the last known answer and never waits for the database.
        "maintenance": bool(maint_mode.state() if request.args.get("maintenance")
                            else maint_mode.last_known()),
        # Why the bootstrap failed, if it did. Without this the only symptom is
        # schema_ready:false and no way to find the cause from outside.
        "bootstrap_error": getattr(current_app, "_db_boot_error", None),
        # Steps the bootstrap skipped after an error. The details are in the log only.
        "bootstrap_failures": getattr(current_app, "_db_boot_failed", 0),
        "engine": engine,
        "db_connect_ms": t_conn,
        "db_query_ms": t_query,
        "db_pooled": pooled,
        # internal | external — which Render network the connection took.
        # A silent fallback to the external host charges a public-internet
        # round trip to every statement on every page, and looked exactly
        # like success until this was reported. Category only, never the
        # hostname: this endpoint is public.
        "db_host": pg_host_kind() if deep else None,
        # Why the private host was refused ("dns" = the web service and the
        # database are in different regions), and the database's own region
        # to compare against the service's. Categories only.
        "db_internal_fail": pg_internal_failure() if deep else None,
        "db_region": pg_db_region() if deep else None,
        "python": sys.version.split()[0],
        "env": Config.ENV,
    })


@bp.route("/cron/tick", methods=["POST"])
def cron_tick():
    """One procurement background pass (app/approvals/scheduler.py) for an outside
    cron, since a sleeping free instance runs no thread. Shared-secret header, no
    session, so CSRF-exempt. Does not exist (404) until TC_CRON_TOKEN is set."""
    token = (os.getenv("TC_CRON_TOKEN") or "").strip()
    if not token:
        return jsonify({"ok": False, "error": "not_found"}), 404
    sent = request.headers.get("X-TC-Cron-Token") or ""
    if not hmac.compare_digest(sent.encode(), token.encode()):
        return jsonify({"ok": False, "error": "forbidden"}), 403
    from app.approvals import scheduler
    out = scheduler.run_pass()
    return jsonify({"ok": True, "ran": out is not None,
                    "result": {k: (v if isinstance(v, (int, str)) or v is None else str(v))
                               for k, v in (out or {}).items()}})


@bp.route("/maintenance/machine-event", methods=["POST"])
def machine_event():
    """A fault, repair or parts event from a TC Terminal: opens and moves its maintenance
    ticket (app/maintenance/machine_events.py). Authenticated by a shared token header,
    not a session, so it is CSRF-exempt. Off (503) until TC_MACHINE_EVENT_TOKEN is set."""
    from app.maintenance import machine_events as mev

    token = Config.MACHINE_EVENT_TOKEN
    if not token:
        return jsonify({"ok": False, "error": "disabled"}), 503
    sent = request.headers.get("X-TC-Token") or ""
    if not hmac.compare_digest(sent.encode(), token.encode()):
        return jsonify({"ok": False, "error": "forbidden"}), 403
    event, err = mev.validate(request.get_json(silent=True))
    if err:
        return jsonify({"ok": False, "error": err}), 400
    code, body = mev.handle(event)   # 409 while another copy of the same event is still being applied
    return jsonify(body), code


@bp.route("/integrations/sync", methods=["POST"])
def integrations_sync():
    """Update the integrated systems' public URLs from a trusted caller.

    Authenticated with platform admin credentials in the JSON body (not a
    session, so it is CSRF-exempt). Used by GO_ONLINE.ps1 to push the freshly
    generated Cloudflare tunnel URLs so the dashboard health updates without any
    manual editing. Body:
        {"username": "...", "password": "...",
         "systems": {"itsm": "https://...", "assets": "https://...", ...}}
    Only base URLs are needed; the health path is derived automatically.
    """
    from app.db import _INTEGRATION_ENDPOINTS

    # One global bucket on purpose: a per-IP key would trust X-Forwarded-For,
    # which the caller can rotate. GO_ONLINE.ps1 calls this once per run, and
    # TUNNEL_WATCHDOG.ps1 can re-run it every ~2 min (~32/h) while a system is
    # down, so the cap sits well above that; the account lockout limits guessing.
    allowed, retry = accsvc.rate_check("sync:all", 60, 3600, 3600)
    if not allowed:
        return jsonify({"ok": False, "error": "rate_limited", "retry_after": retry}), 429

    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    systems = data.get("systems") or {}
    ip = request.remote_addr or ""
    # Every refusal answers the same, so a guess never learns the password was right.
    denied = jsonify({"ok": False, "error": "invalid_credentials"}), 401

    conn = get_db()
    try:
        row = conn.execute(
            "SELECT * FROM users WHERE username = ? AND is_active = 1", (username,)
        ).fetchone()
        if row and accsvc.is_login_locked(row):
            return denied
        if not row or not check_password_hash(row["password_hash"], password):
            if row:
                accsvc.record_login_failure(row["id"])
                log_audit(username, "login_failed", "Integrations sync: invalid credentials", ip)
            return denied
        if (not has_permission(row["role"], "manage_integrations")
                or accsvc.login_block_reason(row)):
            return denied
        accsvc.on_login_success(row["id"])

        updated = []
        for key, base in systems.items():
            base = (base or "").strip().rstrip("/")
            ep = _INTEGRATION_ENDPOINTS.get(key)
            # Only quick-tunnel URLs (what GO_ONLINE.ps1 makes); other hosts go
            # through Admin > Integrations, which needs a session and CSRF.
            if not base or not ep or not re.fullmatch(r"https://(?!api\.)[a-z0-9-]+\.trycloudflare\.com", base):
                continue
            _port, hpath = ep
            health_url = base + "/" if hpath in ("", "/") else base + hpath
            conn.execute(
                "UPDATE systems SET base_url = ?, health_url = ?, enabled = 1 WHERE key = ?",
                (base, health_url, key))
            updated.append(key)
        conn.commit()
        return jsonify({"ok": True, "updated": updated})
    finally:
        conn.close()


@bp.route("/status")
@login_required
def status():
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT * FROM systems WHERE enabled=1 AND is_integrated=1 ORDER BY sort_order"
        ).fetchall()
    finally:
        conn.close()
    return jsonify(health_svc.check_all(rows, use_cache=True))


@bp.route("/status/<key>")
@login_required
def status_one(key):
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM systems WHERE key=?", (key,)).fetchone()
    finally:
        conn.close()
    if not row:
        return jsonify({"error": "not_found"}), 404
    return jsonify(health_svc.check_system(row, use_cache=False))


@bp.route("/overview")
@login_required
def overview():
    """Consolidated business KPIs pulled from all four systems (cached)."""
    from app.services.integration import fetch_overview
    conn = get_db()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT key, name_en, base_url, is_integrated FROM systems "
            "WHERE enabled=1 ORDER BY sort_order").fetchall()]
    finally:
        conn.close()
    return jsonify({"systems": fetch_overview(rows)})
