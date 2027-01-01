"""
TC Platform — Flask application factory.

Wires up configuration, security headers, the database, and blueprints.
"""
import hashlib
import os
import shutil
import time
from pathlib import Path

from flask import Flask, abort, request

from config import Config
from app.db import init_db


def create_app():
    app = Flask(__name__, static_folder="static", template_folder="templates")
    app.config.from_object(Config)
    app.secret_key = Config.SECRET_KEY
    # The cookie may live REMEMBER_DAYS; a session without "Keep me signed in" (no "rm")
    # is still held to SESSION_MINUTES idle, in the cookie AND server side (below).
    app.permanent_session_lifetime = Config.REMEMBER_DAYS * 86400

    # TC_REDIRECT_TO=https://new-host  turns this instance into a pointer to the new one
    # (e.g. an old Render service kept alive so its URL still works). Registered first so
    # it answers before any DB work. /api/health stays local so the host keeps it healthy.
    _redirect_to = (os.getenv("TC_REDIRECT_TO", "") or "").strip().rstrip("/")
    if _redirect_to:
        from flask import request as _rq, redirect as _redir
        from urllib.parse import urlsplit as _urlsplit
        _redirect_host = (_urlsplit(_redirect_to).netloc or "").lower()

        @app.before_request
        def _redirect_to_new_host():
            if _rq.path == "/api/health":
                return None
            # Never point at ourselves (the variable copied onto the new host = redirect loop).
            if _rq.host.lower() == _redirect_host:
                return None
            qs = _rq.query_string.decode("latin-1")
            # 302 not 301: browsers must not cache it, so removing the variable reverts cleanly.
            # 307 keeps POST bodies (forms) intact.
            return _redir(_redirect_to + _rq.path + ("?" + qs if qs else ""),
                          code=302 if _rq.method in ("GET", "HEAD") else 307)

    # Error tracking via Sentry (optional — only if TC_SENTRY_DSN is set).
    if Config.SENTRY_DSN:
        try:
            import sentry_sdk
            from sentry_sdk.integrations.flask import FlaskIntegration
            sentry_sdk.init(dsn=Config.SENTRY_DSN, integrations=[FlaskIntegration()],
                            traces_sample_rate=0.0, environment=Config.ENV)
        except Exception as exc:  # noqa: BLE001
            app.logger.warning("Sentry init skipped: %s", exc)

    # Session cookie hardening + upload limit
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=Config.IS_PRODUCTION,  # HTTPS-only in production
        MAX_CONTENT_LENGTH=Config.MAX_CONTENT_LENGTH,
    )
    Config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

    # Branding: if a logo file is dropped in the PROJECT ROOT (next to run.py),
    # adopt it into static/img so the whole UI uses it. Easiest place for users.
    try:
        img_dir = Path(app.static_folder) / "img"
        for ext in ("png", "svg", "jpg", "jpeg", "webp"):
            src = Config.BASE_DIR / f"logo.{ext}"
            if src.exists():
                shutil.copyfile(src, img_dir / f"logo.{ext}")
                break
    except Exception:
        pass

    # Ensure metadata DB exists and is seeded (non-destructive, idempotent).
    # NON-FATAL: if the database is briefly unreachable at boot (e.g. cold-start
    # ordering on Render), the web service must still start so the health check
    # passes — then we retry the schema bootstrap on the first request that
    # successfully reaches the database.
    app._db_ready = False
    app._db_boot_error = None
    app._db_boot_failed = 0      # bootstrap steps that failed and were skipped (/api/health)

    # get_db() hands every caller in a request the SAME connection; this is what
    # gives it back to the pool at the end. Without it the pool drains and every
    # request falls back to a fresh TCP+TLS connect.
    from app.db import release_request_db

    @app.teardown_appcontext
    def _release_db(exc):
        release_request_db(exc)

    # The schema bootstrap used to run HERE, synchronously, inside create_app().
    # gunicorn runs with --preload, so that happens before the port is bound:
    # Render waits, sees no open port, and fails the deploy — which is what has
    # been happening. On PostgreSQL the bootstrap is hundreds of statements
    # against a database reached over the network, and it grows with the schema,
    # so it was only a matter of time.
    #
    # For PostgreSQL it now runs in a background thread on the first request: the
    # port binds immediately, the health check answers, and the deploy succeeds.
    # Safe because nothing gates page rendering on the flag, and the tables it
    # would create already exist on a database that has served a request before.
    #
    # SQLite keeps the synchronous path. There is no network and no port race —
    # it is a local file, it costs a moment, and an app that is created but never
    # receives a request (tests, CLI, scripts) must still find its tables.
    import threading
    _boot = {"running": False, "next_try": 0.0}
    _boot_lock = threading.Lock()

    def _bootstrap_schema():
        try:
            from app.auth import reset_user_columns
            from app.security import refresh_db_roles
            # A step lost to a lock timeout or a dropped connection gets two more runs, then the
            # app is ready anyway: the scheduler does nothing at all until _db_ready.
            for wait in (30, 30, 0):
                app._db_boot_failed, retry = init_db()
                reset_user_columns()  # Bootstrap can add columns after the first user lookup.
                refresh_db_roles()           # load admin-managed roles overlay
                if not (retry and wait):
                    break
                app.logger.warning("schema bootstrap: a step timed out, running it again in %d s", wait)
                time.sleep(wait)
            app._db_ready = True
            app._db_boot_error = None
        except Exception as exc:  # noqa: BLE001
            # Recorded, not raised: /api/health reports it, and the next request
            # after the cooldown tries again.
            app._db_boot_error = f"{type(exc).__name__}: {exc}"
            app.logger.warning("schema bootstrap failed, will retry: %s", exc)
        finally:
            _boot["running"] = False
            _boot["next_try"] = time.monotonic() + 30

    if not (Config.DATABASE_URL or "").startswith(("postgres://", "postgresql://")):
        _bootstrap_schema()

    @app.before_request
    def _ensure_db_ready():
        if request.endpoint == "static":
            return
        if app._db_ready or _boot["running"] or time.monotonic() < _boot["next_try"]:
            return
        with _boot_lock:
            if _boot["running"]:
                return
            _boot["running"] = True
        threading.Thread(target=_bootstrap_schema, daemon=True,
                         name="tc-db-bootstrap").start()

    # Who is on, where and doing what (/admin/live). First in: a request refused
    # by any guard below still counts, and its time is the whole time.
    from app import livemon
    livemon.init_app(app)

    # Signed-out account forms: no body needs more than a few KB. Before CSRF, which reads the form.
    @app.before_request
    def _small_account_forms():
        if request.method == "POST" and request.endpoint in (
                "auth.login", "accounts.signup", "accounts.resend_verification",
                "accounts.forgot_password", "accounts.reset_password"):
            if request.content_length is None:
                abort(411)
            if request.content_length > 64 * 1024:
                abort(413)

    # CSRF protection for all state-changing requests
    from app.csrf import init_csrf
    init_csrf(app)
    # Ahead of every blueprint's own guards: nobody but a super admin gets past it.
    from app import maint_mode
    maint_mode.init_app(app)

    _static_versions = {}
    _static_root = os.path.realpath(app.static_folder)

    def static_v(filename):
        if not filename:
            return ""
        try:
            path = os.path.realpath(os.path.join(_static_root, filename))
            if os.path.commonpath((_static_root, path)) != _static_root or not os.path.isfile(path):
                return ""
            key = (filename, os.stat(path).st_mtime_ns)
            if key not in _static_versions:
                # Hash once per file revision so URLs change only when content does.
                _static_versions[key] = hashlib.md5(Path(path).read_bytes()).hexdigest()[:10]
            return _static_versions[key]
        except (OSError, ValueError):
            return ""

    app.jinja_env.globals["static_v"] = static_v
    # stored UTC -> company clock for display: {{ x|lt }} / {{ x|lt(16) }}
    from app.timefmt import local as _local_time
    app.jinja_env.filters["lt"] = _local_time
    # typed text in the reader's language: {{ comment|ut }} (app/ut)
    from app.ut.core import ut_filter as _ut
    app.jinja_env.filters["ut"] = _ut

    # A logged-in session is permanent and refreshed on every response, so static files
    # would carry Set-Cookie + Vary: Cookie and the browser would revalidate them on every
    # page despite the year-long cache. Static requests never change the session.
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    from flask.sessions import SecureCookieSessionInterface
    from itsdangerous import BadSignature

    class _NoStaticSession(SecureCookieSessionInterface):
        def open_session(self, app_, request_):
            s = self.get_signing_serializer(app_)
            if s is None:
                return None
            val = request_.cookies.get(self.get_cookie_name(app_))
            if not val:
                return self.session_class()
            try:
                data, signed_at = s.loads(val, max_age=int(app_.permanent_session_lifetime.total_seconds()),
                                          return_timestamp=True)
            except BadSignature:
                return self.session_class()
            # No "Keep me signed in": the old idle timeout, even for a cookie a client kept.
            if not data.get("rm") and time.time() - signed_at.timestamp() > Config.SESSION_MINUTES * 60:
                return self.session_class()
            return self.session_class(data)

        def get_expiration_time(self, app_, session_):
            if session_.permanent and not session_.get("rm"):
                return _dt.now(_tz.utc) + _td(minutes=Config.SESSION_MINUTES)
            return super().get_expiration_time(app_, session_)

        def save_session(self, app_, session_, response):
            if request.endpoint == "static":
                return
            super().save_session(app_, session_, response)

    app.session_interface = _NoStaticSession()

    @app.url_defaults
    def _version_static(endpoint, values):
        if endpoint == "static" and "v" not in values:
            version = static_v(values.get("filename"))
            if version:
                values["v"] = version

    @app.after_request
    def _cache_versioned_static(response):
        if request.endpoint == "static" and request.args.get("v") and response.status_code in (200, 304):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response

    # --- Security headers (defence in depth) ---
    @app.after_request
    def set_secure_headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        resp.headers.setdefault("X-XSS-Protection", "0")
        # The proxy's header, not request.is_secure: there is no ProxyFix, so that reads False on
        # the cloud. Short, and this host only: other company subdomains may still use http.
        if Config.IS_PRODUCTION and request.headers.get("X-Forwarded-Proto", "").startswith("https"):
            resp.headers.setdefault("Strict-Transport-Security", "max-age=86400")
        return resp

    # --- Blueprints ---
    from app.routes.auth import bp as auth_bp
    from app.routes.main import bp as main_bp
    from app.routes.admin import bp as admin_bp
    from app.routes.api import bp as api_bp
    from app.routes.production import bp as production_bp
    from app.routes.maintenance import bp as maintenance_bp
    from app.routes.sso import bp as sso_bp
    from app.routes.bi import bp as bi_bp
    from app.routes.approvals import bp as approvals_bp
    from app.routes.garamento import bp as garamento_bp
    from app.routes.intelligence import bp as intelligence_bp
    from app.routes.smartfactory import bp as smartfactory_bp
    from app.routes.probation import bp as probation_bp
    from app.routes.accounts import bp as accounts_bp
    from app.routes.compliance import bp as compliance_bp
    from app.routes.orders import bp as orders_bp
    from app.routes.plm import bp as plm_bp
    from app.routes.warehouse import bp as warehouse_bp
    from app.routes.costing import bp as costing_bp
    from app.routes.planning import bp as planning_bp
    from app.routes.cutroom import bp as cutroom_bp
    from app.routes.mes import bp as mes_bp
    from app.routes.quality import bp as quality_bp
    from app.routes.gio import bp as gio_bp
    from app.routes.wash import bp as wash_bp
    from app.routes.trace import bp as trace_bp
    from app.routes.shipping import bp as shipping_bp
    from app.routes.people import bp as people_bp
    from app.routes.hrm import bp as hrm_bp
    from app.routes.hrm_time import bp as hrm_time_bp      # lane B: time & leave
    from app.routes.lookup import bp as lookup_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(main_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(api_bp)
    app.register_blueprint(production_bp)
    app.register_blueprint(maintenance_bp)
    app.register_blueprint(sso_bp)
    app.register_blueprint(bi_bp)
    app.register_blueprint(approvals_bp)
    from app.ut import bp as ut_bp
    app.register_blueprint(ut_bp)
    app.register_blueprint(garamento_bp)
    app.register_blueprint(intelligence_bp)
    app.register_blueprint(smartfactory_bp)
    app.register_blueprint(probation_bp)
    app.register_blueprint(accounts_bp)
    app.register_blueprint(compliance_bp)
    app.register_blueprint(orders_bp)
    app.register_blueprint(plm_bp)
    app.register_blueprint(warehouse_bp)
    app.register_blueprint(costing_bp)
    app.register_blueprint(planning_bp)
    app.register_blueprint(cutroom_bp)
    app.register_blueprint(mes_bp)
    app.register_blueprint(quality_bp)
    app.register_blueprint(gio_bp)
    app.register_blueprint(wash_bp)
    app.register_blueprint(trace_bp)
    app.register_blueprint(shipping_bp)
    app.register_blueprint(people_bp)
    app.register_blueprint(hrm_bp)      # /hr hub; /hr/probation stays its own blueprint
    # --- HR lane A: employee file, self-service, job change, end of service ---
    from app.routes.hrm_core import bp as hrm_core_bp
    from app.routes.hrm_changes import bp as hrm_changes_bp
    from app.routes.hrm_exit import bp as hrm_exit_bp
    app.register_blueprint(hrm_core_bp)
    app.register_blueprint(hrm_changes_bp)
    app.register_blueprint(hrm_exit_bp)
    # --- end HR lane A ---
    app.register_blueprint(hrm_time_bp)  # lane B: /hr/time/*, /hr/me/*, /hr/team/attendance, /hr/api/punches
    # --- lane C: HR payroll (/hr/payroll, /hr/me/payslips) ---
    from app.routes.hrm_pay import bp as hrm_pay_bp
    app.register_blueprint(hrm_pay_bp)
    # --- end lane C ---
    # ---- HR lane D: recruitment (/hr/recruit) + onboarding (/hr/onboarding, /hr/me/onboarding) ----
    from app.routes.hrm_recruit import bp as hrm_recruit_bp, team_bp as hrm_recruit_team_bp
    from app.routes.hrm_onboard import bp as hrm_onboard_bp
    app.register_blueprint(hrm_recruit_bp)
    app.register_blueprint(hrm_recruit_team_bp)   # /hr/team/interviews, /hr/team/requests/new
    app.register_blueprint(hrm_onboard_bp)
    # ---- end lane D ----
    # --- HR lane E: performance (/hr/perf, /hr/me/reviews, /hr/team/appraisals) + learning / skills ---
    from app.routes.hrm_perf import bp as hrm_perf_bp
    from app.routes.hrm_learn import bp as hrm_learn_bp
    app.register_blueprint(hrm_perf_bp)
    app.register_blueprint(hrm_learn_bp)
    # --- end lane E ---
    # ---- HR lane F: compensation, benefits, expenses ----
    from app.routes.hrm_comp import bp as hrm_comp_bp
    from app.routes.hrm_benefits import bp as hrm_benefits_bp
    from app.routes.hrm_expenses import bp as hrm_expenses_bp
    app.register_blueprint(hrm_comp_bp)
    app.register_blueprint(hrm_benefits_bp)
    app.register_blueprint(hrm_expenses_bp)
    # ---- end lane F ----
    # ---- HR lane G: relations (/hr/er, /hr/labour, /hr/me/cases), safety (/hr/safety), compliance + ethics ----
    from app.routes.hrm_er import bp as hrm_er_bp
    from app.routes.hrm_safety import bp as hrm_safety_bp
    from app.routes.hrm_cmpl import bp as hrm_cmpl_bp
    app.register_blueprint(hrm_er_bp)
    app.register_blueprint(hrm_safety_bp)
    app.register_blueprint(hrm_cmpl_bp)
    # ---- end lane G ----
    # ---- HR lane H: news / campaigns, policies, surveys, emergency (/hr/news ... /hr/emergency-admin) ----
    from app.routes.hrm_engage import bp as hrm_engage_bp
    app.register_blueprint(hrm_engage_bp)
    # ---- end lane H ----
    # ---- HR lane I: reports / analytics / exec, travel, HR admin + my tasks ----
    from app.routes.hrm_analytics import bp as hrm_an_bp
    from app.routes.hrm_travel import bp as hrm_trv_bp
    from app.routes.hrm_admin import bp as hrm_adm_bp
    app.register_blueprint(hrm_an_bp)
    app.register_blueprint(hrm_trv_bp)
    app.register_blueprint(hrm_adm_bp)
    from app.hrm.analytics import hub_reports as _hrm_i_hub  # noqa: F401  (declarations for /reporting)
    # ---- end lane I ----
    # /api/lookup — type-ahead sources behind the searchable dropdowns.
    app.register_blueprint(lookup_bp)
    # /calls — in-app voice / video calls (TC_CALLS=0 turns it off)
    from app.calls.routes import bp as calls_bp
    app.register_blueprint(calls_bp)
    # /chat — in-app messages + record shares (TC_CHAT=0 turns it off)
    from app.chat.routes import bp as chat_bp
    app.register_blueprint(chat_bp)

    # /push — Web Push device registration. The dispatcher thread starts on the
    # first real request of each worker process, not here: gunicorn --preload runs
    # create_app() in the master, and a thread started before fork() does not
    # survive into the worker. Opt-in: only the server entry points (wsgi/run/serve)
    # set PUSH_DISPATCHER, so test suites never start it; TC_PUSH_DISABLED=1 = off.
    from app.routes.push import bp as push_bp
    app.register_blueprint(push_bp)
    # /passkey — fingerprint / face sign-in (WebAuthn platform passkeys)
    from app.routes.passkey import bp as passkey_bp
    app.register_blueprint(passkey_bp)

    @app.before_request
    def _start_push_dispatcher():
        if app.testing or not app.config.get("PUSH_DISPATCHER") or request.endpoint == "static":
            return
        try:
            from app.services import push as _push
            _push.start_dispatcher()
        except Exception:  # noqa: BLE001 — push must never break a request
            pass

    # Procurement background pass (app/approvals/scheduler.py): same once-per-
    # worker start as the push dispatcher, for the same fork reason. Production
    # only unless TC_SCHEDULER=1; the thread waits for the schema bootstrap.
    from app.approvals import scheduler as _sched

    @app.before_request
    def _start_proc_scheduler():
        if request.endpoint == "static" or not _sched.enabled(app):
            return
        try:
            _sched.start(app)
        except Exception:  # noqa: BLE001 — the scheduler must never break a request
            pass

    # Cross-cutting surfaces: the shared reporting hub (every module's reports are
    # served by these six generic routes) and the governance matrix. Both import
    # cleanly with no database work, so they add nothing to boot time — which
    # matters here, because --preload runs create_app() before the port is bound.
    from app.routes.reports_hub import bp as reports_hub_bp
    from app.routes.governance import bp as governance_bp
    app.register_blueprint(reports_hub_bp)
    app.register_blueprint(governance_bp)
    # admin.html links to backup.download; without this every /admin/ page 500s
    # with a BuildError. The revert dropped it — the button was added later.
    from app.backup import bp as backup_bp
    app.register_blueprint(backup_bp)
    # Approval aging (/procurement/aging). The sidebar links proc_aging.index, so
    # exactly like backup.download above, dropping this line turns every page in
    # the app into a BuildError — base.html resolves nav endpoints unguarded.
    from app.approvals.aging import bp as proc_aging_bp
    app.register_blueprint(proc_aging_bp)
    # Approval bottlenecks (/procurement/bottlenecks) — sidebar-linked, same rule as above.
    from app.approvals.bottleneck import bp as proc_bottleneck_bp
    app.register_blueprint(proc_bottleneck_bp)
    # Procurement-only users see /procurement and nothing else (app/proc_scope.py).
    from app.proc_scope import init_app as _proc_scope_init
    _proc_scope_init(app)

    # Top-bar Back button: the parent-page fallback (app/navback.py).
    from app.navback import register as _navback_register
    _navback_register(app)

    # --- Error handlers ---
    from flask import render_template

    @app.errorhandler(400)
    def bad_request(e):
        msg = getattr(e, "description", "Bad request.")
        return render_template("error.html", code=400, message=msg), 400

    @app.errorhandler(403)
    def forbidden(e):
        return render_template("error.html", code=403,
                               message="You do not have permission to view this page."), 403

    @app.errorhandler(413)
    def too_large(e):
        mb = Config.MAX_CONTENT_LENGTH // (1024 * 1024)
        return render_template("error.html", code=413,
                               message=f"The file is too large (max {mb} MB). Please upload a smaller photo."), 413

    @app.errorhandler(404)
    def not_found(e):
        return render_template("error.html", code=404,
                               message="The page you are looking for was not found."), 404

    @app.errorhandler(500)
    @app.errorhandler(Exception)
    def server_error(e):
        # Let Flask's own handlers deal with HTTP errors (404/403/...); only
        # treat genuine unhandled exceptions as 500s to log + alert.
        from werkzeug.exceptions import HTTPException
        if isinstance(e, HTTPException):
            return e
        err_code = ""
        try:
            from flask import request, g
            from app.services import errlog
            anon = livemon._ANON.match(request.endpoint or "")       # ethics, surveys: never a name
            err_code = errlog.record(e, request.method, getattr(request, "path", ""),
                                     "" if anon else ((getattr(g, "user", None) or {}).get("username") or ""))
            g.err_code = err_code
        except Exception:  # noqa: BLE001
            app.logger.exception("error while recording 500")
        try:
            from app.services.alerts import report_error
            report_error(e, ("%s [%s]" % (getattr(request, "path", ""), err_code)).strip())
        except Exception:  # noqa: BLE001
            app.logger.exception("error while reporting 500")
        try:
            return render_template("error.html", code=500, err_code=err_code,
                                   message="Something went wrong. The team has been notified."), 500
        except Exception:  # noqa: BLE001 — the page itself failed: still give the code
            return ("Something went wrong. Error code: %s" % err_code), 500

    return app
