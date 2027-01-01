"""
TC Platform — in-app chat ("Messages"): direct and group threads, record shares.

Production runs one gunicorn worker with threads, so there are no websockets:
an open thread polls /chat/t/<id>/poll every 2 s (10 s while hidden) and every
page asks /chat/unread every 20 s. All state lives in the database.

Rules:
  - every active signed-in user may chat; TC_CHAT=0 switches the feature off;
  - a direct thread is unique per pair (starting it again returns the same one);
    a group holds 2..GROUP_MAX people, its creator adds people, anyone leaves;
  - only current members read or write a thread; anyone else gets a 404;
  - text up to MAX_TEXT chars, stored verbatim (pages render it as text); the
    sender may delete their own message (soft: 'message deleted'); at most
    RATE_PER_MIN messages per user per minute;
  - unread = other people's messages above my last_read_id; reading a thread
    clears my bell row for it;
  - each recipient keeps ONE bell row per thread while it is unread (replaced on
    every message, so it rises to the top); recipients who are not looking at
    the thread also get a Web Push (kind 'chat', one tag per thread);
  - a share carries the record's number + status only (never its title or an
    amount); every recipient is checked with the record page's own permission
    test and the ones who cannot open it are skipped unless the sender insists.
    Sharing grants no access: the card links to the normal record page.
  - photos and files (TC_CHAT_FILES=0 hides them) live in chat_files as base64
    (Render has no disk); the BYTES decide the type, never the name or the
    browser's claim; only members who could see the message may fetch them;
    the server makes the thumbnail from the photo itself; one person sends at
    most UPLOAD_DAY_MAX bytes in 24 h; deleting the message wipes the bytes and
    the name; TC_CHAT_FILES=0 also stops serving the stored ones;
  - a message may answer an earlier one of the same thread (reply_to); a quote
    the reader may not see (posted before they joined) comes back as 'deleted';
  - seen ticks: page + poll carry the other members' last_read_id, the page
    draws them (no per-message work on the server);
  - reactions: one of REACTIONS per person per message (another replaces it, the
    same one takes it back), not on system / deleted messages, no bell or push.
    Every change is a NEW chat_reactions row (taken back: emoji ''), so its id is
    the change cursor the poll uses (rx) to update messages already on screen;
  - mute: chat_members.muted_until (8 h, a week, always); a muted member gets no
    bell row and no push for that thread, unread counts still move;
  - @mentions (groups only): the server keeps only active members whose
    '@Display Name' is really in the text; they get the bell + push even when
    they muted the thread ("X mentioned you"), the bell text stays private.
  - voice messages: an upload with voice=1 must BE audio by its bytes (WebM / Ogg /
    MP4), kind 'audio', same size / quota / kill switch as files; the length the
    page reports is clamped to 1..VOICE_MAX_S (display only); bell / push / inbox
    say "Voice message". The file route answers Range requests for it (Safari).
  - typing: POST /typing keeps (state, time) IN MEMORY for TYPING_TTL seconds; the
    poll lists the other members typing / recording. Sending a message clears it.
"""
import json
import logging
import os
import threading
import time

from app.calls.services import _ago, _lang, _names
from app.db import get_db, utcnow

log = logging.getLogger("tc.chat")

