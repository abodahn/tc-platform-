"""
TC Platform — main application routes.

Command Center, App Launcher, module pages (integrated + future-ready),
Reports, Health, Roadmap, and user preference persistence.
"""
import csv
import io
import sys
import threading
import time
import platform as pyplatform
from datetime import date as _date, datetime as _datetime, timedelta as _timedelta, timezone as _timezone
from zoneinfo import ZoneInfo

from flask import (Blueprint, render_template, request, redirect, url_for,
                   session, jsonify, abort, g, Response, flash, send_file)

from werkzeug.security import generate_password_hash, check_password_hash

from config import Config
from app.db import _is_pg, get_db, log_audit, utcnow
from app.auth import login_required, permission_required, current_user, user_can, price_blind
from app.security import (has_permission, role_label, ROLES, validate_password,
                          user_has_permission, system_scope)
from app.maintenance.constants import QR_PUBLIC_ENDPOINTS
from app.navigation import NAV
from app.services import health as health_svc
from app.services import seed_content as sc
from app.services import reports as reports_svc
from app.services.notify import (health_sync_due, sync_health_notifications,
                                 sync_system_notifications)

bp = Blueprint("main", __name__)

_BG = {"lock": threading.Lock(), "busy": False, "last": 0.0}
_BG_MIN_INTERVAL = 20

# The factory's clock, not the process's. Render runs UTC and the plant does not,
# so between 21:00 local and midnight every "days ago" / "days late" figure on the
# front page was a day short. Resolved once at import.
from app.timefmt import TZ as _TZ     # noqa: E402  (Config.TC_TZ, with a no-tzdata fallback)


def _today():
    return _datetime.now(_TZ).date()


# --------------------------------------------------------------------------
# Shared helpers
# --------------------------------------------------------------------------
def _systems():
    conn = get_db()
    try:
        rows = conn.execute("SELECT * FROM systems WHERE enabled = 1 ORDER BY sort_order").fetchall()
    finally:
        conn.close()
    return rows


def _system_by_key(key):
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM systems WHERE key = ?", (key,)).fetchone()
    finally:
        conn.close()
    return row


def _unread_notifications(user):
    """Bell feed: rows addressed to this user, plus broadcasts of the modules they
    own (app/services/bell_scope.py) — not every broadcast to everybody."""
    from app.services import bell_scope
    conn = get_db()
    try:
        if isinstance(user, str):   # older callers pass a bare username
            row = conn.execute("SELECT * FROM users WHERE username = ?", (user,)).fetchone()
            user = dict(row) if row else {"username": user}
        rows = bell_scope.bell_rows(conn, user)
        unread = bell_scope.unread_count(conn, user)
    finally:
        conn.close()
    # Procurement rows are stored in English; shown in the reader's language.
    from app.approvals.notif_text import localise_rows
    try:
        lang = (current_user() or {}).get("lang_pref") or "en"
    except Exception:
        lang = "en"
    return localise_rows(rows, lang), unread


# --------------------------------------------------------------------------
# Context processor — inject shared data into every template
# --------------------------------------------------------------------------
def _brand_logo_file():
    """Use a real uploaded logo if present (img/logo.png|jpg|svg|webp), else the
    built-in SVG mark. Drop your file at app/static/img/logo.<ext> to use it."""
    from flask import current_app
    import os
    base = os.path.join(current_app.static_folder, "img")
    for name in ("logo.png", "logo.svg", "logo.jpg", "logo.jpeg", "logo.webp"):
        if os.path.exists(os.path.join(base, name)):
            return "img/" + name
    return "img/logo-mark.svg"


# Blueprints a scope-locked user may reach: infra + their own system's launch
# goes through main/sso (self-gated). Feature blueprints are bounced. `api` and
# `garamento` stay open so the global header polling / assistant widget keep
# working on the pages they CAN see.
# `calls` and `chat` too: factory staff on a scope-locked role must answer calls and messages.
_SCOPE_OK_BLUEPRINTS = {None, "main", "auth", "sso", "accounts", "api", "garamento", "push", "passkey",
                        "calls", "chat"}


# What a line manager needs to rate their people. Each of these pages checks the reporting line itself.
# my_review is their own result, which they must acknowledge.
_TEAM_APPRAISAL = {"hrm_perf.rate", "hrm_perf.team", "hrm_perf.review", "hrm_perf.review_action", "hrm_perf.sheet", "hrm_perf.my_review",
                   "hrm_perf.confirm"}


@bp.before_app_request
def _enforce_system_scope():
    """Belt-and-suspenders for scope-locked roles (e.g. itsm_user): block every
    out-of-scope feature blueprint outright, so a hand-typed URL like /bi or
    /production can't bypass the hidden nav. Redirects them to their own system."""
    if request.endpoint == "static":
        return
    scope = system_scope(current_user())
    if scope is None:
        return
    if request.blueprint in _SCOPE_OK_BLUEPRINTS or request.endpoint in QR_PUBLIC_ENDPOINTS:
        return
    # ---- HR lane H: an emergency check-in reaches every account, scope-locked ones too ----
    if request.endpoint in ("hrm_engage.emergency", "hrm_engage.emergency_respond"):
        return
    # ---- end lane H ----
    if request.endpoint in _TEAM_APPRAISAL:      # a supervisor on such an account still rates their own team
        return
    return redirect(url_for("main.dashboard"))


_PW_CHANGE_OK = {"main.profile", "main.change_password", "main.prefs"}


@bp.before_app_request
def _enforce_password_change():
    """An account created with a starting password may do nothing until it has
    chosen its own: every page sends it back to the profile's password form."""
    if request.endpoint == "static":
        return
    user = current_user()
    try:
        flagged = user and user["must_change_password"]
    except (KeyError, IndexError):   # column not migrated yet
        flagged = False
    if not flagged:
        return
    if (request.blueprint == "auth"
            or request.endpoint in _PW_CHANGE_OK or request.endpoint in QR_PUBLIC_ENDPOINTS):
        return
    if request.method == "GET" and request.accept_mimetypes.accept_html:
        flash("pw_must_change", "error")
        if request.endpoint == "hrm_perf.rate":      # a scanned card: opened again once the password is theirs
            session["pw_next"] = request.path
        return redirect(url_for("main.profile"))
    return jsonify(error="pw_must_change"), 403


def visible_nav_for(user):
    """The sidebar this user sees: NAV filtered by permission, scope and the lanes' hides.
    One function so the sidebar and /hr/d/<desk> can never disagree."""
    visible_nav = []
    if user:
        from app.navigation import WIP_KEYS
        is_admin = user_has_permission(user, "access_admin")
        scope = system_scope(user)   # None = unrestricted; a set = only those keys
        # (scope-locked users' bell is narrowed in bell_scope.visible_where)
        # Company-wide procurement pages are not for a plain requester.
        from app.approvals.services import sees_all_prs
        _hide = () if sees_all_prs(user) else ("proc_analytics", "proc_agreements")
        from app.maintenance.preorders import can_review as _pp_review
        if not _pp_review(user):   # nav perm is maint_approve; the page also needs maint_manage
            _hide += ("maint_preorders",)
        from app.calls.services import allowed as _calls_ok
        if not _calls_ok(user):
            _hide += ("calls",)
        from app.chat.services import allowed as _chat_ok
        if not _chat_ok(user):
            _hide += ("chat",)
        # ---- HR lane D: the line-manager entries only for a reporting-line manager ----
        from app.hrm.recruit.common import nav_hidden as _hrm_d_hidden
        _hide += _hrm_d_hidden(user)
        # ---- end lane D ----
        # ---- HR lane E: 'Team appraisals' only for a reporting-line manager (or HR performance) ----
        from app.hrm.perf.services import nav_hidden as _hrm_e_hidden
        _hide += _hrm_e_hidden(user)
        # ---- end lane E ----
        # ---- HR lane F: the "my team's" merit / expense entries only for a manager with direct reports ----
        from app.hrm.comp.common import nav_hidden as _hrm_f_hidden
        _hide += _hrm_f_hidden(user)
        # ---- end lane F ----
        from app.approvals.monthly_report import nav_hidden as _mrep_hidden
        _hide += _mrep_hidden(user)
        from app import proc_scope
        _only = proc_scope.NAV_KEYS if proc_scope.is_procurement_only(user) else None
        _team = "hrm_team_appraisals" if scope is not None and "hrm_team_appraisals" not in _hide else None   # see _TEAM_APPRAISAL
        for section in NAV:
            items = [it for it in section["items"]
                     if it[0] == _team or user_has_permission(user, it[4]) and it[0] not in WIP_KEYS
                     and it[0] not in _hide
                     and (scope is None or it[0] in scope)
                     and (_only is None or it[0] in _only)]
            if items:
                visible_nav.append({"section": section["section"], "items": items})
        # Placeholder modules are hidden from the sidebar for EVERYONE now,
        # admins included. Six "coming soon" rows sitting among working modules
        # was a real part of why this menu felt confusing, and an admin does not
        # need a menu entry to reach an unbuilt page: they stay in the App
        # Launcher, which lists the `systems` table rather than NAV.
        del is_admin
        # HR desks: a desk link whose desk has no page this user can see is dropped (it would 403)
        from app.hrm.desks import desk_landing
        for sec in visible_nav:
            if sec["section"] == "nav.hr":
                sec["items"] = [it for it in sec["items"]
                                if it[3] != "hrm.desk" or desk_landing(visible_nav, it[0])]
    return visible_nav


@bp.app_context_processor
def inject_globals():
    user = current_user()
    notifs, unread = ([], 0)
    if user:
        try:
            notifs, unread = _unread_notifications(user)
        except Exception:   # the bell must never take a page down; log it and show none
            from flask import current_app
            current_app.logger.exception("bell query failed")
            notifs, unread = ([], 0)
    visible_nav = visible_nav_for(user)
    from app.calls.services import allowed as _calls_ok
    from app.chat.services import allowed as _chat_ok
    calls_on = bool(user) and _calls_ok(user)
    chat_on = bool(user) and _chat_ok(user)
    from app.navigation import HR_SIDEBAR
    from app.hrm.desks import desk_context, DESK_OF
    from app.hrm.home import translator
    return {
        "cu": user,
        "cu_role_label": role_label(user["role"]) if user else "",
        "nav": visible_nav,
        # HR desks: the sidebar shows only HR_SIDEBAR; `active` is a render kwarg, so these are callables
        # (a scope-locked line manager has no "My HR" desk to find their team's appraisals under)
        "nav_keep": HR_SIDEBAR | {"hrm_team_appraisals"} if system_scope(user) else HR_SIDEBAR,
        # the menu's names in the reader's language: app.js would show the raw keys until its file has loaded
        "nav_t": translator((user or {}).get("lang_pref") or "en"),
        "hr_desk": lambda active: desk_context(active, visible_nav),
        "hr_desk_key": lambda active: DESK_OF.get(active, (None,))[0] if isinstance(active, str) else None,
        "notifications": notifs,
        "unread_count": unread,
        "can": user_can,
        "price_blind": price_blind,
        "app_name": "TC Platform",
        "app_subtitle": "Unified Digital Operations, IT, AI & Business Control Center",
        "brand_logo": _brand_logo_file(),
        # base.html: phone button + calls.js only when on and signed in
        "calls_on": bool(user) and calls_on,
        # base.html: messages button + chat.js only when on and signed in
        "chat_on": bool(user) and chat_on,
        # base.html: push-auto.js only when this server can send Web Push (pywebpush installed)
        "push_on": bool(user) and _push_available(),
    }


def _push_available():
    try:
        from app.services import push
        return push.available()
    except Exception:  # noqa: BLE001 - a page must render without push
        return False


# --------------------------------------------------------------------------
# Factory pulse — the cross-module executive risk strip on the front page.
# --------------------------------------------------------------------------
# Every string on the strip is COMPUTED here, not looked up in a dictionary, so
# it is emitted as data-loc-en/ar/tr (the mechanism app.js already swaps for
# server-produced text). A data-i18n key would render as the literal raw key to
# every user in every language unless it also exists in app/static/i18n/*.json,
# and this lane does not own those files.
def _loc(en, ar, tr):
    return {"en": en, "ar": ar, "tr": tr}


