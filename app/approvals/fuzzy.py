"""
TC Platform — spelling-tolerant item matching (owner 2026-12-12: "make the
suggestions match the items even when the writing is different").

The same thing gets typed many ways: "A4 Paper" / "paper a4" / "papers  A-4",
"أكياس" / "اكياس", "مكنة" / "مكنه", "scisors" / "scissors". fold() makes the
spelling-only differences vanish (case, spaces, punctuation, Arabic/Persian/
Turkish letter forms and diacritics, Arabic digits, plurals, the Arabic "ال").
Word order is NOT a spelling difference for same() ("label printer" is not
"printer labels"); only a single size at one end may move ("A4 paper"). The
type-ahead (hits) does accept words in any order, as a suggestion to pick from.

SIZES ARE NEVER FUZZY. A size is one token: the number with whatever is glued
to it and its unit ("m8", "a4", "60x40x40", ".5mm", "10mm" from "10 mm",
"1/2"), and the sizes of two texts must be the same list in the same order:
"A4" is not "A3", "10mm" is not "100mm", "M8 L20" is not "L8 M20", ".5mm" is
not "5mm".

Two strengths:
    same(a, b)   "this IS that item" — history, the requested-before hint,
                 Request-again grouping. Only typing slips are forgiven, in
                 words of 5+ letters: a doubled letter typed once or twice
                 (scisors, coton), a vowel left out inside the word
                 (بلاستك, machne), or two swapped neighbours (thraed). Never
                 when both spellings are real words of the catalogue
                 (taping / tapping), and never a different letter
                 (elastic / plastic, spring / string, table / tablet).
    hits(q, t)   type-ahead suggestion; the user picks, so one changed letter
                 is also allowed (same first letter, 5+ letters).
"""
import re
import threading
import time
import unicodedata

from app.approvals.qtyflag import _norm

_MAP = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ة": "ه", "ى": "ي",
                      "ؤ": "و", "ئ": "ي", "ـ": None, "ک": "ك", "ی": "ي", "ı": "i",
                      "×": "x", "*": "x", "٫": ".", "٬": "",
                      **{chr(0x0660 + i): str(i) for i in range(10)},
                      **{chr(0x06F0 + i): str(i) for i in range(10)}})
_UNITS = ("mm|cm|m|mtr|meter|metre|km|inch|in|ft|yd|yard|kg|g|gm|gr|gram|gsm|mg|ml|l|lt|ltr|"
          "litre|liter|oz|lb|a|amp|v|volt|w|watt|kw|hp|kva|mah|ah|bar|psi|rpm|mic|micron|"
          "denier|tex|ne|nm|pcs")
_JOIN = [
    (re.compile(r"(?<=\d)\s*x\s*(?=[.,]?\d)"), "x"),                         # 60 x 40 -> 60x40
    (re.compile(r"(?<=\d)\s+(%s)\b" % _UNITS), r"\1"),                        # 10 mm   -> 10mm
    (re.compile(r"(?<![^\W_])([^\W\d_])[-\s](?=\d)"), r"\1"),                 # A-4     -> a4 (not "3M 1")
    (re.compile(r"(?<=\d)[-\s]+(?=\d+/\d)"), "+"),                               # 1 1/2   -> 1+1/2
]
# a size: optional leading decimal point, letters/digits with at least one digit,
# continuing through . , / only when a digit follows; otherwise a plain word
_TOK = re.compile(r"(?:[.,](?=\d))?[^\W_]*\d(?:[^\W_]|[.,/+](?=\d))*|[^\W\d_]+")


_FRAC = {"½": "1/2", "¼": "1/4", "¾": "3/4", "⅓": "1/3", "⅔": "2/3", "⅛": "1/8", "⅜": "3/8",
         "⅝": "5/8", "⅞": "7/8"}
_FRAC_RX = re.compile(r"(\d)?\s*([%s])" % "".join(_FRAC))                 # 1½ -> 1+1/2, ½ -> 1/2


def fold(s):
    """Normalised text: tokens joined by single spaces, sizes kept whole."""
    s = _FRAC_RX.sub(lambda m: (m.group(1) + "+" if m.group(1) else " ") + _FRAC[m.group(2)], str(s or ""))
    s = unicodedata.normalize("NFKD", s.lower().translate(_MAP)).replace("\u2044", "/")
    s = "".join(c for c in s if not unicodedata.combining(c))
    for rx, rep in _JOIN:
        s = rx.sub(rep, s)
    return " ".join(t.replace(",", ".") for t in _TOK.findall(s))


