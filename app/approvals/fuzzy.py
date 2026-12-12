"""
TC Platform — spelling-tolerant item matching (owner 2026-12-12: "make the
suggestions match the items even when the writing is different").

The same thing gets typed many ways: "A4 Paper" / "paper a4" / "papers  A-4",
"أكياس" / "اكياس", "مكنة" / "مكنه", "scisors" / "scissors". fold() makes the
spelling-only differences vanish (case, spaces, punctuation, word order,
Arabic/Persian/Turkish letter forms and diacritics, Arabic digits, plurals,
the Arabic "ال").

SIZES ARE NEVER FUZZY. A number is one token with its x / . / "/" kept
("60x40x40", "5.5", "1/2"), and the numbers of two texts must be the same
list in the same order: "A4" is not "A3", "10mm" is not "100mm", "M8x20" is
not "M20x8", "5.5 mm" is not "5 mm".

Two strengths:
    same(a, b)   "this IS that item" — history, the requested-before hint,
                 Request-again grouping. Only typing slips are forgiven: a
                 missing/doubled letter inside the word, or two swapped
                 neighbours, in words of 5+ letters (scisors, cotton/coton).
                 No letter substitution: elastic/plastic, spring/string,
                 motor/rotor, table/tablet stay different.
    hits(q, t)   type-ahead suggestion; the user picks, so one substituted
                 letter is also allowed (same first letter, 5+ letters).
"""
import re
import time
import unicodedata

_MAP = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ة": "ه", "ى": "ي",
                      "ؤ": "و", "ئ": "ي", "ـ": None, "ک": "ك", "ی": "ي", "ı": "i",
                      "×": "x", "*": "x",
                      **{chr(0x0660 + i): str(i) for i in range(10)},
                      **{chr(0x06F0 + i): str(i) for i in range(10)}})
_DIGIT_X = re.compile(r"(?<=\d)\s*x\s*(?=\d)")                  # "60 x 40" -> "60x40"
_TOK = re.compile(r"\d+(?:[.,/x]\d+)*|[^\W\d_]+")               # a whole size, or a word


def fold(s):
    """Normalised text: tokens joined by single spaces, sizes kept whole."""
    s = unicodedata.normalize("NFKD", str(s or "").lower().translate(_MAP))
    s = _DIGIT_X.sub("x", "".join(c for c in s if not unicodedata.combining(c)))
    return " ".join(t.replace(",", ".") for t in _TOK.findall(s))


def _stem(t):
    if t[0].isdigit():
        return t
    if len(t) > 4 and t.startswith("ال"):
        return t[2:]
    if t.isascii() and len(t) > 3:
        if t.endswith("ies") and len(t) > 4:
            return t[:-3] + "y"
        if t.endswith("es") and t[-3] in "sxz" or t.endswith(("ches", "shes")):
            return t[:-2]
        if t.endswith("s") and not t.endswith("ss"):
            return t[:-1]
    return t


def tokens(s):
    return [_stem(t) for t in fold(s).split()]


def sig(s):
    """(word set, numbers in order) — what same() compares."""
    tk = tokens(s)
    return frozenset(t for t in tk if not t[0].isdigit()), tuple(t for t in tk if t[0].isdigit())


def key(s):
    """Order-free spelling key: equal keys are the same text written differently."""
    w, n = sig(s)
    return " ".join(sorted(w)) + "|" + " ".join(n)


def _slip(a, b):
    """b is a with one typing slip: an inner letter dropped/doubled, or two
    neighbours swapped. First and last letters stay put; 5+ letters."""
    if a == b:
        return True
    if min(len(a), len(b)) < 5 or a[0] != b[0] or a[-1] != b[-1]:
        return False
    if len(a) == len(b):
        d = [i for i in range(len(a)) if a[i] != b[i]]
        return len(d) == 2 and d[1] == d[0] + 1 and a[d[0]] == b[d[1]] and a[d[1]] == b[d[0]]
    lo, hi = (a, b) if len(a) < len(b) else (b, a)
    if len(hi) - len(lo) != 1:
        return False
    return any(hi[:i] + hi[i + 1:] == lo for i in range(1, len(hi) - 1))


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


def _near(a, b):
    """Type-ahead typo: letters only, 5+ letters, same first letter, 1 edit (2 from 8)."""
    if a[0] != b[0] or a[0].isdigit() or min(len(a), len(b)) < 5:
        return False
    cap = 1 if min(len(a), len(b)) < 8 else 2
    return _lev(a, b, cap) <= cap


def same_sig(sa, sb):
    (wa, na), (wb, nb) = sa, sb
    if na != nb or not (wa or na) or not (wb or nb):
        return False
    if wa == wb:
        return True
    return (all(x in wb or any(_slip(x, y) for y in wb) for x in wa)
            and all(y in wa or any(_slip(y, x) for x in wa) for y in wb))


def same(a, b):
    """Same item, any spelling (see the module note for what is forgiven)."""
    return same_sig(sig(a), sig(b))


def _word_score(w, t, last):
    if w == t:
        return 3
    if t.startswith(w) and (last or not w[0].isdigit()):   # a finished size must be whole
        return 2
    if not w[0].isdigit() and (_near(w, t) or (last and len(w) >= 5 and _near(w, t[:len(w)]))):
        return 1
    return 0