def _ar_count(n, dual, plural, singular):
    """Arabic counted-noun agreement, which has three forms where English has two:
    the dual carries the count itself (يومين, not "2 يومًا"), 3–10 take the plural
    (5 أيام) and 11+ take the accusative singular (13 يومًا). One form for all
    of them reads as broken Arabic to the reader this work exists for."""
    if n == 2:
        return dual
    return "%d %s" % (n, plural if 3 <= n <= 10 else singular)


# Severity order for the strip. Tiles are emitted in code order (one block per
# module) and sorted by this at the end, so "19 spare parts at zero stock" cannot
# sit below "0 materials short" just because warehouse.py is read first.
_PULSE_RANK = {"crit": 0, "warn": 1, "info": 2, "good": 3}

# tone -> (kpi class, badge class, state label). Only classes that already exist
# in app.css / the badge set are used.
_PULSE_TONE = {
    "crit": ("warn", "critical", _loc("Act now", "تحرك الآن", "Şimdi harekete geç")),
    "warn": ("warn", "warning", _loc("Watch", "راقب", "İzle")),
    "info": ("info", "info", _loc("Due", "مستحق", "Vadesi geldi")),
    "good": ("good", "live", _loc("On track", "على المسار", "Yolunda")),
}

# Every tile label and denominator caption, in the three platform languages.
_PULSE_TEXT = {
    "exec.orders_late": _loc("Orders behind schedule", "طلبات متأخرة عن الجدول",
                             "Programın gerisindeki siparişler"),
    "exec.orders_week": _loc("Shipping within 7 days", "الشحن خلال 7 أيام",
                             "7 gün içinde sevkiyat"),
    "exec.mat_short": _loc("Materials at or below reorder", "مواد عند حد إعادة الطلب أو أقل",
                           "Yeniden sipariş seviyesindeki malzemeler"),
    "exec.qc_rate": _loc("Defect rate, last 7 days", "معدل العيوب، آخر 7 أيام",
                         "Hata oranı, son 7 gün"),
    "exec.qc_failed": _loc("Lots rejected, last 7 days", "دفعات مرفوضة، آخر 7 أيام",
                           "Reddedilen partiler, son 7 gün"),
    "exec.lines_below": _loc("Lines below target", "خطوط أقل من الهدف",
                             "Hedefin altındaki hatlar"),
    "exec.spares_out": _loc("Spare parts at zero stock", "قطع غيار برصيد صفر",
                            "Stoğu sıfır yedek parçalar"),
    "exec.pr_sign": _loc("Requests waiting for my signature", "طلبات بانتظار توقيعي",
                         "İmzamı bekleyen talepler"),
    "exec.certs_expiring": _loc("Certificates expiring within 30 days",
                                "شهادات تنتهي خلال 30 يومًا",
                                "30 gün içinde biten sertifikalar"),
    "exec.scope_orders": _loc("live orders", "طلبات جارية", "aktif sipariş"),
    "exec.scope_materials": _loc("materials tracked", "مادة متابعة", "izlenen malzeme"),
    "exec.scope_lots": _loc("lots inspected", "دفعة تم فحصها", "denetlenen parti"),
    "exec.scope_lines": _loc("lines reporting", "خط منتِج", "raporlayan hat"),
    "exec.scope_spares": _loc("spare parts", "قطعة غيار", "yedek parça"),
    "exec.scope_prs": _loc("requests open", "طلب شراء مفتوح", "açık talep"),
    "exec.scope_certs": _loc("certificates held", "شهادة", "sertifika"),
}

_PULSE_HEAD = {
    "title": _loc("Factory pulse — what needs action now",
                  "نبض المصنع — ما يحتاج إلى إجراء الآن",
                  "Fabrika nabzı — şimdi aksiyon gerekenler"),
    "my_work": _loc("My action centre", "مركز مهامي", "Eylem merkezim"),
    "none": _loc("No factory data has been recorded yet — these indicators appear "
                 "as the production modules are used.",
                 "لم تُسجَّل بيانات المصنع بعد — تظهر هذه المؤشرات مع استخدام وحدات الإنتاج.",
                 "Henüz fabrika verisi kaydedilmedi — bu göstergeler üretim "
                 "modülleri kullanıldıkça görünür."),
    # "Nothing measured" and "nothing you are allowed to see" are different
    # sentences. Telling a user with no module permissions that the factory has
    # no data is a lie while 3 orders and 10 spare parts sit in the same DB.
    "locked": _loc("You do not have access to any production module yet — ask an "
                   "administrator to grant it.",
                   "لا تملك صلاحية الوصول إلى أي وحدة إنتاج بعد — اطلب من المسؤول منحها لك.",
                   "Henüz hiçbir üretim modülüne erişiminiz yok — bir yöneticiden "
                   "yetki isteyin."),
}


def _greeting(user):
    """Server-computed, so it is emitted as data-loc-* — a Jinja-concatenated
    greeting cannot be translated. Clock is the factory's, not the process's."""
    h = _datetime.now(_TZ).hour
    name = (user or {}).get("full_name") or (user or {}).get("username") or ""
    en, ar, tr = (("Good morning", "صباح الخير", "Günaydın") if h < 12 else
                  ("Good afternoon", "طاب مساؤك", "İyi günler") if h < 18 else
                  ("Good evening", "مساء الخير", "İyi akşamlar"))
    # No name -> "Good morning." and not "Good morning, ."
    return _loc(en + (", %s." % name if name else "."),
                ar + ("، %s." % name if name else "."),
                tr + (", %s." % name if name else "."))


def _verdict(tiles):
    """'3 of 7 indicators need action' — no query, derived from the tiles in hand.
    Whole sentences per language: number order differs in Turkish."""
    total = len(tiles)
    if not total:
        return None
    need = sum(1 for t in tiles if t["rank"] <= 1)      # crit + warn
    if not need:
        return _loc("All %d indicators are on track." % total,
                    "جميع المؤشرات (%d) على المسار الصحيح." % total,
                    "%d göstergenin tamamı yolunda." % total)
    return _loc("%d of %d indicators need action." % (need, total),
                "%d من %s تحتاج إلى إجراء." % (need, _ar_count(total, "مؤشرين", "مؤشرات", "مؤشرًا")),
                "%d göstergeden %d tanesi aksiyon gerektiriyor." % (total, need))


def _freshness(asof):
    """'Production last reported 2026-08-06 · 13 days ago.' Reuses the MAX(work_date)
    the lines aggregate already selected — zero extra queries."""
    if not asof:
        return None
    try:
        d = _date.fromisoformat(str(asof)[:10])
    except ValueError:
        return None
    n = (_today() - d).days
    if n <= 0:
        ago = ("today", "اليوم", "bugün")
    elif n == 1:
        ago = ("yesterday", "أمس", "dün")
    else:
        ago = ("%d days ago" % n, "قبل %s" % _ar_count(n, "يومين", "أيام", "يومًا"),
               "%d gün önce" % n)
    return _loc("Production last reported %s · %s" % (d.isoformat(), ago[0]),
                "آخر تقرير إنتاج %s · %s" % (d.isoformat(), ago[1]),
                "Üretim son olarak %s tarihinde raporlandı · %s" % (d.isoformat(), ago[2]))