def _is_size(t):
    return any(c.isdigit() for c in t)


def _stem(t):
    if _is_size(t):
        return t
    if len(t) > 4 and t.startswith("ال"):
        return t[2:]
    if t.isascii() and len(t) > 3:
        if t.endswith("ies") and len(t) > 4:
            return t[:-3] + "y"
        if t.endswith(("sses", "xes", "zzes", "ches", "shes")):
            return t[:-2]
        if t.endswith("s") and not t.endswith("ss"):
            return t[:-1]
    return t


def tokens(s):
    return [_stem(t) for t in fold(s).split()]


def sig(s):
    """(word set, sizes in order, all tokens in order) — what same() compares."""
    tk = tokens(s)
    return frozenset(t for t in tk if not _is_size(t)), tuple(t for t in tk if _is_size(t)), tuple(tk)


def _shape(sig_):
    """How a sized text may be re-ordered: a single size at either end belongs to
    the whole item, so it may sit at the other end ("A4 paper" / "paper A4");
    anything else keeps its exact order, because a size in the middle, or two
    sizes, belong to particular words ("cotton 60% polyester 40%")."""
    words, sizes, seq = sig_
    if len(sizes) == 1 and len(seq) > 1 and (seq[0] == sizes[0] or seq[-1] == sizes[0]):
        return "end", sizes[0], tuple(t for t in seq if t != sizes[0])
    return "seq", None, seq


def key(s):
    """Exact spelling key: equal keys are the same text written differently
    (the same rule as same(), without the typing slips)."""
    sg = sig(s)
    if not sg[2]:
        return ""                     # no letters or digits: no key (callers fall back to plain text)
    kind, size, rest = _shape(sg)
    return kind + ":" + (size or "") + "|" + " ".join(rest)


_VOWELS = "aeiouاوي"


def _slip(a, b, known=()):
    """b is a with one typing slip (see the module note)."""
    if a == b:
        return True
    if min(len(a), len(b)) < 5 or a[0] != b[0] or a[-1] != b[-1] or (a in known and b in known):
        return False
    if len(a) == len(b):
        d = [i for i in range(len(a)) if a[i] != b[i]]
        return len(d) == 2 and d[1] == d[0] + 1 and a[d[0]] == b[d[1]] and a[d[1]] == b[d[0]]
    lo, hi = (a, b) if len(a) < len(b) else (b, a)
    if len(hi) - len(lo) != 1:
        return False
    # the extra letter is a doubled one (scissors/scisors) or a vowel left out
    # inside the word (بلاستيك/بلاستك, machine/machne)
    return any(hi[:i] + hi[i + 1:] == lo and (hi[i] == hi[i - 1] or hi[i] == hi[i + 1] or hi[i] in _VOWELS)
               for i in range(1, len(hi) - 1))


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
    if a[0] != b[0] or _is_size(a) or _is_size(b) or min(len(a), len(b)) < 5:
        return False
    cap = 1 if min(len(a), len(b)) < 8 else 2
    return _lev(a, b, cap) <= cap


def _set_eq(wa, wb, known):
    if wa == wb:
        return True
    return (all(x in wb or any(_slip(x, y, known) for y in wb) for x in wa)
            and all(y in wa or any(_slip(y, x, known) for x in wa) for y in wb))


def _tok_eq(a, b, known):
    if _is_size(a) or _is_size(b):
        return a == b
    return _slip(a, b, known)


def same_sig(sa, sb, known=()):
    """Same words in the same order (word order can make another item: "label
    printer" / "printer labels"); only a single size at one end may move."""
    (wa, na, qa), (wb, nb, qb) = sa, sb
    if na != nb or not qa or not qb:
        return False
    (ka, za, ra), (kb, zb, rb) = _shape(sa), _shape(sb)
    if ka != kb or za != zb or len(ra) != len(rb):
        return False
    return all(_tok_eq(x, y, known) for x, y in zip(ra, rb))


def same(a, b, known=()):
    """Same item, any spelling. Texts with no letters or digits fall back to
    plain equality. `known`: catalogue words (catalogue_words())."""
    sa, sb = sig(a), sig(b)
    if not sa[2] or not sb[2]:
        return bool(_norm(a)) and _norm(a) == _norm(b)
    return same_sig(sa, sb, known)


