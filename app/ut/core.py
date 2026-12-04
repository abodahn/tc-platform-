"""Translation cache + the |ut filter. See app/ut/__init__.py."""
import hashlib
import json
import queue
import re
import threading
from datetime import datetime, timezone

from markupsafe import Markup, escape

LANGS = {"en": "English", "ar": "Arabic", "tr": "Turkish"}
MAX_TEXT = 2000        # longer texts stay in their original language
MAX_BATCH = 40
MAX_CHARS = 16000

SCHEMA = """
CREATE TABLE IF NOT EXISTS ut_cache (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    src_hash    TEXT NOT NULL,
    lang        TEXT NOT NULL,
    text        TEXT NOT NULL,
    created_at  TEXT,
    UNIQUE (src_hash, lang)
);
"""

_AR = re.compile(r"[؀-ۿ]")
_LETTER = re.compile(r"[^\W\d_]", re.UNICODE)
_TR_ONLY = re.compile(r"[ğĞışŞİ]")
_CODE = re.compile(r"\S*\d\S*")      # PR-2026-000062, 12kg, M8: not words


def ensure_schema(conn):
    conn.executescript(SCHEMA)
    conn.commit()


def _hash(text):
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()[:40]


def needs(text, lang):
    """False when there is nothing to translate into `lang` (no letters, too long,
    or plainly already that language). English vs Turkish without Turkish-only
    letters is ambiguous: the model gets it and returns it unchanged if same."""
    t = (text or "").strip()
    if not t or len(t) > MAX_TEXT or lang not in LANGS:
        return False
    letters = len(_LETTER.findall(_CODE.sub(" ", t)))
    if not letters:
        return False
    ar = len(_AR.findall(t)) / letters
    if lang == "ar":
        return ar < 0.5
    if ar >= 0.2:
        return True
    if lang == "tr":
        return not _TR_ONLY.search(t)
    return True


def cached(conn, texts, lang):
    """{text: translation} for the texts already in the cache."""
    keys = {_hash(t): t for t in texts}
    if not keys:
        return {}
    out = {}
    hs = list(keys)
    for i in range(0, len(hs), 200):
        part = hs[i:i + 200]
        rows = conn.execute(
            "SELECT src_hash, text FROM ut_cache WHERE lang=? AND src_hash IN (%s)"
            % ",".join("?" * len(part)), [lang] + part).fetchall()
        for r in rows:
            out[keys[r["src_hash"]]] = r["text"]
    return out


def _store(conn, pairs, lang):
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    for src, dst in pairs:
        conn.execute("INSERT OR IGNORE INTO ut_cache (src_hash, lang, text, created_at) "
                     "VALUES (?,?,?,?)", (_hash(src), lang, dst, now))
    conn.commit()


_PROMPT = (
    "You translate short workplace texts from a garment factory (T&C Garments, Egypt) "
    "into {lang}. The input is a JSON array of strings (Arabic, often Egyptian dialect; "
    "English; or Turkish). Return ONLY a JSON array of the same length and order, each "
    "item the {lang} translation of the matching input. Keep numbers, dates, money, "
    "document numbers (e.g. PR-2026-000062), people's names, brands, units and item "
    "codes exactly as written. Keep line breaks. If an item is already {lang}, return "
    "it unchanged. Natural, plain workplace wording; no explanations, no notes.")


def _model_translate(texts, lang):
    """One model call for the whole batch -> list (same length) or None."""
    from app.services import garamento
    if not garamento.is_enabled():
        return None
    total = sum(len(t) for t in texts)
    from config import Config
    raw = garamento._complete(
        [{"role": "system", "content": _PROMPT.format(lang=LANGS[lang])},
         {"role": "user", "content": json.dumps(texts, ensure_ascii=False)}],
        model=Config.OPENROUTER_MODEL_TRANSLATE or None,
        temperature=0, max_tokens=min(6000, 300 + total * 2), timeout=30)
    a, b = raw.find("["), raw.rfind("]")
    if a < 0 or b <= a:
        return None
    got = json.loads(raw[a:b + 1])
    if not isinstance(got, list) or len(got) != len(texts):
        return None
    return [g if isinstance(g, str) and g.strip() else None for g in got]


