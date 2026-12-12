"""
TC Platform — spelling-tolerant item matching (owner 2026-12-12: "make the
suggestions match the items even when the writing is different").

The same thing gets typed many ways: "A4 Paper" / "paper a4" / "papers  A-4",
"أكياس" / "اكياس", "مكنة" / "مكنه", "scisors" / "scissors". fold() makes the
spelling-only differences vanish (case, spaces, punctuation, word order,
Arabic letter forms and diacritics, Arabic digits, a plural s, the Arabic "ال").
On top of that one small typo per word is forgiven (two in a long word).

Numbers are never fuzzy: "A4" is not "A3" and "10mm" is not "12mm"; a
different size is a different item.

    same(a, b)        -> two line texts are the same item     (history / hints)
    hits(q, text)     -> a score when `text` answers a typed query, else 0
    search(rows, q)   -> the rows whose name answers q, best first
"""
import re
import time
import unicodedata

_AR = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ة": "ه", "ى": "ي",
                     "ؤ": "و", "ئ": "ي", "ـ": None,
                     **{chr(0x0660 + i): str(i) for i in range(10)},
                     **{chr(0x06F0 + i): str(i) for i in range(10)}})
_SPLIT = re.compile(r"(?<=\d)(?=[^\W\d_])|(?<=[^\W\d_])(?=\d)")   # 10mm -> 10 mm, a4 -> a 4
_NONWORD = re.compile(r"[\W_]+")


def fold(s):
    """Lower-case, Arabic letter forms unified, accents/diacritics and
    punctuation dropped, letters and digits split apart."""
    s = unicodedata.normalize("NFKD", str(s or "").lower().translate(_AR))
    s = "".join(c for c in s if not unicodedata.combining(c))
    return " ".join(_SPLIT.sub(" ", _NONWORD.sub(" ", s)).split())


def _stem(t):
    if t.isdigit():
        return t
    if len(t) > 4 and t.startswith("ال"):
        t = t[2:]
    if len(t) > 3 and t.endswith("s") and not t.endswith("ss") and t.isascii():
        t = t[:-1]
    return t


def tokens(s):
    return [_stem(t) for t in fold(s).split()]


def key(s):
    """Order-free spelling key: equal keys are the same text written differently."""
    return " ".join(sorted(set(tokens(s))))


def _lev(a, b, cap):
    """Edit distance, given up past `cap` (returns cap + 1)."""
    if abs(len(a) - len(b)) > cap:
        return cap + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        if min(cur) > cap:
            return cap + 1
        prev = cur
    return prev[-1]


def _slack(t):
    return 0 if len(t) < 4 or any(c.isdigit() for c in t) else (1 if len(t) < 8 else 2)


def tok_eq(a, b):
    if a == b:
        return True
    cap = min(_slack(a), _slack(b))
    return bool(cap) and _lev(a, b, cap) <= cap


def same(a, b):
    """Every word of each text has a partner in the other: same item, any spelling."""
    ta, tb = set(tokens(a)), set(tokens(b))
    if not ta or not tb:
        return False
    if ta == tb:
        return True
    return (all(any(tok_eq(x, y) for y in tb) for x in ta)
            and all(any(tok_eq(y, x) for x in ta) for y in tb))


def hits(q, text, qt=None):
    """Type-ahead score of `text` for query `q` (0 = no). Every query word must
    start a word of the text, or be it with a typo. Exact words score higher."""
    qt = qt if qt is not None else tokens(q)
    tt = tokens(text)
    if not qt or not tt:
        return 0
    score = 0
    for i, w in enumerate(qt):
        last = i == len(qt) - 1          # the word still being typed may be partial
        if w in tt:
            score += 3
        elif any(t.startswith(w) for t in tt if len(w) >= 2 or last):
            score += 2
        elif any(tok_eq(w, t) or (last and len(w) >= 4 and tok_eq(w, t[:len(w)])) for t in tt):
            score += 1
        else:
            return 0
    return score


def search(rows, q, field="name", limit=20, skip=()):
    """Rows whose `field` (or code) answers q, best score first, ids in `skip` left out."""
    qt = tokens(q)
    if not qt:
        return []
    found = []
    for r in rows:
        if r["id"] in skip:
            continue
        s = hits(q, "%s %s" % (r.get("code") or "", r.get(field) or ""), qt)
        if s:
            found.append((-s, r.get(field) or "", r))
    found.sort(key=lambda x: (x[0], x[1]))
    return [r for _, _, r in found[:limit]]


# A small per-process copy of a catalogue table for the typo fallback, so a
# keystroke does not drag 19k names across the ocean. Reloaded when the table's
# row count / max id changes, and at least every 10 minutes.
_CACHE = {}
_TTL = 600


def cached_rows(conn, name, sql, sig_sql):
    try:
        from config import Config
        db = str(getattr(Config, "DATABASE_URL", "") or getattr(Config, "DB_PATH", "") or "")
    except Exception:
        db = ""
    sig = (db, tuple(conn.execute(sig_sql).fetchone() or ()))
    hit = _CACHE.get(name)
    if hit and hit["sig"] == sig and time.time() - hit["at"] < _TTL:
        return hit["rows"]
    rows = [dict(r) for r in conn.execute(sql).fetchall()]
    _CACHE[name] = {"sig": sig, "at": time.time(), "rows": rows}
    return rows


if __name__ == "__main__":          # self-check: python -m app.approvals.fuzzy
    assert same("A4 Paper", "paper  a-4") and same("ورق A4", "الورق a4")
    assert same("أكياس بلاستيك", "اكياس بلاستك") and same("مكنة خياطة", "مكنه خياطه")
    assert same("Scissors", "scisors") and same("10mm needle", "needles 10 mm")
    assert not same("A4 paper", "A3 paper") and not same("10mm needle", "12mm needle")
    assert not same("needle", "needle holder")
    assert hits("scis", "Scissors 8 inch") and hits("sciso", "Scissors") and hits("inch sciss", "Scissors 8 inch")
    assert hits("اكياس", "أكياس بلاستيك") and not hits("a3", "A4 paper")
    print("fuzzy: OK")
