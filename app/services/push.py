"""
TC Platform — Web Push (installed-app notifications while the app is closed).

Standard Web Push + VAPID through pywebpush; no third-party account. The bell
stays the source of truth: a background dispatcher reads NEW rows from the
`notifications` table and pushes each one to the registered devices of every
person whose bell shows it — bell_scope.visible_where, the bell's own rule:
an addressed row (target_user) goes to that person; a broadcast row (target_user
NULL) goes to its module's owners + super_admin; procurement-only and
scope-locked accounts get only what their bell lists.

Duplicate safety across gunicorn workers/instances: every cycle CLAIMS its rows
with one `UPDATE ... SET push_claim=<unique token> WHERE push_claim IS NULL`,
then pushes only the rows carrying its own token. A row can be claimed once.

Everything here is best-effort: a failure is logged (never the private key) and
can never break a request or the bell.
"""
import base64
import json
import logging
import os
import secrets
import threading
import time
from datetime import datetime, timezone, timedelta
from urllib.parse import urlsplit

from config import Config
from app.db import get_db, utcnow

log = logging.getLogger("tc.push")

INTERVAL = 10            # seconds between dispatcher cycles
BATCH = 200              # notifications examined per cycle
PER_USER = 5             # pushes per device per cycle; more -> one summary push
STALE = timedelta(hours=1)   # a row older than this is never pushed (dispatcher was off)
MAX_DEVICES = 10         # per user; the oldest registrations are dropped beyond this
TIMEOUT = 10             # seconds per push-service request
MAX_FAILS = 20           # consecutive failed cycles (e.g. 403 after a VAPID key change) -> drop the device
RETRY_EVERY = 60         # seconds between retries of a device's undelivered pushes (kept up to STALE)
RETRY_KEEP = 5           # undelivered pushes kept per device
RETRY_JOBS = 5           # devices retried per dispatcher cycle (a slow push host must not stall new pushes)
CALL_TTL = 60            # an incoming-call ring is useless once the caller hung up
DEFAULT_URL = "/my-work"

SCHEMA = """
CREATE TABLE IF NOT EXISTS push_subscriptions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    username    TEXT NOT NULL,
    endpoint    TEXT NOT NULL UNIQUE,
    p256dh      TEXT NOT NULL,
    auth        TEXT NOT NULL,
    user_agent  TEXT,
    created_at  TEXT,
    last_ok_at  TEXT,
    fail_count  INTEGER DEFAULT 0,
    since_id    INTEGER DEFAULT 0      -- never push notifications at or below this id
);
CREATE INDEX IF NOT EXISTS ix_push_sub_user ON push_subscriptions(username);
-- small key/value store: VAPID keys (when not in env) and the dispatcher floor
CREATE TABLE IF NOT EXISTS push_kv (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    k  TEXT NOT NULL UNIQUE,
    v  TEXT
);
"""

_TEXT = {
    "summary": {"en": "%d new notifications", "ar": "لديك %d إشعارات جديدة",
                "tr": "%d yeni bildirim"},
    "test": {"en": "Test notification — this device will receive your notifications.",
             "ar": "إشعار تجريبي — سيستقبل هذا الجهاز إشعاراتك.",
             "tr": "Test bildirimi — bu cihaz bildirimlerinizi alacak."},
}
APP_TITLE = "TC Platform"


def ensure_schema(conn):
    """Additive + idempotent (SQLite and PostgreSQL). Called from init_db."""
    conn.executescript(SCHEMA)
    conn.commit()
    try:
        conn.execute("ALTER TABLE notifications ADD COLUMN push_claim TEXT")
        conn.commit()
    except Exception:
        conn.rollback()   # already there
    try:
        # pushes a device could not take (push service down / timeout): retried, not lost
        conn.execute("ALTER TABLE push_subscriptions ADD COLUMN retry_json TEXT")
        conn.commit()
    except Exception:
        conn.rollback()   # already there
    try:
        conn.execute("CREATE INDEX IF NOT EXISTS ix_notifications_push "
                     "ON notifications(push_claim, id)")
        conn.commit()
    except Exception:
        conn.rollback()