def _word_score(w, t, last):
    """How well query word w answers text word t: 3 equal, 2 prefix, 1 near, 0 no."""
    if w == t:
        return 3
    if _is_size(w):           # a size must be whole; only the word still being typed may be partial
        return 2 if last and t.startswith(w) else 0
    if _is_size(t):           # a word still being typed may be the start of a size ("paper a" -> a4)
        return 2 if last and t.startswith(w) else 0
    if t.startswith(w) and (last or len(w) >= 3):
        return 2
    if _near(w, t) or (last and len(w) >= 5 and _near(w, t[:len(w)])):
        return 1
    return 0


def _in_order(qt, tt):
    """Query tokens found left to right in the text (each one after the last)."""
    j = 0
    for n, w in enumerate(qt):
        last = n == len(qt) - 1
        while j < len(tt) and not _word_score(w, tt[j], last):
            j += 1
        if j == len(tt):
            return False
        j += 1
    return True


def _run(qt, tt):
    """Query tokens found as one unbroken run of the text, in order."""
    n = len(qt)
    return any(all(_word_score(qt[k], tt[i + k], k == n - 1) for k in range(n))
               for i in range(len(tt) - n + 1))


def fits(q, text):
    """A type-ahead suggestion that keeps every size with its own label:
    hits(), and when either side has a size that belongs to a particular word
    (in the middle, or two sizes) the typed words must be one unbroken run of
    the name — "cotton 40%" does not fit "Cotton 60% Polyester 40%"."""
    q = str(q or "")[:MAX_CHARS]
    qt = tokens(q)
    if not hits(q, text, qt):
        return False
    tt = tokens(text)
    q_sizes = [i for i, t in enumerate(qt) if _is_size(t)]
    if not q_sizes:
        return True
    t_sig = sig(text)
    if _shape(t_sig)[0] == "seq" and t_sig[1]:
        return _run(qt, tt)
    if len(q_sizes) == 1 and q_sizes[0] in (0, len(qt) - 1):
        return True
    return _run(qt, tt)


def hits(q, text, qt=None):
    """Type-ahead score of `text` for query `q` (0 = no): every query word must
    be, start, or nearly be its OWN word of the text (so the "s" of "polo shirt
    s" cannot be answered by "shirt")."""
    qt = qt if qt is not None else tokens(str(q or "")[:MAX_CHARS])
    tt = tokens(text)
    if not qt or not tt or len(qt) > MAX_WORDS * 2:
        return 0
    used, score = set(), 0
    # exact words first, so a short query word does not take a word another needs
    for i in sorted(range(len(qt)), key=lambda i: -len(qt[i])):
        last = i == len(qt) - 1
        best, at = 0, None
        for j, t in enumerate(tt):
            if j not in used:
                s = _word_score(qt[i], t, last)
                if s > best:
                    best, at = s, j
        if not best:
            return 0
        used.add(at)
        score += best
    return score


# --------------------------------------------------------------------------
# Per-process copies of the tables the fallback scans, so a keystroke does not
# drag 19k names across the ocean or re-tokenise them. Reloaded when the
# table's signature (row count, max id, ...) changes, and at least every 10 min.
# Only ids and names are cached: whatever is shown is re-read live by id.
# --------------------------------------------------------------------------
_CACHE = {}
_TTL = 3600         # the signature catches adds/removes/most edits; this is only the backstop
MAX_WORDS = 8
MAX_CHARS = 120      # a type-ahead query longer than this is not a search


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
    """Rows plus a word -> row positions map over the NAME (codes are matched by
    the SQL prefix search; their numbers are not sizes)."""
    vocab = {}
    for i, r in enumerate(rows):
        for t in set(tokens(r.get(field))):
            vocab.setdefault(t, []).append(i)
    return {"rows": rows, "vocab": vocab, "field": field}


def search(ix, q, limit=20, skip=()):
    """Rows of an index() that answer q, best score first, ids in `skip` left out."""
    qt = list(dict.fromkeys(tokens(str(q or "")[:MAX_CHARS])))[:MAX_WORDS]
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


def catalogue(conn):
    """The active procurement catalogue, indexed (cached)."""
    return cached(conn, "proc_items", "SELECT id, name FROM proc_items WHERE active=1",
                  "SELECT COUNT(*), MAX(id), SUM(active), SUM(LENGTH(COALESCE(name,''))) FROM proc_items",
                  index)


def spares(conn):
    """The active maintenance spare parts, indexed (cached)."""
    return cached(conn, "mnt_spare_parts", "SELECT id, code, name FROM mnt_spare_parts WHERE is_active=1",
                  "SELECT COUNT(*), MAX(id), SUM(is_active), SUM(LENGTH(COALESCE(name,''))) FROM mnt_spare_parts",
                  index)