def translate_many(conn, texts, lang, translator=None):
    """Translations for `texts` into `lang` (None = leave as is), cache first,
    then ONE model call for whatever is missing; new results are cached."""
    out = [None] * len(texts)
    want = {t for t in texts if needs(t, lang)}
    have = cached(conn, want, lang)
    missing = [t for t in sorted(want) if t not in have]
    if missing:
        try:
            got = (translator or _model_translate)(missing, lang)
        except Exception:
            got = None
        if got:
            fresh = [(s, d) for s, d in zip(missing, got) if d]
            _store(conn, fresh, lang)
            have.update(fresh)
    for i, t in enumerate(texts):
        d = have.get(t)
        if d is not None and d.strip() != (t or "").strip():
            out[i] = d
    return out


# ---- translate at WRITE time, so the reader never waits -------------------
# Every typed text seen (a page rendering it, a chat message being sent) is queued
# once per process and translated into the other languages in the background.
# The reader then gets it straight from the cache, already in the page.
SYNC = False                     # tests: warm inline
_Q = queue.Queue(maxsize=2000)   # full -> drop: the reader's page still translates it
_SEEN = {}                       # hash -> 1, insertion-ordered, capped
_LOCK = threading.Lock()
_WORKER = [None]


def _prewarm_on():
    """Live site only (or TC_UT_PREWARM=1): tests and local runs never spend model calls."""
    import os
    from config import Config
    return os.getenv("TC_UT_PREWARM", "1" if Config.IS_PRODUCTION else "0") == "1"


def prewarm(text):
    if not (SYNC or _prewarm_on()):
        return
    t = (text or "").strip()
    if not t or len(t) > MAX_TEXT or not any(needs(t, l) for l in LANGS):
        return
    h = _hash(t)
    with _LOCK:
        if h in _SEEN:
            return
        _SEEN[h] = 1
        if len(_SEEN) > 20000:
            _SEEN.pop(next(iter(_SEEN)))
    if SYNC:
        _warm([t])
        return
    try:
        _Q.put_nowait(t)
    except queue.Full:
        return
    with _LOCK:
        if not (_WORKER[0] and _WORKER[0].is_alive()):
            _WORKER[0] = threading.Thread(target=_run, name="tc-ut-prewarm", daemon=True)
            _WORKER[0].start()


def _run():
    while True:
        batch = [_Q.get()]
        try:
            while len(batch) < MAX_BATCH:          # gather what arrives together
                batch.append(_Q.get(timeout=0.2))
        except queue.Empty:
            pass
        try:
            _warm(batch)
        except Exception:
            pass


def _warm(texts):
    """Both other languages at once (parallel calls): ~1 model round trip."""
    def one(lang):
        todo = [t for t in texts if needs(t, lang)]
        if not todo:
            return
        from app.db import get_db
        conn = get_db()
        try:
            translate_many(conn, todo, lang)
        finally:
            conn.close()
    if SYNC:
        for l in LANGS:
            one(l)
        return
    ts = [threading.Thread(target=one, args=(l,), daemon=True) for l in LANGS]
    for t in ts:
        t.start()
    for t in ts:
        t.join(60)


def ut_filter(value):
    """{{ text|ut }} -> the text in a marked span. A cached translation into the
    reader's language is rendered directly (original kept for the toggle)."""
    if value is None:
        return ""
    text = str(value)
    if not text.strip():
        return escape(text)
    prewarm(text)
    lang = _reader_lang()
    if lang and needs(text, lang):
        d = _page_cache(text, lang)
        if d is not None and d.strip() != text.strip():
            return Markup('<span class="ut is-tx" dir="auto" data-ut="1" data-ut-orig="%s">%s</span>'
                          % (escape(text), escape(d)))
    return Markup('<span class="ut" dir="auto" data-ut="1">%s</span>' % escape(text))


def _reader_lang():
    try:
        from app.auth import current_user
        u = current_user()
        return (u or {}).get("lang_pref") if u else None
    except Exception:
        return None


def _page_cache(text, lang):
    """One indexed lookup per distinct text per request (memoised on g)."""
    from flask import g
    memo = g.setdefault("_ut_memo", {})
    key = (lang, text)
    if key not in memo:
        from app.db import get_db
        try:
            conn = get_db()
            try:
                memo[key] = cached(conn, [text], lang).get(text)
            finally:
                conn.close()
        except Exception:
            memo[key] = None
    return memo[key]