def available():
    try:
        import pywebpush  # noqa: F401
        return True
    except Exception:
        return False


# --------------------------------------------------------------------------
# key/value + VAPID
# --------------------------------------------------------------------------
def _kv_get_or_init(conn, key, make):
    """Insert-if-absent then re-read: every worker ends up with the SAME value."""
    row = conn.execute("SELECT v FROM push_kv WHERE k=?", (key,)).fetchone()
    if row:
        return row["v"]
    conn.execute("INSERT OR IGNORE INTO push_kv (k, v) VALUES (?, ?)", (key, make()))
    conn.commit()
    return conn.execute("SELECT v FROM push_kv WHERE k=?", (key,)).fetchone()["v"]


def _b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _new_vapid():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    key = ec.generate_private_key(ec.SECP256R1())
    return json.dumps({
        "private": _b64(key.private_numbers().private_value.to_bytes(32, "big")),
        "public": _b64(key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)),
    })


_VAPID = {}


def vapid_keys(conn=None):
    """{'public', 'private'}: env TC_VAPID_PUBLIC_KEY/TC_VAPID_PRIVATE_KEY when both
    are set, else generated once and kept in push_kv. Never log the private key."""
    pub = (os.getenv("TC_VAPID_PUBLIC_KEY") or "").strip()
    priv = (os.getenv("TC_VAPID_PRIVATE_KEY") or "").strip()
    if pub and priv:
        return {"public": pub, "private": priv}
    if _VAPID:
        return dict(_VAPID)
    own = conn is None
    conn = conn or get_db()
    try:
        keys = json.loads(_kv_get_or_init(conn, "vapid", _new_vapid))
    finally:
        if own:
            conn.close()
    _VAPID.update(keys)
    return dict(_VAPID)


_ORIGIN = {"url": ""}


def note_origin(url_root):
    if not _ORIGIN["url"] and url_root:
        _ORIGIN["url"] = url_root


def vapid_sub():
    """VAPID 'sub' claim: https://<host> of TC_PUBLIC_URL, else Render's own public
    URL, else the host a device registered through. Never an email address."""
    for url in (Config.PUBLIC_URL, os.getenv("RENDER_EXTERNAL_URL"), _ORIGIN["url"]):
        host = urlsplit(url or "").hostname
        if host and "." in host:   # py-vapid refuses a dot-less host -> every push would fail
            return "https://" + host
    return "https://localhost"


# --------------------------------------------------------------------------
# subscriptions
# --------------------------------------------------------------------------
# Browser push services. A device endpoint must be on one of these: the server
# POSTs to it, so an arbitrary https URL would let any user aim it at other hosts.
PUSH_HOSTS = ("fcm.googleapis.com", "android.googleapis.com",   # Chrome, Edge-Android, Samsung, Opera
              "push.services.mozilla.com",                      # Firefox
              "notify.windows.com",                             # Edge on Windows (WNS)
              "push.apple.com")                                 # Safari / iOS home-screen apps


def _push_host(host):
    host = (host or "").lower().rstrip(".")
    return any(host == h or host.endswith("." + h) for h in PUSH_HOSTS)


_B64CH = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_=")


def validate_subscription(data):
    """Return (endpoint, p256dh, auth) or None."""
    if not isinstance(data, dict):
        return None
    endpoint = data.get("endpoint")
    keys = data.get("keys") if isinstance(data.get("keys"), dict) else {}
    p256dh, auth = keys.get("p256dh"), keys.get("auth")
    if not (isinstance(endpoint, str) and isinstance(p256dh, str) and isinstance(auth, str)):
        return None
    if len(endpoint) > 1024 or not endpoint.startswith("https://"):
        return None
    try:
        parts = urlsplit(endpoint)
    except ValueError:
        return None
    if not _push_host(parts.hostname) or any(c.isspace() for c in endpoint):
        return None
    if not (40 <= len(p256dh) <= 200 and 8 <= len(auth) <= 64):
        return None
    if not (set(p256dh) <= _B64CH and set(auth) <= _B64CH):
        return None
    return endpoint, p256dh, auth