def _factory_pulse(user):
    """One cross-module "what is at risk right now" snapshot for the command center.

    The order page got _order_360 (see app/routes/orders.py); the front page never
    did, so a director could not see the state of the factory without opening
    eleven modules. Same defensive contract as _order_360, plus two rules the
    most-loaded page in the platform needs:

      * every block is permission-gated with the module's OWN view permission, so
        a user never sees a number from a module they cannot open;
      * every block is ONE aggregate statement over the whole table — never a
        query per order — and is independently wrapped: an absent module, a failed
        query or an empty table drops that ONE tile instead of 500-ing the page.
        The rollback matters because PostgreSQL aborts the transaction on a failed
        statement, which would otherwise poison every later block.

    A block with nothing to measure emits NO tile at all: a fabricated "0 defects"
    on an empty quality table would read as a real measurement.

    Query cost: 6 aggregate statements on one shared connection + up to 3 from the
    procurement signature queue = 9 max, constant in the number of orders.
    """
    # "permitted" separates the two empty states the page must not confuse: no
    # data recorded, versus no module this user is allowed to look at.
    out = {"tiles": [], "asof": None, "orders": [], "orders_empty": False,
           "permitted": False}
    tiles = out["tiles"]
    if not user:
        return out
    today = _today()
    d_today = today.isoformat()
    d_week = (today + _timedelta(days=7)).isoformat()
    d_month = (today + _timedelta(days=30)).isoformat()
    d_since = (today - _timedelta(days=7)).isoformat()

    try:
        conn = get_db()
    except Exception:
        return out

    def tile(k, icon, label, n, url, tone, total=None, scope=None, suffix=""):
        klass, badge, state = _PULSE_TONE[tone]
        # label/scope/state are resolved to {en,ar,tr} here and rendered as
        # data-loc-* — never as data-i18n, which would ship a raw key.
        return {"k": k, "icon": icon, "label": _PULSE_TEXT[label], "n": n, "url": url,
                "klass": klass, "badge": badge, "state": state, "rank": _PULSE_RANK[tone],
                "total": total, "scope": _PULSE_TEXT.get(scope), "suffix": suffix}

    def block(perm, fn):
        if not user_has_permission(user, perm):
            return
        out["permitted"] = True
        try:
            got = fn()
            if got:
                tiles.extend(got)
        except Exception:
            try:
                conn.rollback()   # PostgreSQL aborts the whole tx on a failed statement
            except Exception:
                pass

    # Orders behind schedule / shipping this week — the two numbers a director
    # acts on first: a missed T&A milestone is the earliest signal a ship date
    # will slip, and the 7-day window is this week's actual commitment.
    def _orders():
        r = conn.execute(
            "SELECT COUNT(DISTINCT o.id) AS live, "
            "COUNT(DISTINCT CASE WHEN m.actual_date IS NULL AND m.planned_date IS NOT NULL "
            "                    AND m.planned_date < ? THEN o.id END) AS late, "
            "COUNT(DISTINCT CASE WHEN o.ship_date IS NOT NULL AND o.ship_date >= ? "
            "                    AND o.ship_date <= ? THEN o.id END) AS wk "
            "FROM ord_orders o LEFT JOIN ord_milestones m ON m.order_id = o.id "
            "WHERE o.status NOT IN ('shipped','closed','cancelled')",
            (d_today, d_today, d_week)).fetchone()
        live = int(r["live"] or 0)
        if not live:
            return None
        late, wk = int(r["late"] or 0), int(r["wk"] or 0)
        return [
            tile("orders_late", "clock", "exec.orders_late", late,
                 url_for("orders.tna"), "crit" if late else "good",
                 live, "exec.scope_orders"),
            tile("orders_week", "rocket", "exec.orders_week", wk,
                 url_for("orders.listing"), "info" if wk else "good",
                 live, "exec.scope_orders"),
        ]
    block("view_dashboard", _orders)

    # Material at or below reorder level — this is what stops the cutting room.
    def _material():
        r = conn.execute(
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN (stock_qty - reserved_qty) <= reorder_level THEN 1 ELSE 0 END) AS short "
            "FROM wh_materials WHERE is_active = 1").fetchone()
        total = int(r["total"] or 0)
        if not total:
            return None
        short = int(r["short"] or 0)
        return [tile("mat_short", "boxes", "exec.mat_short", short,
                     url_for("warehouse.materials"), "crit" if short else "good",
                     total, "exec.scope_materials")]
    block("wh_view", _material)

    # Quality over the last 7 days: the defective-unit rate (the trend a director
    # steers on) and the count of lots actually rejected (the units on hold now).
    def _quality():
        r = conn.execute(
            "SELECT COUNT(*) AS lots, SUM(units_inspected) AS u, SUM(defective_units) AS d, "
            "SUM(CASE WHEN verdict = 'fail' THEN 1 ELSE 0 END) AS failed "
            "FROM qc_inspections WHERE inspection_date IS NOT NULL AND inspection_date >= ?",
            (d_since,)).fetchone()
        lots = int(r["lots"] or 0)
        units = float(r["u"] or 0)
        if not lots or units <= 0:
            return None      # nothing inspected this week — "0%" would be a lie
        rate = round(100.0 * float(r["d"] or 0) / units, 1)
        failed = int(r["failed"] or 0)
        return [
            tile("qc_rate", "shield", "exec.qc_rate", rate, url_for("quality.index"),
                 "crit" if rate >= 2.5 else ("warn" if rate >= 1.0 else "good"),
                 lots, "exec.scope_lots", suffix="%"),
            tile("qc_failed", "alert", "exec.qc_failed", failed,
                 url_for("quality.inspections"), "crit" if failed else "good",
                 lots, "exec.scope_lots"),
        ]
    block("qc_view", _quality)

    # Lines that missed target on the last day production actually reported —
    # the output gap, before it becomes a late shipment.
    def _lines():
        r = conn.execute(
            "SELECT COUNT(*) AS lines_n, SUM(CASE WHEN a < t THEN 1 ELSE 0 END) AS below, "
            "(SELECT MAX(work_date) FROM mes_hourly) AS asof FROM ("
            "SELECT line_id, SUM(actual_qty) AS a, SUM(target_qty) AS t FROM mes_hourly "
            "WHERE work_date = (SELECT MAX(work_date) FROM mes_hourly) "
            "GROUP BY line_id HAVING SUM(target_qty) > 0) q").fetchone()
        # Same statement, one more column: the day production last reported.
        # A fresh-looking output number over two-week-old data is the same lie as
        # an inert control, so the page states the date it is reading.
        out["asof"] = r["asof"]
        n = int(r["lines_n"] or 0)
        if not n:
            return None
        below = int(r["below"] or 0)
        return [tile("lines_below", "factory", "exec.lines_below", below,
                     url_for("mes.board"), "warn" if below else "good",
                     n, "exec.scope_lines")]
    block("mes_view", _lines)

    # Spare parts at zero stock — the direct cause of a machine standing idle.
    def _spares():
        r = conn.execute(
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN stock_qty <= 0 THEN 1 ELSE 0 END) AS zero_n "
            "FROM mnt_spare_parts WHERE is_active = 1").fetchone()
        total = int(r["total"] or 0)
        if not total:
            return None
        zero_n = int(r["zero_n"] or 0)
        return [tile("spares_out", "settings", "exec.spares_out", zero_n,
                     url_for("maintenance.spares"), "crit" if zero_n else "good",
                     total, "exec.scope_spares")]
    block("maint_view", _spares)

    # Purchase requests blocked on THIS user's signature — the one number on the
    # page only this user can clear.
    def _sign():
        from app.approvals import services as proc
        r = conn.execute("SELECT COUNT(*) AS total FROM pr_requests WHERE is_active = 1").fetchone()
        total = int(r["total"] or 0)
        if not total:
            return None
        mine = len(proc.my_queue(user) or []) + len(proc.budget_exception_queue(user) or [])

        return [tile("pr_sign", "check", "exec.pr_sign", mine,
                     url_for("approvals.index"), "crit" if mine else "good",
                     total, "exec.scope_prs")]
    block("proc_view", _sign)

    # Certificates lapsing inside 30 days — an expired cert stops a shipment at
    # the buyer, long after the goods are made.
    def _certs():
        r = conn.execute(
            "SELECT COUNT(*) AS total, SUM(CASE WHEN expiry_date IS NOT NULL "
            "AND expiry_date <= ? THEN 1 ELSE 0 END) AS soon "
            "FROM cmp_certs WHERE status <> 'revoked'", (d_month,)).fetchone()
        total = int(r["total"] or 0)
        if not total:
            return None
        soon = int(r["soon"] or 0)
        return [tile("certs_expiring", "book", "exec.certs_expiring", soon,
                     url_for("compliance.certs"), "crit" if soon else "good",
                     total, "exec.scope_certs")]
    block("cmp_view", _certs)

    # The one place home lists records instead of counting them. An order IS an
    # aggregate of milestones and only a handful are ever live, so the row grain
    # here is the ORDER (3 rows), never the milestone (18) — that is My Work's
    # job. Capped at 6: if this ever needs a scrollbar it has become My Work.
    def _order_rows():
        rows = conn.execute(
            "SELECT o.id, o.order_no, o.buyer, o.style_ref, o.qty, o.ship_date, "
            "COUNT(CASE WHEN m.actual_date IS NULL AND m.planned_date IS NOT NULL "
            "           AND m.planned_date < ? THEN 1 END) AS late_ms, "
            "COUNT(CASE WHEN m.actual_date IS NULL THEN 1 END) AS open_ms "
            "FROM ord_orders o LEFT JOIN ord_milestones m ON m.order_id = o.id "
            "WHERE o.status NOT IN ('shipped','closed','cancelled') "
            "GROUP BY o.id, o.order_no, o.buyer, o.style_ref, o.qty, o.ship_date "
            "ORDER BY late_ms DESC, o.ship_date ASC LIMIT 6", (d_today,)).fetchall()
        # Permitted but nothing on file is a state worth naming, not a blank gap:
        # the template says "no live orders on file yet" instead of printing 0.
        out["orders_empty"] = not rows
        for r in rows:
            late_days = 0
            if r["ship_date"] and r["ship_date"] < d_today:
                try:
                    late_days = (today - _date.fromisoformat(r["ship_date"][:10])).days
                except ValueError:
                    late_days = 0
            late_ms, open_ms = int(r["late_ms"] or 0), int(r["open_ms"] or 0)
            # An order with a missed milestone is NOT "on track" just because its
            # ship date is still in the future — that is the slip, three weeks
            # early. Saying "on track" here would contradict the orders_late tile
            # sitting directly above it, on the same screen.
            if late_days:
                tone, state = "critical", _loc(
                    "%d days late" % late_days,
                    "متأخر %s" % _ar_count(late_days, "يومين", "أيام", "يومًا"),
                    "%d gün gecikmeli" % late_days)
            elif late_ms:
                tone, state = "warning", _loc("Behind schedule", "متأخر عن الجدول",
                                              "Programın gerisinde")
            elif r["ship_date"]:
                tone, state = "live", _loc("On track", "على المسار", "Yolunda")
            else:
                tone, state = "info", _loc("No ship date", "بدون تاريخ شحن",
                                           "Sevk tarihi yok")
            out["orders"].append({
                "id": r["id"], "order_no": r["order_no"] or "—",
                "buyer": r["buyer"] or "—", "style": r["style_ref"] or "—",
                "qty": int(r["qty"] or 0), "ship_date": r["ship_date"] or "",
                "tone": tone, "ship_state": state,
                "ms": _loc("%d late" % late_ms, "%d متأخر" % late_ms, "%d geciken" % late_ms)
                if late_ms else _loc("%d open" % open_ms, "%d مفتوح" % open_ms,
                                     "%d açık" % open_ms),
                "ms_late": bool(late_ms),
            })
        return None
    block("view_dashboard", _order_rows)

    try:
        conn.close()
    except Exception:
        pass
    tiles.sort(key=lambda t: t["rank"])   # severity, not source-file order
    return out


# --------------------------------------------------------------------------
# Command Center (executive dashboard)
# --------------------------------------------------------------------------
@bp.route("/")
@login_required
def dashboard():
    # Scope-locked users (e.g. itsm_user) never see the command center — send
    # them straight to their system (single scope) or the filtered launcher.
    scope = system_scope(current_user())
    if scope:
        from app.hrm.perf.services import confirm_tasks, to_rate
        if to_rate(current_user(), 0)[1]:        # a line manager whose people wait for their marks: that comes first
            return redirect(url_for("hrm_perf.team"))
        if confirm_tasks(current_user()):        # then the marks their supervisors gave
            return redirect(url_for("hrm_perf.confirm", step="manager_confirm"))
        if len(scope) == 1:
            return redirect(url_for("main.module", key=next(iter(scope))))
        return redirect(url_for("main.launcher"))
    # Nothing on this page reaches the factory LAN any more. The four 127.0.0.1
    # systems are unreachable from Render BY DESIGN, so every number scraped from
    # them rendered 0 — and sla_health's `else 100` fallback rendered an
    # unreachable service desk as "SLA 100%, green". System status lives on
    # /health and the launcher, which both probe live; outage alerts reach the bell
    # from the notifications feed poller, which already writes (a GET must not).
    user = current_user()
    pulse = _factory_pulse(user)
    briefing = None
    if user_has_permission(user, "maint_view"):
        from app.insights import executive_summary
        briefing = executive_summary()
    return render_template(
        "dashboard.html",
        pulse=pulse["tiles"], orders=pulse["orders"],
        orders_empty=pulse["orders_empty"], pulse_head=_PULSE_HEAD,
        permitted=pulse["permitted"],
        greeting=_greeting(user), verdict=_verdict(pulse["tiles"]),
        freshness=_freshness(pulse["asof"]), briefing=briefing,
        active="command_center")


# --------------------------------------------------------------------------
# Application Launcher
# --------------------------------------------------------------------------
@bp.route("/launcher")
@permission_required("open_module")
def launcher():
    scope = system_scope(current_user())
    systems = [s for s in _systems() if scope is None or s["key"] in scope]
    statuses = health_svc.check_all(systems)
    return render_template("launcher.html", systems=systems, statuses=statuses,
                           active="launcher")


# --------------------------------------------------------------------------
# Generic module dispatcher (integrated apps + future-ready modules)
# --------------------------------------------------------------------------
MODULE_TABLES = {
    "ai_hub": {
        "intro": "module.ai_intro",
        "columns": ["Use Case", "Department", "Business Problem", "Expected Saving",
                    "Status", "Owner", "Priority", "Phase"],
        "rows": sc.AI_USE_CASES,
    },
    "automation": {
        "intro": "module.automation_intro",
        "columns": ["Process", "Department", "Manual Effort", "Frequency", "Tool",
                    "Status", "Time Saving", "Risk", "Owner"],
        "rows": sc.AUTOMATION_PROCESSES,
    },
    "finance": {
        "intro": "module.finance_intro",
        "columns": ["Initiative", "Type", "Expected Saving", "Status", "Owner", "Notes"],
        "rows": sc.FINANCE_ITEMS,
    },
    "bi": {
        "intro": "module.bi_intro",
        "columns": ["Dashboard", "Owner", "Refresh", "Status", "Last Update"],
        "rows": sc.BI_DASHBOARDS,
    },
    "production": {
        "intro": "module.production_intro",
        "columns": ["Line", "Status", "Efficiency", "Quality Issues", "Maint. Requests", "Risk"],
        "rows": sc.PRODUCTION_LINES,
    },
    "hr": {
        "intro": "module.hr_intro",
        "columns": ["Service", "Status", "Description"],
        "rows": sc.HR_SERVICES,
    },
    "procurement": {
        "intro": "module.procurement_intro",
        "columns": ["PR #", "Items", "Department", "Status", "Value"],
        "rows": sc.PROCUREMENT_ITEMS,
    },
    "governance": {
        "intro": "module.governance_intro",
        "columns": ["Area", "Status", "Description"],
        "rows": sc.GOVERNANCE_ITEMS,
    },
    "kb": {
        "intro": "module.kb_intro",
        "columns": ["Article", "Category", "Summary"],
        "rows": [("Reset your TC Platform password", "Account", "Step-by-step password reset"),
                 ("How to open a service desk ticket", "ITSM", "Submitting and tracking tickets"),
                 ("Requesting a new asset", "Assets", "Procurement and assignment flow"),
                 ("Reading the monitoring dashboard", "Monitoring", "Understanding server status"),
                 ("Submitting a project task", "Work", "Creating tasks in CommandTrack")],
    },
    "saplite": {
        "intro": "module.saplite_intro",
        "columns": ["Request", "Module", "Status"],
        "rows": [("Master data update", "MM", "Open"),
                 ("Cost center mapping", "CO", "In progress"),
                 ("Vendor onboarding", "MM", "Planned")],
    },
}


