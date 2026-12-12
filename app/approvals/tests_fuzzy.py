# -*- coding: utf-8 -*-
"""Spelling-tolerant item matching (app/approvals/fuzzy.py) in the places that
use it: the "requested before" history, "request again" grouping, and the
catalogue type-ahead. A different size must never match.

    python -m app.approvals.tests_fuzzy
"""
import sys

from app.approvals.tests_reminder_emails import _app

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

PASS = []


def ok(label, cond, info=""):
    PASS.append(bool(cond))
    print(("  PASS  " if cond else "  FAIL  ") + label + ("" if cond else "  -> %r" % (info,)))


def run():
    from app.approvals import fuzzy as fz
    ok("same: word order / case / dash", fz.same("A4 Paper", "paper  a-4"))
    ok("same: Arabic letter forms", fz.same("أكياس بلاستيك", "اكياس بلاستك") and fz.same("مكنة", "مكنه"))
    ok("same: typo + plural", fz.same("Scissors", "scisors"))
    ok("same: size differs -> no", not fz.same("A4 paper", "A3 paper") and not fz.same("10mm needle", "12mm needle"))
    ok("same: extra word -> no", not fz.same("needle", "needle holder"))
    ok("same: size order / decimals -> no", not fz.same("carton 60x40x40", "carton 60x60x40")
       and not fz.same("bolt M8x20", "bolt M20x8") and not fz.same("drill bit 5.5 mm", "drill bit 5 mm"))
    ok("same: one-letter different word -> no", not fz.same("elastic band", "plastic band")
       and not fz.same("spring", "string") and not fz.same("table", "tablet"))
    ok("hits: finished size is whole", not fz.hits("10mm needle", "100mm needle"))
    ok("PG row signature uses values", fz._sig_values({"count": 5, "max": 9}) == (5, 9))
    ok("same: units/prefixes stay on their numbers", not fz.same("bolt M8 L20", "bolt L8 M20")
       and not fz.same("needle .5mm", "needle 5mm") and fz.same("10mm needle", "needles 10 mm"))
    ok("same: -se plurals", fz.same("Blouses", "blouse") and fz.same("fuses", "fuse"))
    ok("same: a label swapped between sizes -> no",
       not fz.same("Fabric cotton 60% polyester 40%", "fabric polyester 60% cotton 40%")
       and not fz.same("bolt M8 nut M10", "nut M8 bolt M10")
       and not fz.same("Fabric cotton 60/40 polyester", "fabric polyester 60/40 cotton"))
    ok("key: equal keys only for the same item", fz.key("Gloves size 10 pack 100") != fz.key("Gloves pack 10 size 100")
       and fz.key("A4 Paper") == fz.key("paper a-4"))
    ok("same: label moved across a size -> no", not fz.same("Cotton 60% Polyester 40%", "60% Polyester 40% Cotton")
       and not fz.same("cotton 60/40 polyester", "polyester cotton 60/40"))
    ok("key: 60/40 and 40/60 fabric differ", fz.key("60% Cotton 40% Polyester") != fz.key("Cotton 40% Polyester 60%"))
    ok("fits: a name with two sizes needs the typed words in order",
       not fz.fits("nut m8", "Bolt M8 Nut M10") and not fz.fits("cotton 40%", "Fabric Cotton 60% Polyester 40%")
       and fz.fits("nut m10", "Bolt M8 Nut M10"))
    ok("same: word order without sizes matters", not fz.same("Label printer", "Printer labels"))
    ok("fits: one size letter cannot hide inside a word", not fz.fits("polo shirt s", "Polo Shirt XL"))
    ok("fits: type-ahead keeps sizes with labels", not fz.fits("gloves size 10 pack 100", "Gloves pack 10 size 100")
       and not fz.hits("polo shirt l", "Polo Shirt 2XL"))
    ok("same: mixed fraction is one size", not fz.same("pipe 1 1/2 inch", "pipe 1/2 inch")
       and fz.same("pipe 1-1/2 inch", "Pipe 1 1/2 inch"))
    ok("same: two real catalogue words never merge",
       not fz.same("taping machine", "tapping machine", known={"taping", "tapping"}))

    app = _app()
    with app.app_context():
        from app.db import get_db
        from app.approvals import services as svc
        from app.approvals import item_life as IL
        conn = get_db()
        conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, email, "
                     "lang_pref, created_at) VALUES ('fz_ann', 'x', 'Ann', 'normal_user', 1, "
                     "'fz_ann@example.test', 'en', '2026-01-01')")
        uid = conn.execute("SELECT id FROM users WHERE username='fz_ann'").fetchone()["id"]
        conn.execute("INSERT INTO proc_items (code, name, unit, active) VALUES ('PPR-A4', 'Copy Paper A4', 'Ream', 1)")
        conn.execute("INSERT INTO proc_items (code, name, unit, active) VALUES ('BAG-01', 'أكياس بلاستيك', 'Pcs', 1)")
        conn.execute("INSERT INTO proc_items (code, name, unit, active) VALUES ('NDL-12', 'Needle 14 mm', 'Pcs', 1)")
        conn.execute("INSERT INTO proc_items (code, name, unit, active) VALUES ('NDL-14', 'Needle 12 mm', 'Pcs', 1)")
        conn.execute("INSERT INTO proc_items (code, name, unit, active) VALUES ('OLD-1', 'Paper Old A4', 'Ream', 0)")
        conn.commit()
        conn.close()
        me = {"username": "fz_ann", "id": uid, "role": "normal_user"}
        for txt in ("Scissors 8 inch", "scisors 8 Inch", "اكياس بلاستيك", "أكياس بلاستك", "Scissors 10 inch",
                    "Elastic band 2cm", "Plastic band 2cm", "Carton 60x40x40", "carton 60x60x40",
                    "Gloves size 10 pack 100", "Gloves pack 10 size 100"):
            svc.create_pr({"title": "fz", "department": "Sewing", "currency": "EGP"},
                          [{"item": txt, "qty": 1, "unit_price": 1}], me, submit=True, priced=True)
        for item, desc in (("-", "Thread 40/2 white"), ("...", "Gloves size 10")):
            svc.create_pr({"title": "fz", "department": "Sewing", "currency": "EGP"},
                          [{"item": item, "description": desc, "qty": 1, "unit_price": 1}], me,
                          submit=True, priced=True)
        conn = get_db()
        try:
            h = IL.history(conn, "SCISSORS 8 inch", me="fz_ann")
            got = sorted(r["item"] for r in h["rows"])
            ok("history: typo line found, 10 inch left out", got == ["Scissors 8 inch", "scisors 8 Inch"], got)
            h = IL.history(conn, "أكياس بلاستيك", me="fz_ann")
            ok("history: Arabic spellings meet", len(h["rows"]) == 2, [r["item"] for r in h["rows"]])
            h = IL.history(conn, "elastic band 2 cm", me="fz_ann")
            ok("history: plastic band left out", [r["item"] for r in h["rows"]] == ["Elastic band 2cm"], h["rows"])
            h = IL.history(conn, "CARTON 60 x 40 x 40", me="fz_ann")
            ok("history: other carton size left out", [r["item"] for r in h["rows"]] == ["Carton 60x40x40"], h["rows"])
            ok("history: backslash / percent typed safely", IL.history(conn, "pipe 1\\", me="fz_ann")["rows"] == []
               and IL.history(conn, "100% cotton_", me="fz_ann")["rows"] == [])
            mine = IL.my_items(conn, "fz_ann")
            ok("request again: symbol-only items keep their descriptions apart",
               len([m for m in mine if m["item"] in ("-", "...")]) == 2, mine)
            ok("request again: spellings grouped", sorted(m["n"] for m in mine) == [1, 1, 1, 1, 1, 1, 1, 1, 1, 2, 2], mine)
            ok("request again: no internal keys leak", all("_sig" not in m for m in mine), mine)
        finally:
            conn.close()
        import threading
        fz._CACHE.clear()
        fz.warm_async()
        for th in threading.enumerate():
            if th.name == "fuzzy-warm":
                th.join(30)
        ok("warm_async fills the caches in the background",
           {"proc_items", "pr_item_texts"} <= set(fz._CACHE), sorted(fz._CACHE))
        res, _ = svc.search_items("a4 paper")
        ok("type-ahead: other word order", [r["code"] for r in res] == ["PPR-A4"], res)
        ok("type-ahead: flagged near", res and res[0].get("near"), res)
        res, _ = svc.search_items("اكياس")
        ok("type-ahead: Arabic alef", [r["code"] for r in res] == ["BAG-01"], res)
        res, _ = svc.search_items("paperr a4")
        ok("type-ahead: typo", [r["code"] for r in res] == ["PPR-A4"], res)
        res, _ = svc.search_items("paper a3")
        ok("type-ahead: other size -> nothing", res == [], res)
        res, _ = svc.search_items("needle 12mm")
        ok("type-ahead: code numbers are not sizes", [r["code"] for r in res] == ["NDL-14"], res)
        res, _ = svc.search_items("old paper a4")
        ok("type-ahead: switched-off item never offered", res == [], res)
        conn = get_db()
        conn.execute("UPDATE proc_items SET unit='Box' WHERE code='PPR-A4'")
        conn.commit()
        conn.close()
        res, _ = svc.search_items("a4 paper")
        ok("type-ahead: near rows read live (unit edit shows at once)", res and res[0]["unit"] == "Box", res)
        res, _ = svc.search_items("Copy")
        ok("type-ahead: exact hit not flagged near", res and not res[0].get("near"), res)

    print("\nALL GREEN" if all(PASS) else "\n%d FAILED" % PASS.count(False))
    return all(PASS)


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