def _max_notification_id(conn):
    row = conn.execute("SELECT MAX(id) AS m FROM notifications").fetchone()
    return int(row["m"] or 0)


def subscribe(conn, username, endpoint, p256dh, auth, user_agent=""):
    """Upsert by endpoint and bind it to `username` (a device re-registered by
    another account moves to that account). Only notifications created from now
    on are pushed to it. Returns the row id."""
    since = _max_notification_id(conn)
    now = utcnow()
    ua = (user_agent or "")[:300]
    conn.execute("INSERT OR IGNORE INTO push_subscriptions "
                 "(username, endpoint, p256dh, auth, user_agent, created_at, fail_count, since_id) "
                 "VALUES (?,?,?,?,?,?,0,?)", (username, endpoint, p256dh, auth, ua, now, since))
    # the profile page re-posts on every visit: move the cursor / reset failures only
    # when the device changes owner, or rows not yet dispatched would be skipped
    # a new owner never inherits the previous owner's undelivered pushes (retry_json)
    conn.execute("UPDATE push_subscriptions SET "
                 "since_id = CASE WHEN username<>? THEN ? ELSE since_id END, "
                 "fail_count = CASE WHEN username<>? THEN 0 ELSE fail_count END, "
                 "retry_json = CASE WHEN username<>? THEN NULL ELSE retry_json END, "
                 "username=?, p256dh=?, auth=?, user_agent=? WHERE endpoint=?",
                 (username, since, username, username, username, p256dh, auth, ua, endpoint))
    sid = conn.execute("SELECT id FROM push_subscriptions WHERE endpoint=?",
                       (endpoint,)).fetchone()["id"]
    ids = [r["id"] for r in conn.execute(
        "SELECT id FROM push_subscriptions WHERE username=? ORDER BY id DESC", (username,)).fetchall()]
    for old in ids[MAX_DEVICES:]:
        conn.execute("DELETE FROM push_subscriptions WHERE id=?", (old,))
    conn.commit()
    return sid


def unsubscribe(conn, username, endpoint):
    cur = conn.execute("DELETE FROM push_subscriptions WHERE endpoint=? AND username=?",
                       (endpoint, username))
    conn.commit()
    return (cur.rowcount or 0) > 0


def forget_device(sub_id, username):
    """Sign-out: this browser's device stops receiving that user's notifications."""
    conn = get_db()
    try:
        conn.execute("DELETE FROM push_subscriptions WHERE id=? AND username=?", (sub_id, username))
        conn.commit()
    finally:
        conn.close()


def user_subscriptions(conn, username):
    return [dict(r) for r in conn.execute(
        "SELECT * FROM push_subscriptions WHERE username=?", (username,)).fetchall()]


# --------------------------------------------------------------------------
# sending
# --------------------------------------------------------------------------
def safe_url(link):
    """Same-origin path only (the bell's own link), else the My Work page."""
    if not isinstance(link, str):
        return DEFAULT_URL
    link = link.strip()
    if (not link.startswith("/") or link.startswith("//") or "\\" in link
            or len(link) > 500 or any(ord(c) < 32 for c in link)):
        return DEFAULT_URL
    return link


def _trim(text, n):
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


def payload_for(row):
    p = {"title": _trim(row.get("title"), 100) or APP_TITLE,
         "body": _trim(row.get("message"), 180),
         "url": safe_url(row.get("link")),
         "tag": "tc-n-%s" % row.get("id")}
    if "buzz=1" in (row.get("link") or ""):   # approvals/remind.py: stay on screen + vibrate
        p["kind"] = "buzz"
    return p