def catalogue_words(conn):
    """Real words of the catalogue and the spare parts: two of them are never
    one another's typo."""
    words = set()
    for load in (catalogue, spares):
        try:
            words |= load(conn)["vocab"].keys()
        except Exception:
            pass
    return words


def text_index(rows):
    """[(text, sig)] for history(): distinct line texts, tokenised once."""
    return [(r["t"], sig(r["t"])) for r in rows if r.get("t")]


def line_texts(conn):
    """Every distinct PR line text (item and description), tokenised (cached)."""
    return cached(conn, "pr_item_texts",
                  "SELECT DISTINCT item AS t FROM pr_items UNION SELECT DISTINCT description AS t FROM pr_items",
                  "SELECT COUNT(*), MAX(id), SUM(LENGTH(COALESCE(item,''))+LENGTH(COALESCE(description,''))) "
                  "FROM pr_items", text_index)


_WARMING = threading.Lock()


def warm_async():
    """Load the caches in the background (the request form calls this when it
    opens), so the first hint of a worker does not wait seconds for them."""
    if not _WARMING.acquire(blocking=False):
        return

    def run():
        try:
            from app.db import get_db       # outside a request: its own connection
            conn = get_db()
            try:
                for load in (catalogue, spares, line_texts):
                    try:
                        load(conn)
                    except Exception:
                        pass
            finally:
                conn.close()
        except Exception:
            pass
        finally:
            _WARMING.release()

    threading.Thread(target=run, daemon=True, name="fuzzy-warm").start()