MAX_TEXT = 4000
MAX_NOTE = 1000
TITLE_MAX = 80
GROUP_MAX = 20           # people in a group, me included
RATE_PER_MIN = 30        # messages one user may send per minute
PAGE = 50                # messages per page (first view, 'load older')
POLL_BATCH = 200
VIEW_SECONDS = 8         # an open, visible thread polls every 2 s
SHARE_MAX = 20           # people + chats in one share
IMAGE_MAX = 2 * 1024 * 1024   # a photo after the page has resized it
FILE_MAX = 8 * 1024 * 1024    # any other file
THUMB_MAX = 200 * 1024        # old pages still send one; it is ignored
THUMB_PX = 360
UPLOAD_DAY_MAX = 100 * 1024 * 1024   # bytes one person may upload in 24 h (deleted files count too)
NAME_MAX = 200
QUOTE_LEN = 120
REACTIONS = ("\U0001F44D", "\u2705", "\u2764\uFE0F", "\U0001F602", "\U0001F64F", "\U0001F440")   # thumbs up, check, heart, joy, pray, eyes
RX_PER_MIN = 60          # reaction changes one user may make per minute
RX_BATCH = 500           # reaction changes one poll delivers
MUTE_FOR = {"8h": 8 * 3600, "1w": 7 * 86400}
MUTE_ALWAYS = "9999-12-31 00:00:00"
VOICE_MAX_S = 120        # a voice message, seconds (the page stops recording here)
AUDIO_EXT = {"audio/webm": "webm", "audio/ogg": "ogg", "audio/mp4": "m4a"}
TYPING_TTL = 6           # seconds a 'typing...' lasts without a new ping
TYPING_STATES = ("text", "voice")
IMAGE_EXT = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}
DOC_TYPES = {"pdf": "application/pdf", "csv": "text/csv",
             "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
             "xls": "application/vnd.ms-excel", "doc": "application/msword",
             "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}
REF_URL = {"pr": "/procurement/pr/%d", "ticket": "/maintenance/tickets/%d"}

# Who is looking at which thread: (username, thread_id) -> time of the last visible poll.
# shortcut: per-process memory, fine with ONE gunicorn worker; move it to a DB column
# (or a shared cache) if the service ever runs several workers.
_VIEWING = {}
_RX_RATE = {}   # username -> times of recent reaction changes (shortcut: per process, same as _VIEWING)
# shortcut: in-memory, so it only works with ONE web process (true on Render/on-prem today); move to a DB/redis table if we ever run >1 worker.
_TYPING = {}    # (thread id, username) -> (state, time.monotonic())
_TYPING_LOCK = threading.Lock()

_TEXT = {
    "bell_title": {"en": "Message from %s", "ar": "رسالة من %s", "tr": "%s size mesaj gönderdi"},
    "mention": {"en": "%s mentioned you", "ar": "%s ذكرك", "tr": "%s sizden bahsetti"},
    "shared": {"en": "Shared %s", "ar": "شارك %s", "tr": "Paylaştı: %s"},
    "new_msg": {"en": "New message", "ar": "رسالة جديدة", "tr": "Yeni mesaj"},
    "photo": {"en": "Photo", "ar": "صورة", "tr": "Fotoğraf"},
    "file": {"en": "File: %s", "ar": "ملف: %s", "tr": "Dosya: %s"},
    "a_file": {"en": "File", "ar": "ملف", "tr": "Dosya"},
    "voice": {"en": "Voice message", "ar": "رسالة صوتية", "tr": "Sesli mesaj"},
}


class ChatError(Exception):
    def __init__(self, code, status=400):
        super().__init__(code)
        self.code, self.status = code, status


def enabled():
    """TC_CHAT=0 switches the whole feature off (nav hidden, routes 404)."""
    return (os.getenv("TC_CHAT") or "").strip() != "0"


def files_enabled():
    """TC_CHAT_FILES=0 hides the paperclip and 404s the upload route."""
    return (os.getenv("TC_CHAT_FILES") or "").strip() != "0"


def allowed(user):
    return bool(user) and enabled() and bool(user.get("is_active", 1))


def _ph(seq):
    return ",".join("?" * len(seq))


def _text(value, n, required=True):
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise ChatError("invalid")
    value = value.strip()
    if required and not value:
        raise ChatError("empty")
    if len(value) > n:
        raise ChatError("too_long")
    return value


def _active_rows(conn, usernames):
    if not usernames:
        return {}
    return {r["username"]: dict(r) for r in conn.execute(
        "SELECT * FROM users WHERE is_active=1 AND username IN (%s)" % _ph(usernames),
        tuple(usernames)).fetchall()}


def _clean(conn, me, to, cap=GROUP_MAX - 1, allow_empty=False):
    """Distinct active usernames other than me, else ChatError."""
    if not isinstance(to, list):
        raise ChatError("invalid")
    if len(to) > cap * 2:      # refuse a huge list before doing any work on it
        raise ChatError("too_many", 409)
    if not all(isinstance(u, str) for u in to):
        raise ChatError("invalid")
    names = [u for u in dict.fromkeys(x.strip() for x in to) if u and u != me]
    if not names and not allow_empty:
        raise ChatError("no_one")
    if len(names) > cap:
        raise ChatError("too_many", 409)
    if names and set(_active_rows(conn, names)) != set(names):
        raise ChatError("unknown_user")
    return names


# --------------------------------------------------------------------------
# threads + members
# --------------------------------------------------------------------------
def get_thread(conn, tid):
    row = conn.execute("SELECT * FROM chat_threads WHERE id=?", (tid,)).fetchone()
    return dict(row) if row else None


def thread_for_member(conn, tid, username):
    """(thread, member) when `username` is a current member, else ChatError 404 —
    a non-member cannot even learn the thread exists."""
    t = get_thread(conn, tid) if isinstance(tid, int) else None
    m = conn.execute("SELECT * FROM chat_members WHERE thread_id=? AND username=? AND left_at IS NULL",
                     (tid, username)).fetchone() if t else None
    if not m:
        raise ChatError("not_found", 404)
    return t, dict(m)


def member_names(conn, tid):
    return [r["username"] for r in conn.execute(
        "SELECT username FROM chat_members WHERE thread_id=? AND left_at IS NULL ORDER BY id",
        (tid,)).fetchall()]


def direct(conn, me, other):
    """The one direct thread of this pair, made on first use."""
    key = "|".join(sorted((me, other)))
    row = conn.execute("SELECT * FROM chat_threads WHERE pair_key=?", (key,)).fetchone()
    if row:
        return dict(row)
    now = utcnow()
    try:
        cur = conn.execute("INSERT INTO chat_threads (kind, pair_key, created_by, created_at) "
                           "VALUES ('direct',?,?,?)", (key, me, now))
        tid = cur.lastrowid
        for u in (me, other):
            conn.execute("INSERT INTO chat_members (thread_id, username, joined_at, last_read_id) "
                         "VALUES (?,?,?,0)", (tid, u, now))
        conn.commit()
    except Exception:
        conn.rollback()          # the same pair started it at the same moment: theirs wins
        row = conn.execute("SELECT * FROM chat_threads WHERE pair_key=?", (key,)).fetchone()
        if not row:
            raise
        return dict(row)
    return get_thread(conn, tid)


def start(conn, user, to, title=None):
    """One person -> the direct thread; several -> a new group. Returns the thread."""
    me = user["username"]
    names = _clean(conn, me, to)
    if len(names) == 1:
        return direct(conn, me, names[0])
    title = " ".join(_text(title, 400, required=False).split())[:TITLE_MAX] or None
    now = utcnow()
    cur = conn.execute("INSERT INTO chat_threads (kind, title, created_by, created_at) "
                       "VALUES ('group',?,?,?)", (title, me, now))
    tid = cur.lastrowid
    for u in [me] + names:
        conn.execute("INSERT INTO chat_members (thread_id, username, joined_at, last_read_id) "
                     "VALUES (?,?,?,0)", (tid, u, now))
    _post(conn, tid, me, "system", "created")
    conn.commit()
    return get_thread(conn, tid)


def add(conn, thread, user, to):
    """The group's creator adds people (within GROUP_MAX). Returns who was added."""
    me = user["username"]
    if thread["kind"] != "group":
        raise ChatError("not_group", 409)
    if thread["created_by"] != me:
        raise ChatError("forbidden", 403)
    names = _clean(conn, me, to)
    rows = {r["username"]: r["left_at"] for r in conn.execute(
        "SELECT username, left_at FROM chat_members WHERE thread_id=?", (thread["id"],)).fetchall()}
    live = {u for u, left in rows.items() if left is None}
    new = [u for u in names if u not in live]
    if not new:
        return []
    if len(live) + len(new) > GROUP_MAX:
        raise ChatError("too_many", 409)
    now, last = utcnow(), thread["last_msg_id"] or 0
    for u in new:
        if u in rows:   # left earlier: back in
            conn.execute("UPDATE chat_members SET left_at=NULL, joined_at=?, last_read_id=?, from_id=? "
                         "WHERE thread_id=? AND username=?", (now, last, last, thread["id"], u))
        else:   # from_id: someone added later reads only what is posted from now on
            conn.execute("INSERT INTO chat_members (thread_id, username, joined_at, last_read_id, from_id) "
                         "VALUES (?,?,?,?,?)", (thread["id"], u, now, last, last))
    names_ = _names(conn, new)
    _post(conn, thread["id"], me, "system", "added", ref=(None, None, ", ".join(names_[u] for u in new)))
    conn.commit()
    return new


def leave(conn, thread, user):
    if thread["kind"] != "group":
        raise ChatError("not_group", 409)
    me = user["username"]
    conn.execute("UPDATE chat_members SET left_at=? WHERE thread_id=? AND username=? AND left_at IS NULL",
                 (utcnow(), thread["id"], me))
    _post(conn, thread["id"], me, "system", "left")
    _bell_clear(conn, me, thread["id"])
    conn.commit()


# --------------------------------------------------------------------------
# messages
# --------------------------------------------------------------------------
def _post(conn, tid, sender, kind, body, ref=(None, None, None), reply_to=None, mentions=None):
    with _TYPING_LOCK:   # the message is here: stop showing 'typing...'
        _TYPING.pop((tid, sender), None)
    """Insert one message and move the thread's 'last message'. Caller commits."""
    if body and kind != "system":   # translated for the other languages while it travels
        from app.ut.core import prewarm
        prewarm(body)
    now = utcnow()
    # Lock the thread row BEFORE taking an id: on PostgreSQL a second sender then waits
    # until this transaction commits, so ids in a thread become visible in order and
    # poll(after=N) cannot skip one.
    conn.execute("UPDATE chat_threads SET last_msg_at=? WHERE id=?", (now, tid))
    cur = conn.execute("INSERT INTO chat_messages (thread_id, sender, kind, body, ref_kind, ref_id, "
                       "ref_label, created_at, reply_to, mentions) VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (tid, sender, kind, body, ref[0], ref[1], ref[2], now, reply_to,
                        json.dumps(mentions) if mentions else None))
    mid = cur.lastrowid
    conn.execute("UPDATE chat_threads SET last_msg_id=? WHERE id=? AND COALESCE(last_msg_id,0)<?",
                 (mid, tid, mid))
    if kind != "system":   # my own message is read by me
        conn.execute("UPDATE chat_members SET last_read_id=? WHERE thread_id=? AND username=? "
                     "AND last_read_id<?", (mid, tid, sender, mid))
    return mid