@bp.route("/module/<key>")
@permission_required("open_module")
def module(key):
    # Scope-locked users can only open their own system(s).
    scope = system_scope(current_user())
    if scope is not None and key not in scope:
        abort(403)
    # Production Visibility, BI and Probation are real working modules with their
    # own blueprints — open them directly (fully online, no external host needed).
    if key == "production":
        return redirect(url_for("production.index"))
    if key == "bi":
        return redirect(url_for("bi.index"))
    if key == "probation":
        return redirect(url_for("probation.dashboard"))

    row = _system_by_key(key)
    if not row or not row["enabled"]:
        abort(404)

    # Integrated apps -> embedded viewer (the platform concept) by default.
    # ?view=details shows the technical/launch info page instead.
    if row["is_integrated"]:
        status = health_svc.check_system(row)
        # Single Sign-On: when enabled, the iframe/open links go through the
        # platform's launch route (which mints a token and hands off), so the
        # user is signed straight into the system. Falls back to the raw URL.
        from app.routes.sso import sso_target_url
        embed_url = sso_target_url(key, row["base_url"])
        if request.args.get("view") == "details":
            return render_template("modules/integrated.html", system=row,
                                   status=status, active=key, embed_url=embed_url)
        return render_template("modules/embedded.html", system=row, status=status,
                               active=key, embed_url=embed_url)

    # Future-ready modules -> explanation + structured placeholder tables
    table = MODULE_TABLES.get(key)
    about = sc.MODULE_ABOUT.get(key)
    return render_template("modules/generic.html", system=row, table=table,
                           about=about, active=key)


# --------------------------------------------------------------------------
# Reports & Exports Center
# --------------------------------------------------------------------------
def _super_admin():
    """The audit trail is seen by the super admin ONLY (owner, 2026-11-29)."""
    return (current_user() or {}).get("role") == "super_admin"


@bp.route("/reports")
@permission_required("view_reports")
def reports():
    """Catalogue of live reports the current user may view, grouped by module."""
    groups = reports_svc.catalog(user_can, _super_admin())
    return render_template("reports.html", groups=groups, active="reports")


@bp.route("/reports/<key>")
@permission_required("view_reports")
def report_view(key):
    """A single report: filters + on-screen preview (first 300 rows) + exports."""
    spec = reports_svc.get(key)
    if not spec or not user_can(spec["perm"]) or (spec.get("super_only") and not _super_admin()):
        abort(404)
    if price_blind():
        spec = reports_svc.price_free(spec)
    result = reports_svc.run(key, request.args, limit=300)
    return render_template("report_view.html", spec=spec, rows=result["rows"],
                           count=result["count"], args=request.args, active="reports",
                           can_export=user_can("export_reports"))


@bp.route("/reports/<key>.<fmt>")
@permission_required("export_reports")
def report_export(key, fmt):
    """Export a report honouring the current filters as CSV / Excel / PDF."""
    spec = reports_svc.get(key)
    if (not spec or not user_can(spec["perm"]) or fmt not in ("csv", "xlsx", "pdf")
            or (spec.get("super_only") and not _super_admin())):
        abort(404)
    if price_blind():
        spec = reports_svc.price_free(spec)
    result = reports_svc.run(key, request.args, limit=20000)
    try:
        payload, mime, ext = reports_svc.export(spec, result["rows"], fmt)
    except Exception:  # noqa: BLE001 — e.g. reportlab/openpyxl missing
        abort(500)
    log_audit(current_user()["username"], "report_export",
              f"{key}.{fmt} ({result['count']} rows)", request.remote_addr or "")
    return send_file(io.BytesIO(payload), as_attachment=True,
                     download_name=f"tc_{key}.{ext}", mimetype=mime)


# --------------------------------------------------------------------------
# Technical Health page
# --------------------------------------------------------------------------
@bp.route("/sw.js")
def service_worker():
    """Serve the service worker from root so its scope covers the whole app."""
    from flask import send_from_directory, current_app
    resp = send_from_directory(current_app.static_folder, "sw.js",
                               mimetype="application/javascript")
    resp.headers["Service-Worker-Allowed"] = "/"
    resp.headers["Cache-Control"] = "no-cache"
    return resp


def _db_answers():
    """True when the database in use answers a query (PostgreSQL online, SQLite locally)."""
    try:
        conn = get_db()
        try:
            return conn.execute("SELECT 1 AS n").fetchone()["n"] == 1
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — the health page must open to say it is down
        return False


@bp.route("/health")
@permission_required("view_system_health")
def health():
    systems = _systems()
    statuses = health_svc.check_all(systems, use_cache=False)
    sync_health_notifications(systems, statuses, force=True)
    info = {
        "python": sys.version.split()[0],
        "platform": pyplatform.platform(),
        "env": Config.ENV,
        "db_path": "PostgreSQL" if _is_pg() else str(Config.DB_PATH),
        "db_ok": _db_answers(),
        "backup_dir": str(Config.BACKUP_DIR),
        "backup_ok": Config.BACKUP_DIR.exists(),
    }
    return render_template("health.html", systems=systems, statuses=statuses,
                           info=info, active="health")


# --------------------------------------------------------------------------
# Roadmap
# --------------------------------------------------------------------------
@bp.route("/roadmap")
@login_required
def roadmap():
    return render_template("roadmap.html", roadmap=sc.ROADMAP, active="roadmap")


# --------------------------------------------------------------------------
# Shared registry (Phase 5) — one directory of people + assets across systems,
# each row deep-links (via SSO) straight to its record in the owning system.
# --------------------------------------------------------------------------
@bp.route("/registry")
@permission_required("open_module")
def registry():
    if system_scope(current_user()) is not None:   # scope-locked roles can't see the cross-system registry
        abort(403)
    from app.services.registry import fetch_registry
    data = fetch_registry(_systems())
    return render_template("registry.html", registry=data, active="registry")


@bp.route("/api/registry/search")
@login_required
def api_registry_search():
    from app.services.registry import search_registry
    q = request.args.get("q", "")
    return jsonify(search_registry(_systems(), q))


# --------------------------------------------------------------------------
# Profile + self-service password change
# --------------------------------------------------------------------------
def _leave_state(user):
    """The "On leave" card (approvals/_leave.html); never breaks the page."""
    try:
        from app.approvals.services import leave_state
        return leave_state(user)
    except Exception:
        return {}


@bp.route("/profile")
@login_required
def profile():
    u = current_user()
    if u is not None and "sig_png" not in u:
        # Only the profile needs the current user's full signature image.
        conn = get_db()
        try:
            row = conn.execute("SELECT sig_png FROM users WHERE id=?", (u["id"],)).fetchone()
            u["sig_png"] = row["sig_png"] if row else None
        finally:
            conn.close()
    from app.services import passkey
    try:
        passkeys = passkey.list_for_user(u["id"])
    except Exception:  # noqa: BLE001 — the profile (password change) must always open
        passkeys = []
    return render_template("profile.html", active="profile", leave=_leave_state(u), passkeys=passkeys)


# --------------------------------------------------------------------------
# Digital signature — generate from a typed name (4 styles) and save one.
# The rendered PNG is stored on the user so it can be reused for sign-offs.
# --------------------------------------------------------------------------
_SIG_STYLES = {"great-vibes", "dancing-script", "sacramento", "satisfy"}


@bp.route("/profile/signature", methods=["POST"])
@login_required
def save_signature():
    user = current_user()
    data = request.get_json(silent=True) or {}
    style = (data.get("style") or "").strip().lower()[:40]
    name = (data.get("name") or "").strip()[:120]
    png = data.get("png") or ""
    if style and style not in _SIG_STYLES:
        return jsonify(error="unknown style"), 400
    if png and not png.startswith("data:image/png;base64,"):
        return jsonify(error="invalid image"), 400
    if len(png) > 400_000:                      # ~300 KB rendered PNG ceiling
        return jsonify(error="signature image too large"), 413
    if not (style and name and png):
        return jsonify(error="name, style and image are all required"), 400
    conn = get_db()
    try:
        conn.execute("UPDATE users SET sig_style=?, sig_name=?, sig_png=?, sig_updated_at=? WHERE id=?",
                     (style, name, png, utcnow(), user["id"]))
        conn.commit()
    finally:
        conn.close()
    log_audit(user["username"], "signature_save", f"style={style}", request.remote_addr or "")
    return jsonify(ok=True)


@bp.route("/profile/signature/quick", methods=["POST"])
@login_required
def quick_signature():
    """One-click signature: render the current user's name server-side (Great
    Vibes) and save it. The simplest way to get a usable signature on all papers."""
    user = current_user()
    from app.services.signature import generate_png, DEFAULT_STYLE
    name = (user.get("full_name") or user.get("username") or "").strip()
    png = generate_png(name)
    if not png:
        return jsonify(error="Could not generate a signature."), 500
    conn = get_db()
    try:
        conn.execute("UPDATE users SET sig_style=?, sig_name=?, sig_png=?, sig_updated_at=? WHERE id=?",
                     (DEFAULT_STYLE, name, png, utcnow(), user["id"]))
        conn.commit()
    finally:
        conn.close()
    log_audit(user["username"], "signature_quick", "", request.remote_addr or "")
    return jsonify(ok=True, png=png, name=name)


@bp.route("/profile/notifications", methods=["POST"])
@login_required
def save_notif_prefs():
    """Save the current user's notification preferences (currently: email on/off),
    merged into the stored JSON so the admin-set only_mine flag survives."""
    import json as _json
    user = current_user()
    data = request.get_json(silent=True) or {}
    conn = get_db()
    try:
        row = conn.execute("SELECT notif_prefs FROM users WHERE id=?", (user["id"],)).fetchone()
        try:
            prefs = _json.loads(row["notif_prefs"] or "{}") if row else {}
        except ValueError:
            prefs = {}
        if not isinstance(prefs, dict):
            prefs = {}
        prefs["email"] = bool(data.get("email", True))
        conn.execute("UPDATE users SET notif_prefs=? WHERE id=?",
                     (_json.dumps(prefs), user["id"]))
        conn.commit()
    finally:
        conn.close()
    return jsonify(ok=True, prefs=prefs)


@bp.route("/profile/signature/clear", methods=["POST"])
@login_required
def clear_signature():
    user = current_user()
    conn = get_db()
    try:
        conn.execute("UPDATE users SET sig_style=NULL, sig_name=NULL, sig_png=NULL, sig_updated_at=NULL WHERE id=?",
                     (user["id"],))
        conn.commit()
    finally:
        conn.close()
    log_audit(user["username"], "signature_clear", "", request.remote_addr or "")
    return jsonify(ok=True)


