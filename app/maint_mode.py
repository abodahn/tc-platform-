"""Maintenance mode (owner, 2026-12-23): while it is on, everybody except a super
admin gets one "under maintenance" page. Switched from Admin Center."""
import json
import threading
import time

from flask import jsonify, make_response, render_template, request

from app import csrf
from app.auth import current_user
from app.db import get_db, log_audit, utcnow

_KEY = "maintenance_mode"          # a row of auth_settings
_TTL = 5                           # seconds another worker may take to notice the switch
_cache = {"at": None, "state": None}
_lock = threading.Lock()

# A super admin must be able to get in; what else stays open is csrf._EXEMPT, the
# health check and the token-authenticated devices (a refused punch or scan is lost).
# The password pages too: a super admin who forgot theirs must still get in.
_OPEN_BLUEPRINTS = {"auth", "passkey"}
_OPEN_ENDPOINTS = {"static", "main.service_worker",
                   "accounts.forgot_password", "accounts.reset_password"}

TEXT = {
    "en": {"title": "Under maintenance", "h": "The system is under maintenance",
           "p": "We are working on it right now. Everything you saved is safe.",
           "auto": "This page opens the system by itself as soon as we finish.",
           "lost": "Your last action was not saved. Please do it again when the system opens.",
           "retry": "Try again", "login": "IT sign in", "logout": "Sign out"},
    "ar": {"title": "السيستم تحت الصيانة", "h": "السيستم تحت الصيانة",
           "p": "بنشتغل عليه دلوقتي. كل اللي حفظته موجود وآمن.",
           "auto": "الصفحة دي هتفتح السيستم لوحدها أول ما نخلّص.",
           "lost": "آخر حاجة عملتها ماتحفظتش. اعملها تاني لما السيستم يفتح.",
           "retry": "جرّب تاني", "login": "دخول الـ IT", "logout": "تسجيل الخروج"},
    "tr": {"title": "Bakımda", "h": "Sistem bakımda",
           "p": "Şu anda üzerinde çalışıyoruz. Kaydettiğiniz her şey güvende.",
           "auto": "İşimiz bitince bu sayfa sistemi kendiliğinden açar.",
           "lost": "Son işleminiz kaydedilmedi. Sistem açılınca lütfen yeniden yapın.",
           "retry": "Yeniden dene", "login": "BT girişi", "logout": "Çıkış yap"},
}


def state():
    """{"note", "by", "at"} while maintenance is on, else None."""
    at = _cache["at"]
    # One reader at a time. A fresh process waits for the first answer; after that
    # nobody waits, the others use the last one.
    if (at is None or time.monotonic() - at > _TTL) and _lock.acquire(blocking=at is None):
        try:
            if _cache["at"] == at:
                conn = get_db()
                try:
                    row = conn.execute("SELECT value FROM auth_settings WHERE key=?", (_KEY,)).fetchone()
                    _cache["state"] = json.loads(row["value"]) if row and row["value"] else None
                except Exception:
                    conn.rollback()
                    raise
                finally:
                    conn.close()
        except Exception:  # noqa: BLE001 - no database: keep what we last knew
            pass
        finally:
            _cache["at"] = time.monotonic()      # after the attempt: it can outlast _TTL
            _lock.release()
    return _cache["state"]


def last_known():
    """The same without the database, for the host's health check."""
    return _cache["state"]


def switch(on, note, user, ip=""):
    new = {"note": (note or "").strip()[:300], "by": user["username"], "at": utcnow()} if on else None
    value = json.dumps(new) if new else ""
    with _lock:      # a read already under way must not put the old answer back
        conn = get_db()
        try:
            conn.execute("INSERT OR IGNORE INTO auth_settings (key,value) VALUES (?,?)", (_KEY, value))
            conn.execute("UPDATE auth_settings SET value=? WHERE key=?", (value, _KEY))
            conn.commit()
        finally:
            conn.close()
        _cache.update(at=time.monotonic(), state=new)
    log_audit(user["username"], "maintenance_on" if on else "maintenance_off",
              new["note"] if new else "", ip)


def init_app(app):
    @app.before_request
    def _maintenance_gate():
        if (request.endpoint in _OPEN_ENDPOINTS or request.endpoint in csrf._EXEMPT
                or request.blueprint in _OPEN_BLUEPRINTS):
            return None
        st = state()
        if not st:
            return None
        user = current_user()
        if user and user["role"] == "super_admin":
            return None
        if "text/html" in (request.headers.get("Accept") or ""):
            lang = (user or {}).get("lang_pref") or request.accept_languages.best_match(list(TEXT))
            lang = lang if lang in TEXT else "en"
            resp = make_response(render_template("maintenance_mode.html", t=TEXT[lang], lang=lang,
                                                 note=st.get("note"), signed_in=bool(user)), 503)
        elif request.blueprint == "gio":
            # Not JSON: a scan station drops a queued scan on any JSON refusal, and keeps it on this.
            resp = make_response("maintenance", 503)
        else:
            resp = make_response(jsonify(ok=False, error="maintenance"), 503)
        resp.headers["Retry-After"] = "60"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    app.jinja_env.globals["maint_state"] = state