def _rate(conn, me, n=1):
    c = conn.execute("SELECT COUNT(*) AS c FROM chat_messages WHERE sender=? AND created_at>=? "
                     "AND kind<>'system'", (me, _ago(60))).fetchone()["c"]
    if c + n > RATE_PER_MIN:
        raise ChatError("slow_down", 429)


_STATUS_WORDS = {}   # lang -> {"Pending": "قيد الموافقة", ...} from the proc.status.* keys


def local_label(label, lang):
    """'PR-7 · Pending' with the status in the reader's language (the stored label is English)."""
    lang = _lang(lang)
    if not label or lang == "en" or " · " not in label:
        return label
    words = _STATUS_WORDS.get(lang)
    if words is None:
        words = {}
        try:
            import json
            from pathlib import Path
            root = Path(__file__).resolve().parents[1] / "static" / "i18n"
            en = json.loads((root / "en.json").read_text(encoding="utf-8"))
            tr = json.loads((root / ("%s.json" % lang)).read_text(encoding="utf-8"))
            for k, v in tr.items():
                if k.startswith("proc.status."):
                    words[k[12:].replace("_", " ").capitalize()] = v
        except Exception:  # noqa: BLE001 — English is a fine fallback
            pass
        _STATUS_WORDS[lang] = words
    no, _sep, st = label.rpartition(" · ")
    return no + " · " + words.get(st, st)


def preview(kind, body, ref_label, lang="en", n=120, ref_kind=None):
    """Short text for the bell / push / inbox: the message, 'Shared PR-7 · Pending',
    'Photo' or 'File: name'."""
    if kind == "share":
        return _TEXT["shared"][_lang(lang)] % (local_label(ref_label, lang) or "")
    if kind == "file":
        if ref_kind in ("image", "audio"):
            return _TEXT["photo" if ref_kind == "image" else "voice"][_lang(lang)]
        return _TEXT["file"][_lang(lang)] % (ref_label or "")
    text = " ".join(str(body or "").split())
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


def _reply_id(conn, tid, me, value):
    """`value` when it names a message of this thread that I can see, else None
    (a bad reply_to is ignored, never an error)."""
    if isinstance(value, bool):
        return None
    try:
        rid = int(value)
    except (TypeError, ValueError):
        return None
    if not 0 < rid < 2 ** 31:    # SQLite cannot even bind an int above 2**63
        return None
    row = conn.execute("SELECT id FROM chat_messages WHERE id=? AND thread_id=? AND id>? AND kind<>'system'",
                       (rid, tid, _from_id(conn, tid, me))).fetchone()
    return rid if row else None


def _mentions(conn, thread, me, value, body):
    """The usernames of `value` that are active members of this GROUP (not me) and whose
    '@Display Name' is really in the text; anything else is dropped, never an error."""
    if thread["kind"] != "group" or not isinstance(value, list) or not body:
        return []
    want = list(dict.fromkeys(u for u in value[:GROUP_MAX * 2] if isinstance(u, str) and u and u != me))
    if not want:
        return []
    live = set(member_names(conn, thread["id"])) & set(_active_rows(conn, want))
    names = _names(conn, list(live))
    return [u for u in want if u in live and "@" + names[u] in body]


def send(conn, thread, user, body, reply_to=None, mentions=None):
    """A text message. Returns (message id, push job or None)."""
    me = user["username"]
    body = _text(body, MAX_TEXT)
    _rate(conn, me)
    ments = _mentions(conn, thread, me, mentions, body)
    mid = _post(conn, thread["id"], me, "text", body, reply_to=_reply_id(conn, thread["id"], me, reply_to),
                mentions=ments)
    job = _notify(conn, thread, me, "text", body, None, mentions=ments)
    conn.commit()
    return mid, job