@bp.route("/profile/password", methods=["POST"])
@login_required
def change_password():
    user = current_user()
    f = request.form
    current = f.get("current_password") or ""
    new = f.get("new_password") or ""
    confirm = f.get("confirm_password") or ""

    conn = get_db()
    try:
        row = conn.execute("SELECT password_hash FROM users WHERE id=?", (user["id"],)).fetchone()
        if not row or not check_password_hash(row["password_hash"], current):
            flash("pw_current_wrong", "error")
            return redirect(url_for("main.profile"))
        if new != confirm:
            flash("pw_mismatch", "error")
            return redirect(url_for("main.profile"))
        ok, msg = validate_password(new)
        if not ok:
            flash(msg, "error")
            return redirect(url_for("main.profile"))
        if check_password_hash(row["password_hash"], new):
            flash("pw_same_as_old", "error")
            return redirect(url_for("main.profile"))
        # a new password ends the account's other sessions (other devices, a
        # remembered 30-day cookie); this one stays signed in
        conn.execute("UPDATE users SET password_hash=?, must_change_password=0, "
                     "last_password_change_at=?, session_epoch=COALESCE(session_epoch,0)+1 WHERE id=?",
                     (generate_password_hash(new), utcnow(), user["id"]))
        conn.commit()
        session["ep"] = conn.execute("SELECT session_epoch FROM users WHERE id=?",
                                     (user["id"],)).fetchone()["session_epoch"]
        g.pop("user", None)
        from app.services import passkey as _pk
        _pk.revoke_all(user["id"])     # fingerprint sign-in must be enabled again
        log_audit(user["username"], "password_change", "User changed own password",
                  request.remote_addr or "")
        flash("pw_changed", "success")
    finally:
        conn.close()
    # the first sign-in goes on to the work, not back to the profile it was stopped at
    return redirect(session.pop("pw_next", None) or url_for("main.dashboard" if user["must_change_password"] else "main.profile"))


# --------------------------------------------------------------------------
# User preferences (theme + language) — persisted to profile
# --------------------------------------------------------------------------
@bp.route("/prefs", methods=["POST"])
@login_required
def prefs():
    user = current_user()
    data = request.get_json(silent=True) or request.form
    theme = data.get("theme")
    lang = data.get("lang")
    fields, values = [], []
    if theme in ("light", "dark", "auto"):
        fields.append("theme_pref = ?"); values.append(theme)
    if lang in ("en", "ar", "tr"):
        fields.append("lang_pref = ?"); values.append(lang)
    if fields:
        values.append(user["id"])
        conn = get_db()
        try:
            conn.execute(f"UPDATE users SET {', '.join(fields)} WHERE id = ?", values)
            conn.commit()
        finally:
            conn.close()
        g.pop("user", None)
    return jsonify({"ok": True})


# --------------------------------------------------------------------------
# Notifications: mark read
# --------------------------------------------------------------------------
@bp.route("/notifications/read", methods=["POST"])
@login_required
def mark_notifications_read():
    # With an `id` (JSON or form) mark just that one read (clicking a single
    # notification); without one, mark all unread read ("Mark all read").
    nid = None
    if request.is_json:
        nid = (request.get_json(silent=True) or {}).get("id")
    nid = nid or request.form.get("id")
    try:
        nid = int(nid) if nid not in (None, "") else None
    except (TypeError, ValueError):
        nid = None
    from app.services import bell_scope
    conn = get_db()
    try:
        # Scoped to the reader: only rows they can see, and a broadcast is marked
        # read for them alone. Without this any signed-in account could clear the
        # CFO's "request to sign" by guessing an id.
        bell_scope.mark_read(conn, current_user(), nid)
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True})


def _notification_background_pass():
    try:
        try:
            systems = _systems()
        except Exception:
            systems = []
        has_targets = any(
            row["is_integrated"] and (row["base_url"] or row["health_url"])
            for row in systems
        )
        try:
            if has_targets:
                sync_system_notifications(systems)
        except Exception:
            pass
        try:
            # Outage alerts (and their auto-resolve) used to ride on a Command Center
            # GET, which must not write. They cannot ride on /health either: that page
            # needs view_system_health, which only the IT roles hold, so nobody else
            # could ever raise or clear one. This poller is the endpoint that already
            # writes, runs for every signed-in browser, and is throttled the same way
            # — checked before check_all(), because probing four hosts is the
            # expensive half of this, not the four SELECTs.
            if has_targets and health_sync_due():
                sync_health_notifications(systems, health_svc.check_all(systems))
        except Exception:
            pass
        try:
            from app.approvals.services import maybe_run_quote_wait_sweep
            maybe_run_quote_wait_sweep()   # rungs past Purchasing waiting on quotes -> Purchasing (throttled)
        except Exception:
            pass
        try:
            from app.approvals.delivery import maybe_run_overdue_alerts
            maybe_run_overdue_alerts()   # late purchase-order deliveries -> bell (throttled)
        except Exception:
            pass
        try:
            from app.services.alerts import dispatch_pending_alerts
            dispatch_pending_alerts()   # email/webhook any new critical alerts (once)
        except Exception:
            pass
        try:
            from app.approvals.market_check import kick
            kick()   # background market-price checks left queued (own thread, DB lease)
        except Exception:
            pass
        try:
            from app.services.auto_ticket import auto_create_tickets
            if has_targets:
                auto_create_tickets(systems)   # open ITSM tickets for new critical alerts (if enabled)
        except Exception:
            pass
    except Exception:
        pass
    finally:
        with _BG["lock"]:
            _BG["busy"] = False


def _kick_notification_sync():
    with _BG["lock"]:
        now = time.time()
        if _BG["busy"] or now - _BG["last"] < _BG_MIN_INTERVAL:
            return
        _BG["busy"] = True
        _BG["last"] = now
    try:
        threading.Thread(target=_notification_background_pass,
                         name="tc-notif-sync", daemon=True).start()
    except Exception:
        with _BG["lock"]:
            _BG["busy"] = False


@bp.route("/notifications/feed")
@login_required
def notifications_feed():
    """Lightweight JSON feed the top bar polls so brand-new notifications can
    chime, pop up and update the bell live without a page reload. Also pulls the
    four systems' own notifications into the feed in a background thread
    (throttled), so any alert from
    ITSM / Assets / Monitoring / CommandTrack shows up here too."""
    try:
        _kick_notification_sync()
    except Exception:
        pass
    from app.timefmt import local as _local_ts   # company clock, same text the bell's |lt shows
    user = current_user()
    notifs, unread = _unread_notifications(user)   # scope applied in bell_scope
    items = [{
        "id": n["id"], "severity": n["severity"], "module": n["module"],
        "title": n["title"], "message": n["message"],
        "created_at": _local_ts(n["created_at"]), "is_read": n["is_read"],
        "link": (n["link"] if "link" in n.keys() else None),
    } for n in notifs]
    max_id = max((it["id"] for it in items), default=0)
    return jsonify({"unread": unread, "max_id": max_id, "items": items})