def hits(q, text, qt=None):
    """Type-ahead score of `text` for query `q` (0 = no): every query word
    must be, start, or nearly be a word of the text."""
    qt = qt if qt is not None else tokens(q)
    tt = tokens(text)
    if not qt or not tt:
        return 0
    score = 0
    for i, w in enumerate(qt):
        best = max(_word_score(w, t, i == len(qt) - 1) for t in tt)
        if not best:
            return 0
        score += best
    return score


# --------------------------------------------------------------------------
# Per-process copies of the tables the fallback scans, so a keystroke does not
# drag 19k names across the ocean or re-tokenise them. Reloaded when the
# table's signature (row count, max id, ...) changes, and at least every 10 min.
# --------------------------------------------------------------------------
_CACHE = {}
_TTL = 600


def _sig_values(row):
    if row is None:
        return ()
    return tuple(row.values()) if hasattr(row, "values") else tuple(row)   # PG rows are dicts


def cached(conn, name, sql, sig_sql, build):
    try:
        from config import Config
        db = str(getattr(Config, "DATABASE_URL", "") or getattr(Config, "DB_PATH", "") or "")
    except Exception:
        db = ""
    s = (db, _sig_values(conn.execute(sig_sql).fetchone()))
    hit = _CACHE.get(name)
    if hit and hit["sig"] == s and time.time() - hit["at"] < _TTL:
        return hit["data"]
    data = build([dict(r) for r in conn.execute(sql).fetchall()])
    _CACHE[name] = {"sig": s, "at": time.time(), "data": data}
    return data


def index(rows, field="name"):
    """Rows plus a word -> row positions map over code + name, for search()."""
    vocab = {}
    for i, r in enumerate(rows):
        for t in set(tokens("%s %s" % (r.get("code") or "", r.get(field) or ""))):
            vocab.setdefault(t, []).append(i)
    return {"rows": rows, "vocab": vocab, "field": field}


def search(ix, q, limit=20, skip=()):
    """Rows of an index() that answer q, best score first, ids in `skip` left out."""
    qt = tokens(q)
    if not qt:
        return []
    total = None
    for n, w in enumerate(qt):
        last, got = n == len(qt) - 1, {}
        for t, rows in ix["vocab"].items():
            s = _word_score(w, t, last)
            if s:
                for i in rows:
                    if got.get(i, 0) < s:
                        got[i] = s
        total = got if total is None else {i: total[i] + s for i, s in got.items() if i in total}
        if not total:
            return []
    rows, f = ix["rows"], ix["field"]
    order = sorted((i for i in total if rows[i]["id"] not in skip),
                   key=lambda i: (-total[i], rows[i].get(f) or ""))
    return [rows[i] for i in order[:limit]]


def text_index(rows):
    """[(text, sig)] for history(): distinct line texts, tokenised once."""
    return [(r["t"], sig(r["t"])) for r in rows if r.get("t")]


if __name__ == "__main__":          # self-check: python -m app.approvals.fuzzy
    yes = [("A4 Paper", "paper  a-4"), ("ورق A4", "الورق a4"), ("أكياس بلاستيك", "اكياس بلاستك"),
           ("مكنة خياطة", "مكنه خياطه"), ("Scissors", "scisors"), ("10mm needle", "needles 10 mm"),
           ("boxes", "box"), ("batteries", "battery"), ("ışık", "isik"), ("کیس", "كيس"),
           ("carton 60 x 40", "Carton 60x40"), ("cotton thread", "coton thread"), ("thread", "thraed")]
    no = [("A4 paper", "A3 paper"), ("10mm needle", "12mm needle"), ("needle", "needle holder"),
          ("bolt M8", "belt M8"), ("carton 60x40x40", "carton 60x60x40"), ("carton 40x40", "carton 40x40x40"),
          ("pipe 1 1/2 inch", "pipe 1/2 inch"), ("needle 0.5mm", "needle 5.0mm"), ("bolt M8x20", "bolt M20x8"),
          ("thread 40/2", "thread 2/40"), ("drill bit 5.5 mm", "drill bit 5 mm"), ("cable 2x2.5mm", "cable 2x5mm"),
          ("elastic band", "plastic band"), ("spring", "string"), ("motor belt", "rotor belt"),
          ("switch", "stitch"), ("cable 5m", "table 5m"), ("drill", "grill"), ("table", "tablet")]
    for a, b in yes:
        assert same(a, b), (a, b)
    for a, b in no:
        assert not same(a, b), (a, b)
    assert hits("scis", "Scissors 8 inch") and hits("sciso", "Scissors") and hits("inch sciss", "Scissors 8 inch")
    assert hits("scisors", "Scissors") and hits("اكياس", "أكياس بلاستيك") and not hits("a3", "A4 paper")
    assert not hits("10mm needle", "100mm needle") and not hits("size 10 gloves", "gloves size 100")
    assert hits("needle 10", "needle 100") and not hits("glue", "blue paint") and not hits("bolt", "belt")
    ix = index([{"id": 1, "code": "PPR-A4", "name": "Copy Paper A4"}, {"id": 2, "code": "SC-1", "name": "Scissors"}])
    assert [r["id"] for r in search(ix, "a4 paper")] == [1] and [r["id"] for r in search(ix, "scisors")] == [2]
    print("fuzzy: OK")