def _safe_name(filename):
    """The base name without path parts / control or reserved characters, <= NAME_MAX
    (keeps the extension). Arabic names stay readable."""
    name = str(filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(c for c in name if c.isprintable() and c not in '<>:"|?*').strip(" .")
    root, dot, ext = name.rpartition(".")
    if not dot:
        root, ext = name, ""
    ext = ext[:10].lower()
    root = (root or "file")[:NAME_MAX - len(ext) - 1]
    return root + ("." + ext if ext else "")


def _audio_type(raw):
    """audio/webm (EBML), audio/ogg or audio/mp4 ('ftyp' box) by the magic bytes, else None."""
    if raw[:4] == b"\x1a\x45\xdf\xa3":
        return "audio/webm"
    if raw[:4] == b"OggS":
        return "audio/ogg"
    if raw[4:8] == b"ftyp":
        return "audio/mp4"
    return None


def check_file(raw, filename, voice=False):
    """(kind 'image'|'file'|'audio', content type, safe name), decided by the BYTES.
    voice=True takes audio only (and only there is audio taken). ChatError bad_type / too_large."""
    from app.services.file_view import _OLE, sniff
    raw = raw or b""
    if not raw:
        raise ChatError("bad_type")
    if len(raw) > FILE_MAX:
        raise ChatError("too_large", 413)
    if voice:
        mime = _audio_type(raw)
        if not mime:
            raise ChatError("bad_type")
        return "audio", mime, "voice." + AUDIO_EXT[mime]
    name = _safe_name(filename)
    ext = name.rpartition(".")[2] if "." in name else ""
    kind, mime = sniff(raw, "", name)
    if kind == "image":
        if mime not in IMAGE_EXT:          # bmp etc.: not a chat photo
            raise ChatError("bad_type")
        if len(raw) > IMAGE_MAX:
            raise ChatError("too_large", 413)
        root = name.rpartition(".")[0] if ext else name
        return "image", mime, root + "." + IMAGE_EXT[mime]   # the name says what the bytes are
    ok = {"pdf": kind == "pdf", "xlsx": kind == "xlsx", "docx": kind == "docx",
          "xls": raw[:8] == _OLE, "doc": raw[:8] == _OLE,
          "csv": kind == "csv" and b"\0" not in raw[:8192]}.get(ext)
    if not ok:
        raise ChatError("bad_type")
    return "file", DOC_TYPES[ext], name


def _thumb(raw):
    """(jpeg thumbnail, width, height) made HERE from the photo's own bytes, so the bubble
    always shows the picture that opens; (None, None, None) when Pillow cannot read it
    (the thumb route then serves the photo itself, <= IMAGE_MAX)."""
    try:
        import io
        from PIL import Image, ImageOps
        im = Image.open(io.BytesIO(raw), formats=("JPEG", "PNG", "GIF", "WEBP"))
        w, h = im.size
        if w * h > 16_000_000:      # a small file that would unpack huge in the one worker
            return None, None, None
        if im.getexif().get(0x0112) in (5, 6, 7, 8):   # EXIF: turned a quarter
            w, h = h, w
        im.draft("RGB", (THUMB_PX, THUMB_PX))          # JPEG: decode at a reduced scale
        im = ImageOps.exif_transpose(im).convert("RGBA")
        im.thumbnail((THUMB_PX, THUMB_PX))
        out = Image.new("RGB", im.size, "white")       # transparency turns white, not black
        out.paste(im, mask=im)
        buf = io.BytesIO()
        out.save(buf, "JPEG", quality=70)
        return buf.getvalue(), w, h
    except Exception:  # noqa: BLE001 — not a picture Pillow knows: no thumbnail
        return None, None, None


def _duration(value):
    """The page's claim of a voice message's length, clamped to 1..VOICE_MAX_S (display only)."""
    try:
        return max(1, min(VOICE_MAX_S, int(float(value))))
    except (TypeError, ValueError, OverflowError):
        return 1


def upload(conn, thread, user, filename, raw, caption=None, reply_to=None, mentions=None, voice=False, duration=None):
    """One photo / file / voice message as its own message (optional caption). Returns
    (message id, push job). The file row goes in BEFORE the message: the thread lock _post
    takes is then held for small statements only, never while MBs of base64 travel to the database."""
    import base64
    me = user["username"]
    kind, mime, name = check_file(raw, filename, voice)
    caption = _text(caption, MAX_TEXT, required=False)
    _rate(conn, me)
    used = conn.execute("SELECT COALESCE(SUM(size),0) AS s FROM chat_files WHERE uploader=? AND created_at>=?",
                        (me, _ago(86400))).fetchone()["s"]
    if int(used) + len(raw) > UPLOAD_DAY_MAX:
        raise ChatError("quota", 429)
    thumb, w, h = _thumb(raw) if kind == "image" else (None, None, None)
    rid = _reply_id(conn, thread["id"], me, reply_to)
    fid = conn.execute("INSERT INTO chat_files (thread_id, message_id, uploader, filename, content_type, kind, "
                       "size, width, height, content_b64, thumb_b64, created_at, duration) "
                       "VALUES (?,0,?,?,?,?,?,?,?,?,?,?,?)",
                       (thread["id"], me, name, mime, kind, len(raw), w, h, base64.b64encode(raw).decode("ascii"),
                        base64.b64encode(thumb).decode("ascii") if thumb else None, utcnow(),
                        _duration(duration) if kind == "audio" else None)).lastrowid
    ments = _mentions(conn, thread, me, mentions, caption)
    mid = _post(conn, thread["id"], me, "file", caption, (kind, None, name), rid, ments)
    conn.execute("UPDATE chat_files SET message_id=? WHERE id=?", (mid, fid))
    job = _notify(conn, thread, me, "file", caption, name, kind, ments)
    conn.commit()
    return mid, job


def file_for(conn, fid, username, col="content_b64"):
    """Metadata + ONE base64 column as 'data' (content_b64 or thumb_b64: never both, a photo
    is MBs) when `username` may fetch it: a current member of its thread who could see the
    message (not posted before they joined), message not deleted, files switched on.
    Anyone else: ChatError 404."""
    if not files_enabled():
        raise ChatError("not_found", 404)
    col = "thumb_b64" if col == "thumb_b64" else "content_b64"
    row = conn.execute("SELECT f.id, f.thread_id, f.message_id, f.kind, f.filename, f.content_type, f.%s AS data, "
                       "m.deleted_at FROM chat_files f JOIN chat_messages m ON m.id=f.message_id WHERE f.id=?"
                       % col, (fid,)).fetchone()
    if not row or row["deleted_at"]:
        raise ChatError("not_found", 404)
    _t, member = thread_for_member(conn, row["thread_id"], username)
    if row["message_id"] <= (member["from_id"] or 0):
        raise ChatError("not_found", 404)
    return dict(row)


def delete(conn, thread, user, mid):
    row = conn.execute("SELECT sender, kind, deleted_at FROM chat_messages WHERE id=? AND thread_id=?",
                       (mid, thread["id"])).fetchone()
    if not row:
        raise ChatError("not_found", 404)
    if row["sender"] != user["username"] or row["kind"] == "system":
        raise ChatError("forbidden", 403)
    if not row["deleted_at"]:
        conn.execute("UPDATE chat_messages SET deleted_at=?, body='', ref_kind=NULL, ref_id=NULL, "
                     "ref_label=NULL WHERE id=?", (utcnow(), mid))
        conn.execute("UPDATE chat_files SET content_b64='', thumb_b64=NULL, filename='' WHERE message_id=?", (mid,))
        for u in member_names(conn, thread["id"]):   # nothing unread left: no bell row either
            if not conn.execute("SELECT COUNT(*) AS c " + _UNREAD + " AND m.thread_id=?",
                                (u, u, thread["id"])).fetchone()["c"]:
                _bell_clear(conn, u, thread["id"])
        conn.commit()


def react(conn, thread, user, mid, emoji):
    """Toggle my reaction on a message: another emoji replaces mine, the same one takes it
    back. Each change deletes my old row and inserts a NEW one (taken back: emoji ''), so the
    row id is the poll's change cursor. Returns the message's reactions."""
    me = user["username"]
    if not isinstance(emoji, str) or emoji not in REACTIONS:
        raise ChatError("invalid")
    row = conn.execute("SELECT kind, deleted_at FROM chat_messages WHERE id=? AND thread_id=? AND id>?",
                       (mid, thread["id"], _from_id(conn, thread["id"], me))).fetchone() if 0 < mid < 2 ** 31 else None
    if not row:
        raise ChatError("not_found", 404)
    if row["kind"] == "system" or row["deleted_at"]:
        raise ChatError("forbidden", 403)
    now = time.time()
    hits = [t for t in _RX_RATE.get(me, ()) if now - t < 60]
    if len(hits) >= RX_PER_MIN:
        raise ChatError("slow_down", 429)
    _RX_RATE[me] = hits + [now]
    # lock the thread row BEFORE taking an id (as _post does): ids commit in order, rx=N skips none
    conn.execute("UPDATE chat_threads SET id=id WHERE id=?", (thread["id"],))
    old = conn.execute("SELECT emoji FROM chat_reactions WHERE message_id=? AND username=? ORDER BY id DESC",
                       (mid, me)).fetchone()
    conn.execute("DELETE FROM chat_reactions WHERE message_id=? AND username=?", (mid, me))
    conn.execute("INSERT INTO chat_reactions (thread_id, message_id, username, emoji, created_at) VALUES (?,?,?,?,?)",
                 (thread["id"], mid, me, "" if old and old["emoji"] == emoji else emoji, utcnow()))
    conn.commit()
    return _reactions(conn, [mid], me).get(mid, [])


def _reactions(conn, mids, me):
    """{message id: [{e, n, mine, who: [names]}]} in REACTIONS order; messages with none are left out."""
    if not mids:
        return {}
    picks = {}
    for r in conn.execute("SELECT message_id, username, emoji FROM chat_reactions WHERE message_id IN (%s) "
                          "AND emoji<>'' ORDER BY id" % _ph(mids), tuple(mids)).fetchall():
        picks.setdefault(r["message_id"], {})[r["username"]] = r["emoji"]   # one per person
    names = _names(conn, [u for p in picks.values() for u in p])
    out = {}
    for mid, p in picks.items():
        chips = []
        for e in REACTIONS:
            who = [u for u, x in p.items() if x == e]
            if who:
                chips.append({"e": e, "n": len(who), "mine": me in who, "who": [names[u] for u in who]})
        out[mid] = chips
    return out


def rx_now(conn, tid):
    """The newest reaction change of a thread: where the page's poll cursor starts."""
    return conn.execute("SELECT COALESCE(MAX(id),0) AS m FROM chat_reactions WHERE thread_id=?",
                        (tid,)).fetchone()["m"]


def mute(conn, member, value):
    """'8h' | '1w' | 'always' | 'off' for my membership of a thread. Returns muted_view()."""
    if not isinstance(value, str) or value not in ("off", "always", *MUTE_FOR):
        raise ChatError("invalid")
    until = None if value == "off" else MUTE_ALWAYS if value == "always" else _ago(-MUTE_FOR[value])
    conn.execute("UPDATE chat_members SET muted_until=? WHERE id=?", (until, member["id"]))
    conn.commit()
    return muted_view(until)


def muted_view(until):
    """None (not muted) | 'always' | the local 'YYYY-MM-DD HH:MM' it ends."""
    if not until or until <= utcnow():
        return None
    if until >= MUTE_ALWAYS:
        return "always"
    from app.timefmt import local
    return local(until, 16, clt=False)


def viewing(username, tid):
    return time.time() - _VIEWING.get((username, tid), 0) <= VIEW_SECONDS


def typing(tid, username, state):
    """'text' / 'voice': I am typing / recording in this thread (for TYPING_TTL s); anything
    else: I stopped. Memory only, never the database."""
    now = time.monotonic()
    with _TYPING_LOCK:
        for k in [k for k, v in _TYPING.items() if now - v[1] > TYPING_TTL]:
            del _TYPING[k]
        if state in TYPING_STATES:
            _TYPING[(tid, username)] = (state, now)
        else:
            _TYPING.pop((tid, username), None)


def typing_now(tid, me):
    """[(username, state)] of the others typing in this thread right now (never me)."""
    now = time.monotonic()
    with _TYPING_LOCK:
        return sorted((u, v[0]) for (t, u), v in _TYPING.items()
                      if t == tid and u != me and now - v[1] <= TYPING_TTL)


def mark_read(conn, thread, member):
    last = thread["last_msg_id"] or 0
    if (member["last_read_id"] or 0) < last:
        conn.execute("UPDATE chat_members SET last_read_id=? WHERE id=? AND last_read_id<?",
                     (last, member["id"], last))
    _bell_clear(conn, member["username"], thread["id"])
    conn.commit()


def opened(conn, thread, member):
    """The thread page was opened: I am looking at it and have read it."""
    _VIEWING[(member["username"], thread["id"])] = time.time()
    mark_read(conn, thread, member)


def _quote(q, names, floor):
    """{id, name, text, deleted, file} of a replied-to message; text hidden when it is
    deleted or older than what this reader may see."""
    gone = bool(q["deleted_at"]) or q["id"] <= floor
    if gone:
        text = ""
    elif q["kind"] == "file":
        text = (q["ref_label"] or "") if q["ref_kind"] == "file" else ""
    else:
        text = " ".join(str(q["body"] or q["ref_label"] or "").split())[:QUOTE_LEN]
    return {"id": q["id"], "name": "" if gone else names.get(q["sender"], q["sender"]), "text": text,
            "deleted": gone, "file": q["ref_kind"] if q["kind"] == "file" and not gone else None,
            "typed": not gone and q["kind"] != "file" and bool(q["body"])}   # vs a shared record's label


def _view(conn, rows, me):
    from app.timefmt import local
    if not rows:
        return []
    tid = rows[0]["thread_id"]
    # TC_CHAT_FILES=0: no cards either (the routes 404 the bytes)
    fmids = [r["id"] for r in rows if r["kind"] == "file" and not r["deleted_at"]] if files_enabled() else []
    files = {f["message_id"]: f for f in conn.execute(
        "SELECT id, message_id, kind, filename, size, width, height, duration FROM chat_files WHERE message_id IN (%s)"
        % _ph(fmids), tuple(fmids)).fetchall()} if fmids else {}
    qids = sorted({r["reply_to"] for r in rows if r["reply_to"]})
    quoted = {q["id"]: q for q in conn.execute(
        "SELECT id, sender, kind, body, ref_kind, ref_label, deleted_at FROM chat_messages "
        "WHERE thread_id=? AND id IN (%s)" % _ph(qids), (tid, *qids)).fetchall()} if qids else {}
    floor = _from_id(conn, tid, me) if quoted else 0
    ments = {}
    for r in rows:
        try:
            ments[r["id"]] = [u for u in json.loads(r["mentions"] or "[]") if isinstance(u, str)]
        except (ValueError, TypeError, KeyError, IndexError):
            ments[r["id"]] = []
    rxs = _reactions(conn, [r["id"] for r in rows if r["kind"] != "system" and not r["deleted_at"]], me)
    names = _names(conn, [r["sender"] for r in rows] + [q["sender"] for q in quoted.values()]
                   + [u for us in ments.values() for u in us])
    out = []
    for r in rows:
        dead = bool(r["deleted_at"])
        ref = fil = None
        if r["kind"] == "share" and not dead and r["ref_kind"] in REF_URL and r["ref_id"]:
            ref = {"kind": r["ref_kind"], "label": r["ref_label"],
                   "url": REF_URL[r["ref_kind"]] % int(r["ref_id"])}
        f = files.get(r["id"])
        if f:
            fil = {"id": f["id"], "kind": f["kind"], "name": f["filename"], "size": f["size"],
                   "w": f["width"], "h": f["height"], "dur": f["duration"]}
        q = quoted.get(r["reply_to"]) if r["reply_to"] else None
        out.append({"id": r["id"], "sender": r["sender"], "name": names.get(r["sender"], r["sender"]),
                    "mine": r["sender"] == me, "kind": r["kind"], "deleted": dead,
                    "body": "" if dead else (r["body"] or ""),
                    "extra": r["ref_label"] if r["kind"] == "system" else None,
                    "ref": ref, "file": fil, "reply": _quote(q, names, floor) if q else None,
                    "reactions": rxs.get(r["id"], []),
                    "mentions": [] if dead else [[u, names.get(u, u)] for u in ments[r["id"]]],
                    "at": local(r["created_at"], 16, clt=False)})
    return out


def reads(conn, tid, me):
    """{username: [last_read_id, from_id, name]} of the other current, ACTIVE members (a
    disabled account never reads again: it would hold the ticks at 'Sent'); the page draws
    the seen ticks from it, the name covers people added after it loaded. One small query."""
    return {r["username"]: [r["last_read_id"] or 0, r["from_id"] or 0, r["full_name"] or r["username"]]
            for r in conn.execute(
                "SELECT m.username, m.last_read_id, m.from_id, u.full_name FROM chat_members m "
                "JOIN users u ON u.username=m.username WHERE m.thread_id=? AND m.left_at IS NULL "
                "AND m.username<>? AND u.is_active=1", (tid, me)).fetchall()}


def _from_id(conn, tid, me):
    r = conn.execute("SELECT from_id FROM chat_members WHERE thread_id=? AND username=?", (tid, me)).fetchone()
    return (r["from_id"] or 0) if r else 0


def page(conn, thread, me, before=None, limit=PAGE):
    """The newest `limit` messages (below `before`, above my from_id), oldest first + whether more exist."""
    sql = "SELECT * FROM chat_messages WHERE thread_id=? AND id>?"
    args = [thread["id"], _from_id(conn, thread["id"], me)]
    if before:
        sql += " AND id<?"
        args.append(int(before))
    rows = conn.execute(sql + " ORDER BY id DESC LIMIT %d" % (int(limit) + 1), tuple(args)).fetchall()
    more = len(rows) > limit
    rows = list(reversed(rows[:limit]))
    return {"messages": _view(conn, rows, me), "more": more}


def poll(conn, thread, member, after=0, visible=True, rx=None):
    """New messages above `after` + deletions + reads; with `rx` (the page's reaction cursor)
    also {rx, reactions: {message id: chips}} for messages whose reactions changed since."""
    me = member["username"]
    after = max(0, int(after or 0))
    if visible:
        _VIEWING[(me, thread["id"])] = time.time()
        mark_read(conn, get_thread(conn, thread["id"]), member)
    after = max(after, member.get("from_id") or 0)
    rows = conn.execute("SELECT * FROM chat_messages WHERE thread_id=? AND id>? ORDER BY id LIMIT %d"
                        % POLL_BATCH, (thread["id"], after)).fetchall()
    # shortcut: deletions reach open pages for 60 s (polls are <= 10 s apart); a page
    # asleep longer shows a deleted message until it is reloaded
    gone = [r["id"] for r in conn.execute(
        "SELECT id FROM chat_messages WHERE thread_id=? AND id<=? AND deleted_at>=?",
        (thread["id"], after, _ago(60))).fetchall()]
    conn.commit()
    msgs = _view(conn, rows, me)
    rd = reads(conn, thread["id"], me)
    out = {"messages": msgs, "deleted": gone, "last_id": msgs[-1]["id"] if msgs else after,
           "unread": unread_total(conn, me), "reads": rd,
           "typing": [{"name": rd[u][2], "state": st} for u, st in typing_now(thread["id"], me) if u in rd]}
    if rx is not None:
        ch = conn.execute("SELECT id, message_id FROM chat_reactions WHERE thread_id=? AND id>? AND message_id>? "
                          "ORDER BY id LIMIT %d" % RX_BATCH,
                          (thread["id"], rx, member.get("from_id") or 0)).fetchall()
        mids = sorted({r["message_id"] for r in ch})
        chips = _reactions(conn, mids, me)
        out["rx"] = max([rx] + [r["id"] for r in ch])
        out["reactions"] = {m: chips.get(m, []) for m in mids}
    return out


# --------------------------------------------------------------------------
# bell + push
# --------------------------------------------------------------------------
def _bell_key(tid):
    return "chat:%d" % tid


def _bell_clear(conn, username, tid):
    # deleted, not marked read: chat rows must not pile up in the shared notifications table
    conn.execute("DELETE FROM notifications WHERE module='chat' AND target_user=? AND ext_key IN (?,?)",
                 (username, _bell_key(tid), _bell_key(tid) + ":m"))


def _notify(conn, thread, me, kind, body, ref_label, ref_kind=None, mentions=()):
    """Bell row (one per recipient + thread) for everyone not looking at the thread and
    not muting it (a mention gets through a mute); returns the push job for them (sent off
    the request thread). Caller commits."""
    rows = conn.execute(
        "SELECT m.username, m.muted_until, u.lang_pref FROM chat_members m JOIN users u ON u.username=m.username "
        "WHERE m.thread_id=? AND m.left_at IS NULL AND m.username<>? AND u.is_active=1",
        (thread["id"], me)).fetchall()
    now, ment = utcnow(), set(mentions or ())
    away = [(r["username"], r["lang_pref"]) for r in rows if not viewing(r["username"], thread["id"])
            and (r["username"] in ment or not (r["muted_until"] and r["muted_until"] > now))]
    if not away:
        return None
    who = _names(conn, [me]).get(me, me)
    key, link = _bell_key(thread["id"]), "/chat/t/%d" % thread["id"]
    for u, lang in away:
        lang = _lang(lang)
        # Never the message text or a file name: notifications is a shared table (admin reports,
        # alert channels), so the bell says only "New message" / "Shared PR-7 · Pending" / "Photo" / "File".
        if kind == "file":
            msg = _TEXT[{"image": "photo", "audio": "voice"}.get(ref_kind, "a_file")][lang]
        elif kind == "share":
            msg = preview(kind, "", ref_label, lang)
        else:
            msg = _TEXT["new_msg"][lang]
        # one row per thread: the old one goes, the new one sits on top. A mention has its own
        # row (key + ':m') that a later plain message does not replace; a newer mention replaces both.
        # push_claim set: the generic push dispatcher skips it (the chat push below covers it);
        # alerted=1: never mailed / webhooked to the ops alert channel
        mk = u in ment
        conn.execute("DELETE FROM notifications WHERE module='chat' AND target_user=? AND ext_key IN (?,?)",
                     (u, key, key + ":m" if mk else key))
        conn.execute("INSERT INTO notifications (severity, module, title, message, target_user, link, "
                     "created_at, ext_key, push_claim, alerted) VALUES (?,?,?,?,?,?,?,?,?,1)",
                     ("info", "chat", _TEXT["mention" if mk else "bell_title"][lang] % who,
                      msg, u, link, now, key + ":m" if mk else key, "chat"))
    return {"tid": thread["id"], "to": [u for u, _l in away], "sender": me,
            "mentioned": [u for u, _l in away if u in ment],
            "title": thread.get("title"), "kind": kind, "body": body, "ref_label": ref_label,
            "ref_kind": ref_kind}


def push_send(jobs):
    """Web Push each job to its recipients' devices. Own DB connection; best effort:
    never raises."""
    try:
        from app.services import push
        jobs = [j for j in jobs or [] if j]
        if not jobs or not push.available():
            return 0
        users = sorted({u for j in jobs for u in j["to"]})
        conn = get_db()
        try:
            subs = [dict(r) for r in conn.execute(
                "SELECT s.*, u.lang_pref FROM push_subscriptions s JOIN users u ON u.username=s.username "
                "WHERE u.is_active=1 AND s.username IN (%s)" % _ph(users), tuple(users)).fetchall()]
            if not subs:
                return 0
            names = _names(conn, [j["sender"] for j in jobs])
            keys = push.vapid_keys(conn)
            conn.commit()   # no read transaction held during the network sends
            results = []
            for j in jobs:
                who = names.get(j["sender"], j["sender"])
                for s in subs:
                    if s["username"] not in j["to"]:
                        continue
                    if s["username"] in j.get("mentioned", ()):
                        who_ = _TEXT["mention"][_lang(s.get("lang_pref"))] % who
                    else:
                        who_ = who
                    payload = {"title": who_ + (" · " + j["title"] if j["title"] else ""),
                               "body": preview(j["kind"], j["body"], j["ref_label"], s.get("lang_pref"), 100,
                                               j.get("ref_kind")),
                               "url": "/chat/t/%d" % j["tid"], "tag": "tc-chat-%d" % j["tid"], "kind": "chat"}
                    results.append((s["id"], push.deliver(s, payload, keys)))
            for sid, res in results:
                push._record(conn, sid, res)
            conn.commit()
            return len(results)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 — a push must never break a message
        log.warning("chat push failed: %s", type(exc).__name__)
        return 0


def push_async(jobs):
    jobs = [j for j in jobs or [] if j]
    if not jobs:
        return None
    t = threading.Thread(target=push_send, args=(jobs,), name="tc-chat-push", daemon=True)
    t.start()
    return t


# --------------------------------------------------------------------------
# inbox, unread, people, search
# --------------------------------------------------------------------------
_UNREAD = ("FROM chat_messages m JOIN chat_members cm ON cm.thread_id=m.thread_id AND cm.username=? "
           "WHERE cm.left_at IS NULL AND m.id>cm.last_read_id AND m.id>COALESCE(cm.from_id,0) "
           "AND m.sender<>? AND m.kind<>'system' "
           "AND m.deleted_at IS NULL")


def unread_total(conn, username):
    return conn.execute("SELECT COUNT(*) AS c " + _UNREAD, (username, username)).fetchone()["c"]


def inbox(conn, username, limit=100):
    """My threads, newest activity first: title, the other people, last message, unread."""
    from app.timefmt import local
    rows = [dict(r) for r in conn.execute(
        "SELECT t.*, cm.muted_until AS my_muted_until FROM chat_members cm JOIN chat_threads t ON t.id=cm.thread_id "
        "WHERE cm.username=? AND cm.left_at IS NULL "
        "ORDER BY COALESCE(t.last_msg_at, t.created_at) DESC, t.id DESC LIMIT %d" % int(limit),
        (username,)).fetchall()]
    if not rows:
        return []
    ids = [r["id"] for r in rows]
    mem = {}
    for m in conn.execute("SELECT thread_id, username FROM chat_members WHERE left_at IS NULL AND "
                          "thread_id IN (%s) ORDER BY id" % _ph(ids), tuple(ids)).fetchall():
        mem.setdefault(m["thread_id"], []).append(m["username"])
    unread = {r["thread_id"]: r["c"] for r in conn.execute(
        "SELECT m.thread_id, COUNT(*) AS c " + _UNREAD + " AND m.thread_id IN (%s) GROUP BY m.thread_id"
        % _ph(ids), (username, username, *ids)).fetchall()}
    lids = [r["last_msg_id"] for r in rows if r["last_msg_id"]]
    lasts = {m["id"]: dict(m) for m in conn.execute(
        "SELECT * FROM chat_messages WHERE id IN (%s)" % _ph(lids), tuple(lids)).fetchall()} if lids else {}
    names = _names(conn, [u for us in mem.values() for u in us] + [m["sender"] for m in lasts.values()])
    me_row = conn.execute("SELECT lang_pref FROM users WHERE username=?", (username,)).fetchone()
    lang = _lang(me_row["lang_pref"] if me_row else None)
    out = []
    for r in rows:
        others = [{"username": u, "name": names.get(u, u)} for u in mem.get(r["id"], []) if u != username]
        if r["kind"] == "group":
            title = r["title"] or ", ".join(o["name"] for o in others[:3]) + (
                " +%d" % (len(others) - 3) if len(others) > 3 else "")
        else:
            title = others[0]["name"] if others else names.get(username, username)
        last = lasts.get(r["last_msg_id"])
        if last:
            last = {"kind": last["kind"], "mine": last["sender"] == username,
                    "name": names.get(last["sender"], last["sender"]), "deleted": bool(last["deleted_at"]),
                    "text": preview(last["kind"], last["body"], last["ref_label"], lang, 90, last["ref_kind"]),
                    "extra": local_label(last["ref_label"], lang), "body": last["body"]}
        out.append({"id": r["id"], "kind": r["kind"], "title": title or "—", "others": others,
                    "created_by": r["created_by"], "last": last, "unread": unread.get(r["id"], 0),
                    "muted": muted_view(r["my_muted_until"]) is not None,
                    "at": local(r["last_msg_at"] or r["created_at"], 16, clt=False)})
    return out


def unread_threads(conn, username, limit=5):
    return [t for t in inbox(conn, username) if t["unread"]][:limit]


def people(conn, user, q, limit=10):
    q = "".join(c for c in str(q or "") if c not in "%_\\").strip().lower()[:60]
    if not q:
        return []
    like = "%" + q + "%"
    rows = conn.execute(
        "SELECT username, full_name FROM users WHERE is_active=1 AND username<>? AND "
        "(LOWER(username) LIKE ? OR LOWER(COALESCE(full_name,'')) LIKE ?) "
        "ORDER BY full_name, username LIMIT %d" % int(limit), (user["username"], like, like)).fetchall()
    return [{"username": r["username"], "name": r["full_name"] or r["username"]} for r in rows]


def search(conn, username, fuzzy):
    """Global search: my threads whose title or people match."""
    out = []
    for t in inbox(conn, username, 300):
        hay = " ".join([t["title"]] + [o["name"] + " " + o["username"] for o in t["others"]])
        if fuzzy(hay):
            out.append({"type": "chat", "name": t["title"], "sub": "Messages", "url": "/chat/t/%d" % t["id"]})
    return out[:8]


# --------------------------------------------------------------------------
# shares
# --------------------------------------------------------------------------
def record(conn, kind, rid):
    try:
        rid = int(rid)
        if kind == "pr":
            row = conn.execute("SELECT * FROM pr_requests WHERE id=?", (rid,)).fetchone()
        elif kind == "ticket":
            row = conn.execute("SELECT id, ticket_no, status FROM mnt_tickets WHERE id=?", (rid,)).fetchone()
        else:
            return None
    except (TypeError, ValueError):
        return None
    except Exception:   # a module's tables missing
        conn.rollback()
        return None
    return dict(row) if row else None


def can_open(user, kind, rec):
    """Would `user` get the record page? The same checks the page's route makes."""
    from app.security import system_scope, user_has_permission
    if not user or not rec or not user.get("is_active", 1):
        return False
    if system_scope(user) is not None:   # scope-locked roles reach neither blueprint
        return False
    try:
        if kind == "pr":     # approvals.detail: proc_view + the requester scope (can_view_pr)
            from app.approvals.services import can_view_pr
            return user_has_permission(user, "proc_view") and can_view_pr(user, rec)
        if kind == "ticket":  # maintenance.ticket_detail: maint_view; proc-only users bounce
            from app.proc_scope import is_procurement_only
            return user_has_permission(user, "maint_view") and not is_procurement_only(user)
    except Exception:  # noqa: BLE001 — unsure means no
        return False
    return False


def ref_label(kind, rec):
    """Number + status only: the people it reaches may not see the title or the money."""
    no = rec.get("pr_no") if kind == "pr" else rec.get("ticket_no")
    status = str(rec.get("status") or "").replace("_", " ").strip().capitalize()
    return (no or "#%s" % rec["id"]) + (" · " + status if status else "")


def share_targets(conn, user, kind, rid, to=None, threads=None):
    """(record, targets): each target {key, name, ok, blocked:[names who cannot open it]}."""
    me = user["username"]
    rec = record(conn, kind, rid)
    if not rec or not can_open(user, kind, rec):
        raise ChatError("not_found", 404)
    to = to if to is not None else []
    threads = threads if threads is not None else []
    if not isinstance(threads, list) or not all(isinstance(t, int) and not isinstance(t, bool) for t in threads):
        raise ChatError("invalid")
    names = _clean(conn, me, to, cap=SHARE_MAX, allow_empty=True)
    threads = list(dict.fromkeys(threads))
    if not names and not threads:
        raise ChatError("no_one")
    if len(names) + len(threads) > SHARE_MAX:
        raise ChatError("too_many", 409)
    tmem = {}
    for tid in threads:
        thread_for_member(conn, tid, me)          # 404 unless I am in it
        tmem[tid] = [u for u in member_names(conn, tid) if u != me]
    rows = _active_rows(conn, names + [u for us in tmem.values() for u in us])
    disp = _names(conn, list(rows) + names)
    out = []
    for u in names:
        ok = can_open(rows.get(u), kind, rec)
        out.append({"key": "u:" + u, "username": u, "name": disp.get(u, u), "ok": ok,
                    "blocked": [] if ok else [disp.get(u, u)]})
    titles = {t["id"]: t["title"] for t in inbox(conn, me, 300)}
    for tid in threads:
        blocked = [disp.get(u, u) for u in tmem[tid] if not can_open(rows.get(u), kind, rec)]
        out.append({"key": "t:%d" % tid, "thread_id": tid, "name": titles.get(tid, "#%d" % tid),
                    "ok": not blocked, "blocked": blocked})
    return rec, out


def share(conn, user, kind, rid, to=None, threads=None, note=None, force=False):
    """Post a share card to each target (a direct chat per person, or the picked chat).
    Targets with someone who cannot open the record are skipped unless `force`.
    Returns ({'sent': [names], 'skipped': [names]}, [push jobs])."""
    me = user["username"]
    rec, targets = share_targets(conn, user, kind, rid, to, threads)
    note = _text(note, MAX_NOTE, required=False)
    go = [t for t in targets if t["ok"] or force]
    _rate(conn, me, max(1, len(go)))
    label = ref_label(kind, rec)
    # Resolve (or create) every thread BEFORE posting: direct() commits / rolls back on
    # its own, which must never touch share cards already written in this transaction.
    picked = {}
    for t in go:
        th = direct(conn, me, t["username"]) if "username" in t else get_thread(conn, t["thread_id"])
        picked.setdefault(th["id"], (th, t))   # a person and their direct chat both picked: once
    jobs, sent = [], []
    for tid in sorted(picked):                 # one lock order: two shares cannot deadlock
        th, t = picked[tid]
        _post(conn, th["id"], me, "share", note, (kind, rec["id"], label))
        jobs.append(_notify(conn, th, me, "share", note, label))
        sent.append(t["name"])
    conn.commit()
    return {"sent": sent, "skipped": [t["name"] for t in targets if t not in go]}, jobs