# --------------------------------------------------------------------------
# Global search (phase 1: platform metadata + app names)
# --------------------------------------------------------------------------
@bp.route("/search")
@login_required
def search():
    """Platform-wide smart search (offline): modules + maintenance machines, spare
    parts and tickets + production lines. Substring + fuzzy (difflib) matching."""
    import difflib
    q = (request.args.get("q") or "").strip().lower()
    results = []
    if not q:
        return jsonify({"q": q, "results": results})

    user = current_user()
    from app.proc_scope import is_procurement_only
    proc_only = is_procurement_only(user)   # then only procurement results

    def fuzzy(hay):
        hay = (hay or "").lower()
        if q in hay:
            return True
        # typo tolerance on individual words
        return any(difflib.SequenceMatcher(None, q, w).ratio() >= 0.82 for w in hay.split())

    # 1) modules / apps
    for row in ([] if proc_only else _systems()):
        hay = " ".join(filter(None, [row["name_en"], row["name_ar"], row["name_tr"],
                                     row["desc_en"], row["key"], row["category"]]))
        if fuzzy(hay):
            results.append({"type": "module", "name": row["name_en"],
                            "sub": row["category"], "url": url_for("main.module", key=row["key"])})

    conn = get_db()
    try:
        if user_has_permission(user, "maint_view"):
            for m in conn.execute("SELECT id,code,name,asset_tag FROM mnt_machines WHERE is_active=1"):
                if fuzzy(f"{m['code']} {m['name']} {m['asset_tag'] or ''}"):
                    results.append({"type": "machine", "name": f"{m['code']} · {m['name']}",
                                    "sub": "Machine", "url": url_for("maintenance.machine_screen", key=m["code"])})
            for s in conn.execute("SELECT id,code,name FROM mnt_spare_parts WHERE is_active=1"):
                if fuzzy(f"{s['code']} {s['name']}"):
                    results.append({"type": "spare", "name": f"{s['code']} · {s['name']}",
                                    "sub": "Spare part", "url": url_for("maintenance.spare_profile", sid=s["id"])})
            # Tickets: the whole table in SQL (not the newest N + fuzzy, where every
            # MNT-2026-0011xx looked like MNT-2026-001100). Exact, then prefix ticket /
            # work-order number first, and those go ahead of machines and spares.
            esc = q.replace("!", "!!").replace("%", "!%").replace("_", "!_")
            has, pre = "%" + esc + "%", esc + "%"
            no, wo = "LOWER(ticket_no)", "LOWER(COALESCE(work_order_no,''))"
            hits = []
            # rk 2 = the number holds the digits ('0011'), 3 = only machine / description mention it
            for t in conn.execute(
                    "SELECT id,ticket_no,machine_code,description, CASE WHEN " + no + "=? OR " + wo + "=? THEN 0 "
                    "WHEN " + no + " LIKE ? ESCAPE '!' OR " + wo + " LIKE ? ESCAPE '!' THEN 1 "
                    "WHEN " + no + " LIKE ? ESCAPE '!' OR " + wo + " LIKE ? ESCAPE '!' THEN 2 ELSE 3 END AS rk "
                    "FROM mnt_tickets WHERE is_active=1 AND (" + no + " LIKE ? ESCAPE '!' OR " + wo
                    + " LIKE ? ESCAPE '!' OR LOWER(COALESCE(machine_code,'')) LIKE ? ESCAPE '!' "
                    "OR LOWER(COALESCE(description,'')) LIKE ? ESCAPE '!') ORDER BY rk, id DESC LIMIT 20",
                    (q, q, pre, pre, has, has, has, has, has, has)):
                hits.append((t["rk"], {"type": "ticket", "name": f"{t['ticket_no']} · {t['machine_code']}",
                                       "sub": "Ticket", "url": url_for("maintenance.ticket_detail", tid=t["id"])}))
            # spare requests (SPR-), engineering justifications (EJR-), PM work orders: by number,
            # ranked like a ticket number (tables / columns are literals, only q is a parameter).
            # Inside the number only for a pure number ('000033'): 'pr-20' is in every 'spr-2026-..'
            nhit = has if not any(c.isalpha() for c in q) else pre
            for col, sql, kind, sub_, link in (
                    ("r.request_no", "SELECT r.id, r.request_no num, r.ticket_id ref FROM mnt_requests r "
                     "JOIN mnt_tickets t ON t.id=r.ticket_id AND t.is_active=1 WHERE ", "spare_request",
                     "Spare request", lambda r: url_for("maintenance.ticket_detail", tid=r["ref"])),
                    ("ejr_no", "SELECT id, ejr_no num, id ref FROM mnt_eng_justifications WHERE is_active=1 AND ",
                     "justification", "Engineering justification",
                     lambda r: url_for("maintenance.justification", jid=r["ref"])),
                    ("pm_no", "SELECT id, pm_no num, id ref FROM mnt_pm_work_orders WHERE ", "pm_work_order",
                     "PM work order", lambda r: url_for("maintenance.pm"))):
                for r in conn.execute(sql + "LOWER(COALESCE(" + col + ",'')) LIKE ? ESCAPE '!' "
                                      "ORDER BY 1 DESC LIMIT 20", (nhit,)).fetchall():
                    num = (r["num"] or "").lower()
                    hits.append((0 if num == q else 1 if num.startswith(q) else 2,
                                 {"type": kind, "name": r["num"], "sub": sub_, "url": link(r)}))
            hits.sort(key=lambda h: h[0])    # stable: newest first inside a rank
            if hits and hits[0][0] == 0:     # an exact number: that document alone, not every lookalike
                hits = [h for h in hits if h[0] == 0]
            # only exact / prefix numbers go ahead of machines and spares (rank 2 'holds the
            # digits' and 3 'mentions it' follow, own number first). A short letter-only query
            # ('m', 'wo') is a prefix of every number: then exact only
            top = 2 if len(q) >= 4 or any(c.isdigit() for c in q) else 1
            first = sum(1 for r in results if r["type"] == "module")
            results[first:first] = [h for rk, h in hits if rk < top]
            results.extend(h for rk, h in hits if rk >= top)
            from app.approvals.guide import t as _gt
            if fuzzy(" ".join(_gt(x, k) for x in ("en", "ar", "tr") for k in ("mt2f.nav", "mt2f.search_terms"))):
                lg = user.get("lang_pref") or "en"
                results.append({"type": "module", "name": _gt(lg, "mt2f.nav"),
                                "sub": _gt(lg, "nav.maintenance"), "url": url_for("maintenance.heatmap")})
        from app.maintenance.preorders import can_review as _pp_review
        if _pp_review(user):
            from app.approvals.guide import t as _gt
            if fuzzy(" ".join(_gt(x, k) for x in ("en", "ar", "tr")
                              for k in ("pp.nav", "pp.title", "pp.search_terms"))):
                lg = user.get("lang_pref") or "en"
                results.append({"type": "module", "name": _gt(lg, "pp.nav"),
                                "sub": _gt(lg, "nav.maintenance"), "url": url_for("maintenance.preorders")})
        if user_has_permission(user, "proc_view"):
            from app.approvals.guide import t as _gt
            lg = user.get("lang_pref") or "en"
            if fuzzy(" ".join(_gt(x, k) for x in ("en", "ar", "tr")
                              for k in ("nav.proc_guide", "proc.guide.search_terms"))):
                results.append({"type": "module", "name": _gt(lg, "nav.proc_guide"),
                                "sub": _gt(lg, "nav.proc_home"),
                                "url": url_for("approvals.guide")})
            if (user_has_permission(user, "proc_receive")
                    and fuzzy(" ".join(_gt(x, "proc.delivery.recv_nav") for x in ("en", "ar", "tr")))):
                results.append({"type": "module", "name": _gt(lg, "proc.delivery.recv_nav"),
                                "sub": _gt(lg, "nav.warehouse"), "url": url_for("approvals.deliveries")})
            # PR vs PO: same gate as its route (proc_view; the page scopes the rows).
            if fuzzy(" ".join(_gt(x, k) for x in ("en", "ar", "tr")
                              for k in ("proc.prpo.nav", "proc.prpo.search_terms"))):
                results.append({"type": "module", "name": _gt(lg, "proc.prpo.nav"),
                                "sub": _gt(lg, "nav.proc_home"), "url": url_for("approvals.pr_vs_po")})
            # The overdue report: the same gate as its route (proc_admin; all requests).
            if (user_has_permission(user, "proc_admin")
                    and fuzzy(" ".join(_gt(x, "proc.analytics.ovd.title") for x in ("en", "ar", "tr")))):
                results.append({"type": "module", "name": _gt(lg, "proc.analytics.ovd.title"),
                                "sub": _gt(lg, "nav.proc_home"), "url": url_for("approvals.analytics_overdue")})
            # The savings tracker: the same gate as its route (management, full money view).
            if (user_has_permission(user, ("proc_pay", "proc_admin"))
                    and fuzzy(" ".join(_gt(x, k) for x in ("en", "ar", "tr")
                                       for k in ("sav.nav", "sav.search_terms")))):
                from app.approvals import services as _sav_svc
                if _sav_svc.money_view(user) == "full":
                    results.append({"type": "module", "name": _gt(lg, "sav.nav"),
                                    "sub": _gt(lg, "nav.proc_home"),
                                    "url": url_for("approvals.savings")})
            # Monthly report: the page's own scope (finance / management / warehouse / mapped managers).
            if fuzzy(" ".join(_gt(x, k) for x in ("en", "ar", "tr")
                              for k in ("mrep.nav", "mrep.search_terms"))):
                from app.approvals.monthly_report import nav_hidden as _mrep_hidden
                if not _mrep_hidden(user):
                    results.append({"type": "module", "name": _gt(lg, "mrep.nav"),
                                    "sub": _gt(lg, "nav.proc_home"),
                                    "url": url_for("approvals.monthly_report")})
            # Item history: every procurement viewer (rows they may not open are masked there).
            if fuzzy(" ".join(_gt(x, k) for x in ("en", "ar", "tr")
                              for k in ("proc.itemlife.nav", "proc.itemlife.search_terms"))):
                results.append({"type": "module", "name": _gt(lg, "proc.itemlife.nav"),
                                "sub": _gt(lg, "nav.proc_home"),
                                "url": url_for("approvals.item_life")})
        if user_has_permission(user, "proc_admin"):
            from app.approvals.bottleneck import SEARCH_TERMS as _bn_terms
            if fuzzy(_bn_terms):
                lg = user.get("lang_pref") or "en"
                from app.approvals.guide import t as _gt
                results.append({"type": "module", "name": _gt(lg, "bn.title"),
                                "sub": _gt(lg, "nav.proc_home"), "url": url_for("proc_bottleneck.index")})
        if user_has_permission(user, "proc_view"):
            from app.approvals import services as _proc_svc
            _all_prs = _proc_svc.sees_all_prs(user)   # a requester finds only their own
            _hr = _proc_svc.hr_depts(user)            # the HR Director: Human Resources' too
            for pr in conn.execute(
                    "SELECT id,pr_no,title,status FROM pr_requests WHERE is_active=1 "
                    + ("" if _all_prs else "AND (LOWER(requester)=LOWER(?)%s) " % (
                        " OR department IN (%s)" % ",".join("?" * len(_hr)) if _hr else ""))
                    + "ORDER BY id DESC LIMIT 300", (() if _all_prs else (user["username"], *_hr))):
                if fuzzy(f"{pr['pr_no']} {pr['title']}"):
                    results.append({"type": "pr", "name": f"{pr['pr_no']} · {pr['title'] or ''}",
                                    "sub": "Purchase request",
                                    "url": url_for("approvals.detail", pr_id=pr["id"])})
            from app.approvals import imports as _proc_imp
            if _all_prs:
                results.extend(_proc_imp.search(conn, fuzzy))
        if user_has_permission(user, "proc_catalogue"):
            # The item master, searched in the database rather than pulled into
            # memory: it holds five figures of rows, and the fuzzy() helper above
            # would have to walk every one of them on every keystroke.
            like = "%" + q + "%"
            for it in conn.execute(
                    "SELECT id, code, name, unit, active FROM proc_items "
                    "WHERE LOWER(code) LIKE LOWER(?) OR LOWER(name) LIKE LOWER(?) "
                    "ORDER BY CASE WHEN LOWER(code) LIKE LOWER(?) THEN 0 ELSE 1 END, "
                    "active DESC, code "
                    "LIMIT 20", (like, like, q + "%")):
                results.append({
                    "type": "item",
                    "name": f"{it['code']} · {it['name']}",
                    "sub": "Item" + ("" if it["active"] else " (retired)"),
                    "url": url_for("approvals.items", q=it["code"])})

        if has_permission(user["role"], "open_module") and not proc_only:
            for p in conn.execute("SELECT name,area FROM production_lines"):
                if fuzzy(f"{p['name']} {p['area']}"):
                    results.append({"type": "production", "name": p["name"], "sub": "Production line",
                                    "url": url_for("production.index")})

        # --- records from the newer modules -------------------------------
        # Each block is guarded: a deployment whose migrations have not created a
        # module's tables yet must never break the platform search box.
        def _scan(sql, hay, make, args=()):
            try:
                rows = conn.execute(sql, args).fetchall()
            except Exception:
                return
            for r in rows:
                try:
                    if fuzzy(hay(r)):
                        results.append(make(r))
                except Exception:
                    continue

        if user_has_permission(user, "view_dashboard") and not proc_only:
            _scan("SELECT id,order_no,buyer,style_name,style_ref FROM ord_orders "
                  "ORDER BY id DESC LIMIT 300",
                  lambda r: f"{r['order_no']} {r['buyer']} {r['style_name'] or ''} {r['style_ref'] or ''}",
                  lambda r: {"type": "order",
                             "name": f"{r['order_no']} · {r['buyer'] or ''}",
                             "sub": r["style_name"] or "Order",
                             "url": url_for("orders.detail", order_id=r["id"])})
        if user_has_permission(user, ("hrm_core_view", "hrm_core_manage")):
            _scan("SELECT id,code,name_en,name_ar FROM hrm_departments ORDER BY id LIMIT 300",
                  lambda r: f"{r['name_en']} {r['name_ar'] or ''} {r['code'] or ''}",
                  lambda r: {"type": "department", "name": r["name_en"], "sub": "HR department",
                             "url": url_for("hrm.settings_org", kind="departments", edit=r["id"])
                             if user_has_permission(user, "hrm_core_manage") else url_for("hrm.hub")})
        # --- HR lane A: employees (in scope), job changes, exits ---
        if not proc_only:
            try:
                from app.hrm.core import services as _hra
                results.extend(_hra.search_entities(user, q, user.get("lang_pref") or "en"))
            except Exception:
                pass
        # --- end HR lane A ---
        # --- Garments IO: bundles, operators, cartons, CAPAs ... (each lane's search()) ---
        if user_has_permission(user, "gio_view") and not proc_only:
            try:
                from app.gio import core as _gio
                results.extend(_gio.search(conn, q, user))
            except Exception:
                conn.rollback()
        # --- lane B: time & leave requests and shifts ---
        if user_has_permission(user, "hrm_time_view"):
            from app.hrm.core.services import dept_scope_sql
            scope, scope_args = dept_scope_sql(user)
            _scan("SELECT r.id, r.ref, r.kind, r.status, e.employee_code, e.employee_name FROM hrm_time_requests r "
                  f"JOIN prob_employees e ON e.id = r.employee_id WHERE {scope} ORDER BY r.id DESC LIMIT 300",
                  lambda r: f"{r['ref']} {r['employee_code'] or ''} {r['employee_name'] or ''}",
                  lambda r: {"type": "time request", "name": f"{r['ref']} · {r['employee_name'] or ''}",
                             "sub": f"{r['kind']} · {r['status']}",
                             "url": url_for("hrm_time.request_detail", rid=r["id"])}, scope_args)
            _scan("SELECT id, code, name_en, start_time, end_time FROM hrm_shifts ORDER BY code LIMIT 100",
                  lambda r: f"{r['code']} {r['name_en']}",
                  lambda r: {"type": "shift", "name": f"{r['code']} · {r['name_en']}",
                             "sub": f"{r['start_time']}–{r['end_time']}",
                             "url": url_for("hrm_time.roster", edit=r["id"])})
        # --- end lane B ---
        # --- lane C: payroll runs (by month) and advances (by reference) ---
        if user_has_permission(user, ("hrm_payroll_view", "hrm_payroll_manage", "hrm_payroll_approve")):
            _scan("SELECT id,period,version,status FROM hrm_pay_runs WHERE status!='cancelled' "
                  "ORDER BY id DESC LIMIT 60",
                  lambda r: f"payroll {r['period']} {r['status']}",
                  lambda r: {"type": "payroll", "name": f"Payroll {r['period']} v{r['version']}",
                             "sub": r["status"], "url": url_for("hrm_pay.run_view", run_id=r["id"])})
            from app.hrm.payroll import scope_j as _payscope
            _ps, _pargs = _payscope.sql(conn, user)          # the department / pay-group limit of the advances page
            _scan("SELECT a.id,a.ref,a.status,p.employee_code,p.employee_name FROM hrm_advances a "
                  f"JOIN prob_employees p ON p.id=a.employee_id WHERE 1=1{_ps} ORDER BY a.id DESC LIMIT 300",
                  lambda r: f"{r['ref']} {r['employee_code']} {r['employee_name'] or ''}",
                  lambda r: {"type": "advance", "name": f"{r['ref']} · {r['employee_name'] or ''}",
                             "sub": r["status"], "url": url_for("hrm_pay.advance_view", adv_id=r["id"])}, _pargs)
        # --- end lane C ---
        # ---- HR lane D: candidates (never the national ID), requisitions, vacancies, onboarding plans ----
        if user_has_permission(user, "hrm_recruit_view"):
            _scan("SELECT id,ref,full_name,name_ar,email,mobile FROM hrm_candidates ORDER BY id DESC LIMIT 500",
                  lambda r: f"{r['ref']} {r['full_name']} {r['name_ar'] or ''} {r['email'] or ''} {r['mobile'] or ''}",
                  lambda r: {"type": "candidate", "name": f"{r['ref']} · {r['full_name']}", "sub": "Candidate",
                             "url": url_for("hrm_recruit.candidate", cid=r["id"])})
            _scan("SELECT id,ref,title,status FROM hrm_requisitions ORDER BY id DESC LIMIT 300",
                  lambda r: f"{r['ref']} {r['title'] or ''}",
                  lambda r: {"type": "requisition", "name": f"{r['ref']} · {r['title'] or ''}", "sub": "Hiring requisition",
                             "url": url_for("hrm_recruit.requisition", rid=r["id"])})
            _scan("SELECT id,ref,title_en,title_ar FROM hrm_vacancies ORDER BY id DESC LIMIT 300",
                  lambda r: f"{r['ref']} {r['title_en']} {r['title_ar'] or ''}",
                  lambda r: {"type": "vacancy", "name": f"{r['ref']} · {r['title_en']}", "sub": "Vacancy",
                             "url": url_for("hrm_recruit.vacancy", vid=r["id"])})
        if user_has_permission(user, "hrm_onboard_view"):
            from app.hrm.core.services import dept_scope_sql
            _os, _oargs = dept_scope_sql(user, "e")
            _scan("SELECT p.id,p.ref,e.employee_name,e.employee_code FROM hrm_onb_plans p JOIN prob_employees e "
                  f"ON e.id=p.employee_id WHERE {_os} ORDER BY p.id DESC LIMIT 300",
                  lambda r: f"{r['ref']} {r['employee_name']} {r['employee_code']}",
                  lambda r: {"type": "onboarding", "name": f"{r['ref']} · {r['employee_name']}", "sub": "Onboarding plan",
                             "url": url_for("hrm_onboard.plan", pid=r["id"])}, _oargs)
        # ---- end lane D ----
        # ---- HR lane J: positions, issued letters, IT hand-offs, candidate imports, internal vacancies ----
        if not proc_only:
            try:
                from app.hrm.core.search_j import entities as _hrj_entities
                results.extend(_hrj_entities(conn, user, fuzzy))
            except Exception:
                conn.rollback()
        # ---- end lane J ----
        # ---- HR lane E: appraisal cycles, PIPs, courses, skills ----
        try:
            from app.hrm.perf.services import search_entities as _hrm_e_perf
            from app.hrm.learn.services import search_entities as _hrm_e_learn
            if not proc_only:
                results += _hrm_e_perf(user, q) + _hrm_e_learn(user, q)
        except Exception:
            pass
        # ---- end lane E ----
        # ---- HR lane F: merit cycles, benefit enrolments, expense claims (each in its own scope) ----
        if not proc_only:
            for _fmod in ("app.hrm.comp.services", "app.hrm.benefits.services", "app.hrm.expenses.services"):
                try:
                    import importlib
                    results.extend(importlib.import_module(_fmod).search(user, q))
                except Exception:
                    pass
        # ---- end lane F ----
        # ---- HR lane G: ER cases, safety incidents, HR compliance audits (each helper checks its own perms) ----
        if not proc_only:
            for _gmod in ("app.hrm.er.services", "app.hrm.safety.services", "app.hrm.compliance.services"):
                try:
                    results.extend(__import__(_gmod, fromlist=["search"]).search(user, q, user.get("lang_pref") or "en"))
                except Exception:
                    pass
        # ---- end lane G ----
        # ---- HR lane H: campaigns / policies / surveys / emergencies (HR); my policies + news (employees) ----
        if not proc_only:
            try:
                from app.hrm.engage import services as _hrm_h
                results.extend(_hrm_h.search_entities(user, q, _hrm_h.lang_of(user)))
            except Exception:
                pass
        # ---- end lane H ----
        # ---- HR lane I: travel requests (visible ones only) and HR reports ----
        if not proc_only:
            try:
                from app.hrm.travel import services as _hri_trv
                from app.hrm.analytics import services as _hri_an
                results.extend(_hri_trv.search_entities(user, q))
                results.extend(_hri_an.search_entities(user, q))
            except Exception:
                pass
        # ---- end lane I ----
        if user_has_permission(user, "cmp_view"):
            _scan("SELECT id,ref,scheme,site FROM cmp_audits ORDER BY id DESC LIMIT 200",
                  lambda r: f"{r['ref']} {r['scheme']} {r['site'] or ''}",
                  lambda r: {"type": "audit",
                             "name": f"{r['ref']} · {r['scheme']}",
                             "sub": "Compliance audit",
                             "url": url_for("compliance.audit_detail", audit_id=r["id"])})
        # my own chats (title / people), whatever my scope: Messages is open to everyone
        from app.chat import services as _chat
        if _chat.allowed(user):
            try:
                results.extend(_chat.search(conn, user["username"], fuzzy))
            except Exception:
                conn.rollback()
    finally:
        conn.close()
    # A question (3+ words, or a '?') -> "Ask Garamento" on top: it opens the widget with
    # the question (garamento.js reads #gm-ask=), answered from the user's own data scope.
    raw_q = (request.args.get("q") or "").strip()
    if len(raw_q.split()) >= 3 or "?" in raw_q or "؟" in raw_q:
        try:
            from urllib.parse import quote
            from app.services import garamento as _gm, garamento_tools as _gt
            if _gm.is_enabled() and _gt.available(user):
                results.insert(0, {"type": "ask", "name": _gt.text("ask.search", user.get("lang_pref") or "en"),
                                   "sub": "Garamento", "url": "#gm-ask=" + quote(raw_q[:300], safe="")})
        except Exception:                                          # noqa: BLE001
            pass
    return jsonify({"q": q, "results": results[:25]})