def _lang(code):
    return code if code in ("en", "ar", "tr") else "en"


def _send(sub, payload, keys):
    """One push -> (result, http status or None). result: 'ok', 'gone' (404/410:
    drop the subscription) or 'fail'."""
    try:
        import pywebpush
        pywebpush.webpush(
            subscription_info={"endpoint": sub["endpoint"],
                               "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]}},
            data=json.dumps(payload, ensure_ascii=False),
            vapid_private_key=keys["private"],
            vapid_claims={"sub": vapid_sub()},   # fresh dict: pywebpush mutates it
            # high = FCM/APNs high priority: a normal one waits out Android Doze
            headers={"Urgency": "high"},
            timeout=TIMEOUT, ttl=CALL_TTL if payload.get("kind") == "call" else 86400)
        return "ok", 201
    except Exception as exc:  # noqa: BLE001
        resp = getattr(exc, "response", None)
        status = getattr(resp, "status_code", None)
        if status in (404, 410):
            return "gone", status
        # host + the push service's reason (e.g. BadJwtToken, VapidPkHashMismatch);
        # neither carries the private key
        log.warning("web push failed (%s) host=%s reason=%s", status or type(exc).__name__,
                    urlsplit(sub["endpoint"]).hostname, (getattr(resp, "text", "") or "")[:200])
        return "fail", status


def deliver(sub, payload, keys):
    """One push. Returns 'ok', 'gone' (404/410: drop the subscription) or 'fail'."""
    return _send(sub, payload, keys)[0]


def _record(conn, sub_id, result):
    if result == "ok":
        conn.execute("UPDATE push_subscriptions SET last_ok_at=?, fail_count=0 WHERE id=?",
                     (utcnow(), sub_id))
    elif result == "gone":
        conn.execute("DELETE FROM push_subscriptions WHERE id=?", (sub_id,))
    else:
        conn.execute("UPDATE push_subscriptions SET fail_count=COALESCE(fail_count,0)+1 "
                     "WHERE id=?", (sub_id,))
        conn.execute("DELETE FROM push_subscriptions WHERE id=? AND fail_count>=?",
                     (sub_id, MAX_FAILS))


def send_test(username, lang="en"):
    """Push a test to the user's OWN devices and wait for the answers, so the page
    can say what really happened. Returns [{'result', 'status'}] per device ([] =
    no device). At most MAX_DEVICES x TIMEOUT s, inside gunicorn's 120 s."""
    conn = get_db()
    try:
        subs = user_subscriptions(conn, username)
        if not subs:
            return []
        keys = vapid_keys(conn)
        conn.commit()   # no read transaction held during the network sends
        payload = {"title": APP_TITLE, "body": _TEXT["test"][_lang(lang)],
                   "url": DEFAULT_URL, "tag": "tc-test"}
        out = []
        for s in subs:
            res, status = _send(s, payload, keys)
            out.append({"id": s["id"], "result": res, "status": status})
        for o in out:
            _record(conn, o.pop("id"), o["result"])
        conn.commit()
        return out
    finally:
        conn.close()


# --------------------------------------------------------------------------
# retry: a push the device's push service did not take is kept and tried again
# --------------------------------------------------------------------------
def _queue_retry(conn, sub_id, username, payloads):
    """Keep pushes the device did not take. Bound to `username`: if the device moved
    to another account meanwhile, the pushes are dropped, never delivered to it.
    shortcut: read-modify-write without a compare; prod runs one dispatcher process
    (gunicorn --workers 1). Make it a compare-and-swap if that ever changes."""
    row = conn.execute("SELECT retry_json FROM push_subscriptions WHERE id=? AND username=?",
                       (sub_id, username)).fetchone()
    if not row:   # dropped (gone / MAX_FAILS) or re-bound to someone else
        return
    try:
        old = json.loads(row["retry_json"]) if row["retry_json"] else {}
    except ValueError:
        old = {}
    now = utcnow()
    fresh = [dict(p, _at=p.get("_at") or now) for p in payloads]   # age is per push, not per device
    job = {"try": now, "p": ((old.get("p") or []) + fresh)[-RETRY_KEEP:]}
    conn.execute("UPDATE push_subscriptions SET retry_json=? WHERE id=? AND username=?",
                 (json.dumps(job, ensure_ascii=False), sub_id, username))


def _retry(conn, keys, now):
    """Re-send what a device could not take, at most every RETRY_EVERY s and for
    up to STALE. A retry that fails again does not count toward MAX_FAILS (the
    first failure did). Each job is taken by one worker (compare-and-swap)."""
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM push_subscriptions WHERE retry_json IS NOT NULL ORDER BY id").fetchall()]
    conn.commit()
    sent, jobs = 0, 0
    for sub in rows:
        if jobs >= RETRY_JOBS:
            break
        try:
            job = json.loads(sub["retry_json"])
            last = datetime.strptime(job["try"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        except (ValueError, KeyError, TypeError):
            job, last = {}, None
        if last and (now - last).total_seconds() < RETRY_EVERY:
            continue
        cur = conn.execute("UPDATE push_subscriptions SET retry_json=NULL WHERE id=? AND retry_json=?",
                           (sub["id"], sub["retry_json"]))
        conn.commit()
        if (cur.rowcount or 0) != 1:
            continue   # another worker took it
        left = [p for p in (job.get("p") or []) if _fresh(p.get("_at"), now)]   # too old: dropped
        if not left:
            continue
        jobs += 1
        res = "ok"
        while left:
            res = deliver(sub, dict({k: v for k, v in left[0].items() if k != "_at"}, retry=True), keys)
            sent += 1
            if res != "ok":
                break
            left.pop(0)
        if res == "fail":
            _queue_retry(conn, sub["id"], sub["username"], left)
        else:
            _record(conn, sub["id"], res)
        conn.commit()
    return sent


# --------------------------------------------------------------------------
# dispatcher
# --------------------------------------------------------------------------
_FLOOR = {}


def _fresh(created_at, now):
    try:
        ts = datetime.strptime(str(created_at)[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return True
    return now - ts.replace(tzinfo=timezone.utc) <= STALE


def dispatch_once():
    """One cycle. Returns the number of pushes attempted. Safe to run concurrently
    from several workers: each row is claimed by exactly one of them."""
    if not available():
        return 0
    conn = get_db()
    try:
        low = conn.execute("SELECT MIN(since_id) AS m FROM push_subscriptions").fetchone()["m"]
        if low is None:   # no device registered
            return 0
        retried = 0
        if conn.execute("SELECT 1 FROM push_subscriptions WHERE retry_json IS NOT NULL").fetchone():
            retried = _retry(conn, vapid_keys(conn), datetime.now(timezone.utc))
        if "v" not in _FLOOR:
            # first run: everything already in the table is history and never pushed
            _FLOOR["v"] = int(_kv_get_or_init(conn, "floor",
                                              lambda: str(_max_notification_id(conn))))
        # rows at or below every device's since_id go to nobody: skip, never claim
        ids = [r["id"] for r in conn.execute(
            "SELECT id FROM notifications WHERE push_claim IS NULL AND id > ? "
            "ORDER BY id LIMIT %d" % BATCH, (max(_FLOOR["v"], int(low or 0)),)).fetchall()]
        if not ids:
            return retried
        token = "%s-%s" % (datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S"),
                           secrets.token_hex(6))
        conn.execute("UPDATE notifications SET push_claim=? WHERE push_claim IS NULL "
                     "AND id IN (%s)" % ",".join("?" * len(ids)), (token, *ids))
        conn.commit()
        rows = [dict(r) for r in conn.execute(
            "SELECT id, target_user, module, title, message, link, created_at "
            "FROM notifications WHERE push_claim=? ORDER BY id", (token,)).fetchall()]

        now = datetime.now(timezone.utc)
        fresh = {r["id"]: r for r in rows if _fresh(r["created_at"], now)}
        if not fresh:
            return retried
        subs = conn.execute("SELECT * FROM push_subscriptions").fetchall()
        names = sorted({s["username"] for s in subs})
        ph = ",".join("?" * len(names))
        # the full row: the bell rule needs role + extra_perms (DB roles, proc-only)
        users = {u["username"]: dict(u) for u in conn.execute(
            "SELECT * FROM users WHERE is_active=1 AND username IN (%s)" % ph,
            tuple(names)).fetchall()}
        from app.services.bell_scope import visible_where, unread_count
        idph = ",".join("?" * len(fresh))
        by_user = {}
        for name, user in users.items():
            # exactly the rows this person's bell lists (addressed, owned broadcasts,
            # procurement-only and system-scope filters)
            vis, params = visible_where(user)
            got = conn.execute("SELECT id FROM notifications WHERE id IN (%s) AND %s ORDER BY id"
                               % (idph, vis), [*fresh, *params]).fetchall()
            by_user[name] = [fresh[g["id"]] for g in got]
        if not any(by_user.values()):
            return retried
        keys = vapid_keys(conn)
        sent, results, work, again = retried, [], [], []
        for sub in subs:
            user = users.get(sub["username"])
            if not user:
                continue
            mine = [r for r in by_user[sub["username"]] if r["id"] > (sub["since_id"] or 0)]
            if not mine:
                continue
            if len(mine) > PER_USER:
                payloads = [{"title": APP_TITLE,
                             "body": _TEXT["summary"][_lang(user["lang_pref"])] % len(mine),
                             "url": DEFAULT_URL, "tag": "tc-summary"}]
            else:
                # procurement rows are stored in English: pushed in the reader's language
                from app.approvals.notif_text import localise_rows
                payloads = [payload_for(r) for r in localise_rows(mine, user["lang_pref"])]
            # the number on the installed app's icon (iOS home screen, desktop PWAs)
            if "badge" not in user:
                user["badge"] = unread_count(conn, user)
            for p in payloads:
                p["badge"] = user["badge"]
            work.append((sub, payloads))
        conn.commit()   # end the read transaction: no table locks held during network sends
        for sub, payloads in work:
            for i, p in enumerate(payloads):
                res = deliver(sub, p, keys)
                sent += 1
                if res != "ok":   # gone or unreachable: stop hammering this device this cycle
                    results.append((sub["id"], res))
                    if res == "fail":   # kept and retried (RETRY_EVERY), not lost
                        again.append((sub["id"], sub["username"], payloads[i:]))
                    break
            else:
                results.append((sub["id"], "ok"))
        for sid, res in results:
            _record(conn, sid, res)
        for sid, owner, left in again:
            _queue_retry(conn, sid, owner, left)
        conn.commit()
        return sent
    finally:
        conn.close()


_STATE = {"pid": None, "last_err": None, "last_cycle": None}
_LOCK = threading.Lock()


def _loop(interval):
    while True:
        time.sleep(interval)
        try:
            dispatch_once()
            _STATE["last_err"] = None
            _STATE["last_cycle"] = utcnow()
        except Exception as exc:  # noqa: BLE001
            msg = type(exc).__name__
            if msg != _STATE["last_err"]:   # once per distinct error, not every 10 s
                log.warning("web push dispatcher cycle failed: %s", msg)
            _STATE["last_err"] = msg


def start_dispatcher(interval=INTERVAL):
    """Start the per-process dispatcher thread once (after a fork too: keyed by pid).
    TC_PUSH_DISABLED=1 turns it off."""
    if (os.getenv("TC_PUSH_DISABLED") or "").strip() == "1":
        return False
    with _LOCK:
        if _STATE["pid"] == os.getpid():
            return False
        _STATE["pid"] = os.getpid()
    threading.Thread(target=_loop, args=(interval,), name="tc-push", daemon=True).start()
    return True