if __name__ == "__main__":          # self-check: python -m app.approvals.fuzzy
    yes = [("A4 Paper", "paper  a-4"), ("ورق A4", "الورق a4"), ("أكياس بلاستيك", "اكياس بلاستك"),
           ("مكنة خياطة", "مكنه خياطه"), ("Scissors", "scisors"), ("10mm needle", "needles 10 mm"),
           ("boxes", "box"), ("batteries", "battery"), ("ışık", "isik"), ("کیس", "كيس"),
           ("carton 60 x 40", "Carton 60x40"), ("cotton thread", "coton thread"), ("thread", "thraed"),
           ("Blouses", "blouse"), ("fuses 10A", "fuse 10 a"), ("phone cases", "phone case"), ("hoses", "hose"),
           ("glasses", "glass"), ("brushes", "brush"), ("drill ٥٫٥ mm", "drill 5.5mm"), ("---", "---"),
           ("Taping machine", "tapping machine"),          # neither is a catalogue word here
           ("pipe 1-1/2 inch", "Pipe 1 1/2 inch"), ("pipe ½ inch", "pipe 1/2 inch"), ("pipe 1½ inch", "pipe 1 1/2 inch")]
    no = [("A4 paper", "A3 paper"), ("10mm needle", "12mm needle"), ("needle", "needle holder"),
          ("bolt M8", "belt M8"), ("carton 60x40x40", "carton 60x60x40"), ("carton 40x40", "carton 40x40x40"),
          ("pipe 1 1/2 inch", "pipe 1/2 inch"), ("needle 0.5mm", "needle 5.0mm"), ("bolt M8x20", "bolt M20x8"),
          ("thread 40/2", "thread 2/40"), ("drill bit 5.5 mm", "drill bit 5 mm"), ("cable 2x2.5mm", "cable 2x5mm"),
          ("elastic band", "plastic band"), ("spring", "string"), ("motor belt", "rotor belt"),
          ("switch", "stitch"), ("cable 5m", "table 5m"), ("drill", "grill"), ("table", "tablet"),
          ("needle .5mm", "needle 5mm"), ("bolt M8 L20", "bolt L8 M20"), ("steel rod 8mm 6m", "steel rod 8m 6mm"),
          ("thread", "tread"), ("---", "--"), ("", ""), ("brush", "blush"), ("frame", "fame"),
          ("Fabric cotton 60% polyester 40%", "fabric polyester 60% cotton 40%"),
          ("Fabric 60% cotton 40% polyester", "fabric 60% polyester 40% cotton"),
          ("bolt M8 nut M10", "nut M8 bolt M10"), ("Gloves size 10 pack 100", "Gloves pack 10 size 100"),
          ("pvc pipe 1 1/2 inch", "pvc pipe 1/2 inch"), ("Fabric cotton 60/40 polyester", "fabric polyester 60/40 cotton"),
          ("cotton 60 40 polyester", "polyester 60 40 cotton"), ("Fabric cotton 65% 35% polyester", "Fabric polyester 65% 35% cotton"),
          ("Cotton 60% Polyester 40%", "60% Polyester 40% Cotton"), ("Bolt M8 Nut M10", "M8 Nut M10 Bolt"),
          ("cotton 60/40 polyester", "polyester cotton 60/40"), ("cotton 60/40 polyester", "60/40 polyester cotton"),
          ("60% Cotton 40% Polyester", "Cotton 40% Polyester 60%"), ("Label printer", "Printer labels"),
          ("Woven label black on white", "Woven label white on black"), ("Oil pump", "Pump oil"),
          ("pipe ½ inch", "pipe 1-2 inch"), ("pipe 1½ inch", "pipe 11-2 inch"), ("valve ¾ inch", "valve 3-4 inch")]
    for a, b in yes:
        assert same(a, b), (a, b)
    for a, b in no:
        assert not same(a, b), (a, b)
    assert not same("Taping machine", "tapping machine", known={"taping", "tapping", "machine"})
    assert hits("scis", "Scissors 8 inch") and hits("sciso", "Scissors") and not hits("polo shirt l", "Polo Shirt 2XL")
    assert not fits("gloves size 10 pack 100", "Gloves pack 10 size 100") and fits("gloves size 10 pack 100", "Gloves size 10 pack 100")
    assert not fits("cotton 60% polyester 40%", "Fabric Cotton 40% Polyester 60%") and fits("a4 paper", "Copy Paper A4")
    assert not fits("60% cotton 40% polyester", "Fabric Cotton 40% Polyester 60%")
    assert not fits("cotton 60% polyester 40%", "Fabric 40% Cotton 60% Polyester")
    assert not fits("polo shirt s", "Polo Shirt XL") and fits("polo shirt s", "Polo Shirt S")
    assert not fits("socks s", "Socks XL") and fits("scis", "Scissors 8 inch")
    assert not fits("pipe 11", "Pipe 1½ inch") and not fits("valve 3-4", "Ball Valve ¾ inch")
    assert key("-") == key("...") == key(None) == ""
    assert not fits("nut m8", "Bolt M8 Nut M10") and not fits("cotton 40%", "Fabric Cotton 60% Polyester 40%")
    assert not fits("35% pes", "Yarn 65% PES 35% COT") and not fits("60% cotton", "Fabric 40% cotton 60% polyester")
    assert not fits("gloves size 10", "Gloves pack 10 size 100") and fits("nut m10", "Bolt M8 Nut M10")
    assert fits("label printer", "Printer for labels") is not None and not fits("e" * 5000, "e")
    for a, b in yes + no:
        if sig(a)[2] and sig(b)[2]:
            assert (key(a) == key(b)) <= same(a, b), (a, b)      # equal keys never join different items
    assert hits("scisors", "Scissors") and hits("اكياس", "أكياس بلاستيك") and not hits("a3", "A4 paper")
    assert not hits("10mm needle", "100mm needle") and not hits("size 10 gloves", "gloves size 100")
    assert hits("needle 10", "needle 100") and not hits("glue", "blue paint") and not hits("bolt", "belt")
    assert not hits("sticker a4", "STICKER A3 40*30") and not hits("m8 bolt", "Bolt M10 8 pcs")
    assert hits("fuse 10a", "Fuses 10A") and hits("case phone", "Phone Cases")
    ix = index([{"id": 1, "code": "PPR-A4", "name": "Copy Paper A4"}, {"id": 2, "code": "SC-1", "name": "Scissors"},
                {"id": 3, "code": "NDL-12", "name": "Needle 14 mm"}, {"id": 4, "code": "NDL-14", "name": "Needle 12 mm"}])
    assert [r["id"] for r in search(ix, "a4 paper")] == [1] and [r["id"] for r in search(ix, "scisors")] == [2]
    assert [r["id"] for r in search(ix, "needle 12 mm")] == [4]
    ix = index([{"id": 1, "name": "PVC Pipe 1 1/2 inch"}, {"id": 2, "name": "PVC Pipe 1/2 inch"},
                {"id": 3, "name": "A4 Paper Sheet"}])
    assert [r["id"] for r in search(ix, "pvc pipe 1/2 inch")] == [2] and [r["id"] for r in search(ix, "paper a")] == [3]
    assert _sig_values({"count": 5, "max": 9}) == (5, 9)
    print("fuzzy: OK")