# ---------------------------------------------------------------------------
# My Work & Action Centre — one page with everything waiting on THIS user:
# approvals to sign, maintenance part-requests to decide, probation evaluations
# due, own PRs and maintenance tickets, and the latest unread alerts. Every
# section is permission-gated and defensively wrapped so one module's failure
# never blanks the page.
# ---------------------------------------------------------------------------
@bp.route("/my-work")
@login_required
def my_work():
    user = current_user()
    data = {"wh_counts": [], "wh_issues": [], "sign_queue": [], "maint_approvals": [], "prob_pending": [],
            "hrm_tasks": [], "hrm_time": {},   # hrm_time: lane B
            "my_prs": [], "my_wait": {}, "my_track": {}, "my_prs_action": [], "my_tickets": [], "my_pm": [], "my_labour": None, "alerts": [],
            "cmp_caps": [], "cmp_expiring": [], "late_milestones": [],
            "recv_queue": [], "store_issue": [], "po_queue": [],
            "stuck_postings": [], "pay_queue": [], "rev_queue": [], "missed_calls": [],
            "chat_unread": [], "otw": None}

    if user_has_permission(user, "wh_approve"):
        try:
            from app.warehouse.services import pending_counts_for
            data["wh_counts"] = pending_counts_for(user)
        except Exception:
            pass
        try:
            from app.warehouse.services import pending_issue_requests_for
            data["wh_issues"] = pending_issue_requests_for(user)
        except Exception:
            pass

    if user_has_permission(user, "proc_view"):
        try:
            from app.approvals import services as proc
            # The whole queue: the panel shows the first rows and the true count.
            data["sign_queue"] = proc.my_queue(user)
            proc.mark_quote_wait(data["sign_queue"])   # 'Waiting for Purchasing (quotes)' badges
            from app.approvals import porev
            data["rev_queue"] = porev.rev_queue(user)
            data["my_prs"] = [p for p in proc.list_prs(requester=user["username"], limit=10)
                              if p.get("status") not in ("closed", "cancelled")][:8]
            _steps = {}
            data["my_wait"] = proc.waiting_on(data["my_prs"], steps_out=_steps)
            # Draft or rejected: the requester is the one who must act.
            data["my_prs_action"] = [p for p in data["my_prs"]
                                     if data["my_wait"].get(p["id"], {}).get("kind") == "requester"]
            from app.approvals import track as _track   # last: a failure here keeps the rest
            data["my_track"] = (_track.row_status(data["my_prs"], steps=_steps)   # super admin only, for now
                                if user.get("role") == "super_admin" else {})
        except Exception:
            pass

    if user_has_permission(user, "proc_receive") or user_has_permission(user, "proc_purchasing"):
        try:
            conn = get_db()
            try:
                from app.approvals.delivery import recv_queue
                _all = recv_queue(conn, limit=None)               # overdue first
                data["recv_queue"], data["recv_total"] = _all[:10], len(_all)
                # "N orders on the way, M late" -> the On the way dashboard
                data["otw"] = {"n": sum(r["status"] == "in_transit" for r in _all),
                               "late": sum(r["status"] == "in_transit" and r["days_late"] > 0 for r in _all)}
            finally:
                conn.close()
        except Exception:
            pass

    if user_has_permission(user, "maint_store"):
        try:
            conn = get_db()
            try:
                data["store_issue"] = conn.execute(
                    "SELECT id, request_no, reason, status FROM mnt_requests WHERE status='approved' ORDER "
                    "BY id ASC LIMIT 10").fetchall()
            finally:
                conn.close()
        except Exception:
            pass

    if user_has_permission(user, "proc_purchasing"):
        try:
            conn = get_db()
            try:
                data["po_queue"] = conn.execute(
                    "SELECT id, pr_no, title, status FROM pr_requests WHERE is_active=1 AND "
                    "status='approved' ORDER BY id ASC LIMIT 10").fetchall()
                data["stuck_postings"] = conn.execute(
                    "SELECT DISTINCT r.id, r.pr_no, r.title, r.status FROM pr_stock_postings p JOIN "
                    "pr_requests r ON r.id=p.pr_id WHERE p.status IN ('failed','posting') ORDER BY r.id "
                    "ASC LIMIT 10").fetchall()
            finally:
                conn.close()
        except Exception:
            pass

    if user_has_permission(user, "proc_pay"):
        try:
            conn = get_db()
            try:
                data["pay_queue"] = conn.execute(
                    "SELECT id, pr_no, title, payment_status FROM pr_requests WHERE is_active=1 AND status "
                    "IN ('partially_received','received','closed') AND COALESCE(payment_status,'unpaid') <> 'paid' "
                    "ORDER BY id ASC LIMIT 10").fetchall()
            finally:
                conn.close()
        except Exception:
            pass

    if user_has_permission(user, "proc_admin") or user_has_permission(user, "proc_pay"):
        try:
            from app.approvals import imports as proc_imp
            data["agr_queue"] = proc_imp.approval_queue(user)
        except Exception:
            pass

    if user_has_permission(user, "proc_view"):   # monthly budget: the CFO stage's decisions
        try:
            from app.approvals import services as proc
            data["mb_queue"] = proc.budget_exception_queue(user)
        except Exception:
            pass

    if user_has_permission(user, "maint_approve"):
        try:
            conn = get_db()
            try:
                data["maint_approvals"] = conn.execute(
                    "SELECT a.id, a.level, a.approver_role, a.created_at, r.request_no, "
                    "r.id AS request_id FROM mnt_approvals a "
                    "JOIN mnt_requests r ON r.id = a.request_id "
                    "WHERE a.status='pending' AND r.status NOT IN ('rejected','returned','cancelled') "
                    # only the rung that is next in line, and only if it is this user's role
                    "AND NOT EXISTS (SELECT 1 FROM mnt_approvals b WHERE b.request_id=a.request_id "
                    "AND b.status='pending' AND b.level < a.level) "
                    "AND (? = 1 OR COALESCE(a.approver_role,'') IN ('', ?)) "
                    "ORDER BY a.id DESC LIMIT 10",
                    (1 if user_has_permission(user, "maint_admin") else 0,
                     user.get("role") or "")).fetchall()
            finally:
                conn.close()
        except Exception:
            pass

    # Suggested spare pre-orders: a count, for the managers who review them.
    from app.maintenance import preorders as _po
    if _po.can_review(user):
        try:
            conn = get_db()
            try:
                data["preorders_n"] = _po.pending_count(conn)   # cached 10 min per process
            finally:
                conn.close()
        except Exception:
            pass

    if user_has_permission(user, "maint_view"):
        try:
            conn = get_db()
            try:
                from app.maintenance import queues as _mq
                data["my_tickets"] = [dict(t, turn=_mq.my_turn(t, user)) for t in conn.execute(
                    "SELECT id, ticket_no, machine_code, status, priority, created_at, "
                    "assigned_to, requester, requester_user_id "
                    # tickets store the display name (and the id since requester_user_id
                    # was added), so matching the username alone found nothing
                    "FROM mnt_tickets WHERE is_active=1 "
                    "AND (requester_user_id=? OR requester IN (?,?) OR assigned_to IN (?,?)) "
                    "AND status NOT IN ('closed','cancelled','rejected') "
                    "ORDER BY id DESC LIMIT 8",
                    (user.get("id"), user["username"], user.get("full_name") or user["username"],
                     user["username"], user.get("full_name") or user["username"])).fetchall()]
                if user_has_permission(user, "maint_manage"):
                    data["maint_close"] = _mq.close_queue(conn)   # tested OK, waiting for Close
                data["my_pm"] = conn.execute(
                    "SELECT w.id, w.pm_no, w.scheduled_date, w.status, m.code AS mcode "
                    "FROM mnt_pm_work_orders w LEFT JOIN mnt_machines m ON m.id = w.machine_id "
                    "WHERE COALESCE(w.status,'') NOT IN ('completed','cancelled') "
                    "AND w.assigned_to IN (?,?) "
                    "ORDER BY CASE WHEN w.scheduled_date IS NULL THEN 1 ELSE 0 END, "
                    "w.scheduled_date ASC, w.id ASC LIMIT 8",
                    (user["username"], user.get("full_name") or user["username"])).fetchall()
            finally:
                conn.close()
        except Exception:
            pass

    if user_has_permission(user, "maint_technician"):
        try:   # a running hands-on session from the machine screen: "you are working on X"
            conn = get_db()
            try:
                from app.maintenance.machine_screen import auto_close_stale
                auto_close_stale(conn)   # a session forgotten > 12h is not "working since"
                data["my_labour"] = conn.execute(
                    "SELECT l.started_at, t.ticket_no, m.code AS mcode, m.name AS mname "
                    "FROM mnt_labour l JOIN mnt_tickets t ON t.id = l.ticket_id "
                    "LEFT JOIN mnt_machines m ON m.id = t.machine_id "
                    "WHERE l.user_id=? AND l.ended_at IS NULL ORDER BY l.id DESC LIMIT 1",
                    (user.get("id"),)).fetchone()
            finally:
                conn.close()
        except Exception:
            pass

    if user_has_permission(user, "prob_view") or user.get("hrm_link_verified"):   # a line manager needs no role for it
        try:
            from app.probation import services as prob
            data["prob_pending"] = prob.my_pending(user)[:10]
        except Exception:
            pass

    # HR workflow tasks waiting on me (own, role, or delegated). Not perm-gated:
    # a direct manager is assigned by the employee link, not by a role.
    try:
        from app.hrm import workflow as hrm_wf
        data["hrm_tasks"] = hrm_wf.pending_for(user)[:10]
    except Exception:
        pass
    # --- HR lane A: contracts expiring, files being opened, open exits ---
    try:
        from app.hrm.core import services as _hra
        data["hra_items"] = _hra.my_work_items(user)
    except Exception:
        data["hra_items"] = []
    # --- end HR lane A ---
    # --- lane B: my exceptions to justify + the T&A queue ---
    try:
        from app.hrm.time import requests as _hrt
        data["hrm_time"] = _hrt.my_work_items(user)
    except Exception:
        pass
    # --- end lane B ---
    # --- lane C: payroll maker-checker queues (batches, adjustments, penalties, rules, lock) ---
    try:
        from app.hrm.payroll import runs as hrm_pay_runs
        data["hrm_pay_items"] = hrm_pay_runs.work_items(user)
    except Exception:
        data["hrm_pay_items"] = []
    # --- end lane C ---

    # ---- HR lane D: interviews I still have to evaluate + onboarding checklist lines that are mine ----
    data["hrm_d_items"] = []
    try:
        from app.hrm.onboard.services import work_items as _hrm_d_work
        data["hrm_d_items"] = _hrm_d_work(user)[:10]
    except Exception:
        pass
    # ---- end lane D ----
    # ---- HR lane E: reviews / PIPs to acknowledge, appeals, class invitations, courses due, certificates ----
    data["hrm_e_items"] = []
    try:
        from app.hrm.perf.services import work_items as _hrm_e_perf_work
        from app.hrm.learn.services import work_items as _hrm_e_learn_work
        data["hrm_e_items"] = ([dict(i, ns="perf") for i in _hrm_e_perf_work(user)]
                               + [dict(i, ns="learn") for i in _hrm_e_learn_work(user)])[:12]
    except Exception:
        pass
    # ---- end lane E ----
    # ---- HR lane F: comp / benefits / expenses follow-ups; its engine tasks open their own page ----
    data["hrm_f_items"] = []
    for _fmod in ("app.hrm.comp.services", "app.hrm.benefits.services", "app.hrm.expenses.services"):
        try:
            import importlib
            data["hrm_f_items"].extend(importlib.import_module(_fmod).my_work_items(user))
        except Exception:
            pass
    try:
        from app.hrm.comp.common import decorate_tasks
        decorate_tasks(data["hrm_tasks"])
    except Exception:
        pass
    # ---- end lane F ----
    # ---- HR lane G: ER cases / hearings / answers, safety actions, compliance actions, ethics inbox ----
    data["hrm_g_items"] = []
    for _gmod in ("app.hrm.er.services", "app.hrm.safety.services", "app.hrm.compliance.services"):
        try:
            data["hrm_g_items"] += __import__(_gmod, fromlist=["search"]).work_items(user)
        except Exception:
            pass
    # ---- end lane G ----

    # ---- HR lane H: open emergency check-ins, policies to acknowledge, surveys to answer ----
    data["hrm_eng_items"] = []
    try:
        from app.hrm.engage.services import work_items as _hrm_h_work
        data["hrm_eng_items"] = _hrm_h_work(user)[:12]
    except Exception:
        pass
    # ---- end lane H ----
    # ---- HR lane I: trips to close, passports expiring, departures this week, acting as a delegate ----
    data["hrm_i_items"] = []
    try:
        from app.hrm.travel import services as _hri_trv
        from app.hrm.admin import services as _hri_adm
        data["hrm_i_items"] = [(k, n, u, None, None) for k, n, u in _hri_trv.my_work_items(user)] + [
            ("hrm.adm.mw.acting", 1, "/hr/tasks", d["from_name"] or d["from_un"], d["end_date"])
            for d in _hri_adm.acting_for(user)]
    except Exception:
        pass
    # ---- end lane I ----

    # Compliance: corrective actions that are open past their due date, and
    # certificates about to lapse — both are "act now or a shipment is at risk".
    if user_has_permission(user, "cmp_view"):
        try:
            conn = get_db()
            try:
                today = _date.today().isoformat()
                soon = (_date.today() + _timedelta(days=30)).isoformat()
                data["cmp_caps"] = conn.execute(
                    "SELECT f.id, f.finding, f.severity, f.due_date, f.audit_id, a.ref, a.scheme "
                    "FROM cmp_findings f JOIN cmp_audits a ON a.id = f.audit_id "
                    "WHERE f.status IN ('open','in_progress') AND f.due_date IS NOT NULL "
                    "AND f.due_date <= ? ORDER BY f.due_date ASC LIMIT 8", (soon,)).fetchall()
                data["cmp_expiring"] = conn.execute(
                    "SELECT id, name, expiry_date FROM cmp_certs "
                    "WHERE expiry_date IS NOT NULL AND expiry_date <= ? AND status != 'revoked' "
                    "ORDER BY expiry_date ASC LIMIT 6", (soon,)).fetchall()
            finally:
                conn.close()
        except Exception:
            pass

    # Orders: Time & Action milestones whose planned date has passed with no
    # actual — the earliest signal that a ship date is about to slip.
    from app.proc_scope import is_procurement_only
    if user_has_permission(user, "view_dashboard") and not is_procurement_only(user):
        try:
            conn = get_db()
            try:
                data["late_milestones"] = conn.execute(
                    "SELECT m.id, m.name, m.planned_date, o.id AS order_id, o.order_no, o.buyer "
                    "FROM ord_milestones m JOIN ord_orders o ON o.id = m.order_id "
                    "WHERE m.actual_date IS NULL AND m.planned_date IS NOT NULL "
                    "AND m.planned_date < ? "
                    "AND o.status NOT IN ('shipped','closed','cancelled') "
                    "ORDER BY m.planned_date ASC LIMIT 8",
                    (_date.today().isoformat(),)).fetchall()
            finally:
                conn.close()
        except Exception:
            pass

    # Garments IO: open CAPAs, cartons to close, re-plans to approve ... (each lane's my_work()).
    if user_has_permission(user, "gio_view"):
        try:
            from app.gio import core as _gio
            conn = get_db()
            try:
                data["gio_items"] = _gio.my_work(conn, user)[:12]
            finally:
                conn.close()
        except Exception:
            pass

    try:
        notifs, _unread = _unread_notifications(user)   # scope applied in bell_scope
        data["alerts"] = [n for n in notifs if not n["is_read"]][:8]
    except Exception:
        pass

    total_actions = (len(data["wh_issues"]) + len(data["wh_counts"]) + len(data["sign_queue"]) + len(data["maint_approvals"])
                     + len(data["prob_pending"]) + len(data["late_milestones"])
                     + len(data["hrm_tasks"])
                     + len(data["hrm_time"].get("excs") or []) + (data["hrm_time"].get("queue_n") or 0)   # lane B
                     + len(data.get("hrm_pay_items") or [])     # lane C
                     + len(data.get("hrm_d_items") or [])   # lane D
                     + len(data.get("hrm_e_items") or [])   # lane E
                     + len(data.get("hrm_f_items") or [])   # lane F
                     + len(data.get("hrm_g_items") or [])   # lane G
                     + len(data.get("hrm_eng_items") or [])   # lane H
                     + len(data.get("hrm_i_items") or [])   # lane I
                     + len(data["cmp_caps"]) + len(data["cmp_expiring"])
                     + len(data["recv_queue"]) + len(data["store_issue"])
                     + len(data["po_queue"]) + len(data["stuck_postings"])
                     + len(data["pay_queue"]) + len(data["my_prs_action"])
                     + len(data["rev_queue"])
                     + len(data.get("maint_close") or [])
                     + sum(1 for t in data["my_tickets"] if t.get("turn"))
                     + (1 if data.get("preorders_n") else 0)
                     + len(data.get("agr_queue") or [])
                     + len(data.get("gio_items") or [])
                     + len(data.get("mb_queue") or []))
    from app.calls import services as _calls
    if _calls.allowed(user):
        try:
            conn = get_db()
            try:
                data["missed_calls"] = _calls.missed_for(conn, user["username"])
            finally:
                conn.close()
        except Exception:
            pass
    from app.chat import services as _chat
    if _chat.allowed(user):
        try:
            conn = get_db()
            try:
                data["chat_unread"] = _chat.unread_threads(conn, user["username"])
            finally:
                conn.close()
        except Exception:
            pass
    return render_template("my_work.html", user=user, total_actions=total_actions,
                           active="my_work", today=_date.today().isoformat(),
                           leave=_leave_state(user), **data)
