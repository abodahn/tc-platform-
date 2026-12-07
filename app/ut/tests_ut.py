# -*- coding: utf-8 -*-
"""Typed text in the reader's language: cache, one model call per batch, the
|ut filter, and the /api/ut guard rails. A fake translator stands in for the AI.

    python -m app.ut.tests_ut
"""
import sys

from markupsafe import Markup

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
    app = _app()
    from flask import g
    app.before_request(lambda: g.pop("user", None) and None)
    with app.app_context():
        from werkzeug.security import generate_password_hash
        from app.db import get_db
        from app.ut import core

        print("\n--- what needs translating --------------------------------")
        ok("Arabic into Turkish", core.needs("السعر اتغير", "tr"))
        ok("Arabic into Arabic: no", not core.needs("السعر اتغير", "ar"))
        ok("Turkish letters into Turkish: no", not core.needs("Fiyat değişti", "tr"))
        ok("numbers / codes only: no", not core.needs("PR-2026-000062 · 1,250", "en"))
        ok("too long: no", not core.needs("x" * 2001, "en"))

        calls = []

        def fake(texts, lang):
            calls.append(list(texts))
            return ["[%s] %s" % (lang, t) for t in texts]

        print("\n--- one call per batch, then the cache --------------------")
        conn = get_db()
        out = core.translate_many(conn, ["السعر اتغير", "Fiyat değişti", "السعر اتغير", "123"],
                                  "en", translator=fake)
        ok("one model call for the missing texts", len(calls) == 1 and len(calls[0]) == 2, calls)
        ok("duplicates share the result", out[0] == out[2] == "[en] السعر اتغير", out)
        ok("nothing for numbers", out[3] is None)
        out2 = core.translate_many(conn, ["السعر اتغير"], "en", translator=fake)
        ok("second time: from the cache, no call", len(calls) == 1 and out2[0] == "[en] السعر اتغير")
        ok("a failing model leaves the text alone",
           core.translate_many(conn, ["تجربة جديدة"], "en",
                               translator=lambda t, l: 1 / 0) == [None])
        same = core.translate_many(conn, ["Hello there"], "tr",
                                   translator=lambda t, l: list(t))   # model says: unchanged
        ok("model returning the same text shows no translation", same == [None])
        conn.close()

        print("\n--- the |ut filter -----------------------------------------")
        conn = get_db()
        conn.execute("UPDATE users SET is_active=0")
        pw = generate_password_hash("ut-test-pass")
        for name, lp in (("ut_en", "en"), ("ut_ar", "ar")):
            conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, "
                         "email, lang_pref, created_at) VALUES (?,?,?,'executive_viewer',1,?,?,"
                         "'2026-01-01')", (name, pw, name, name + "@example.test", lp))
        conn.commit()
        ids = {r["username"]: r["id"] for r in conn.execute(
            "SELECT id, username FROM users WHERE username LIKE 'ut_%'")}
        conn.close()
        with app.test_request_context("/"):
            from flask import session
            session["uid"], session["ep"] = ids["ut_en"], 0
            g.pop("user", None)
            html = str(core.ut_filter("السعر اتغير"))
            ok("cached translation rendered straight in", "[en] السعر اتغير" in html
               and 'data-ut-orig="السعر اتغير"' in html and "is-tx" in html, html)
            html = str(core.ut_filter("<b>رسالة</b> غير مترجمة"))
            ok("not cached: original, escaped, marked for the script",
               "&lt;b&gt;" in html and "is-tx" not in html and "data-ut" in html, html)
            ok("returns Markup", isinstance(core.ut_filter("x"), Markup))
            ok("None -> empty", core.ut_filter(None) == "")
        with app.test_request_context("/"):
            from flask import session
            session["uid"], session["ep"] = ids["ut_ar"], 0
            g.pop("user", None)
            ok("Arabic reader, Arabic text: untouched",
               "is-tx" not in str(core.ut_filter("السعر اتغير")))

        print("\n--- /api/ut -------------------------------------------------")
        core._model_translate = fake

        print("\n--- translated at write time (background) ------------------")
        n0 = len(calls)
        core.prewarm("نص جديد اتكتب دلوقتي")
        ok("off outside the live site: no model call", len(calls) == n0, calls[n0:])
        core.SYNC = True
        core.prewarm("نص جديد اتكتب دلوقتي")
        conn = get_db()
        got = {l: core.cached(conn, ["نص جديد اتكتب دلوقتي"], l) for l in ("en", "tr")}
        conn.close()
        ok("warmed into English and Turkish, not Arabic",
           got["en"] and got["tr"] and len(calls) == n0 + 2, (got, calls[n0:]))
        core.prewarm("نص جديد اتكتب دلوقتي")
        ok("seen once: no second round", len(calls) == n0 + 2)
        core.prewarm("12345 PR-2026-000001")
        ok("nothing to translate: no call", len(calls) == n0 + 2)
        core.SYNC = False

        print("\n--- the Translated PDF (?tx=1) ----------------------------")
        from app.routes import approvals as R
        from app.approvals import pdf as P, arabic_pdf
        conn = get_db()
        conn.execute("DELETE FROM ut_cache")
        conn.commit()
        conn.close()
        core._model_translate = lambda texts, lang: ["EN-%d copy paper" % i for i, _ in enumerate(texts)]
        bundle = {"pr": {"pr_no": "PR-T-1", "title": "كرتونة ورق تصوير", "request_for": "",
                         "payment_condition": None, "vendor": "شركة النور", "status": "pending"},
                  "items": [{"item": "ورق تصوير A4", "description": "ورق تصوير A4", "qty": 5,
                             "unit": "Box"}],
                  "steps": []}
        with app.test_request_context("/"):
            from flask import session
            session["uid"], session["ep"] = ids["ut_en"], 0
            g.pop("user", None)
            tx = R._tx_bundle(bundle)
        ok("title and item translated, stamped",
           tx and tx["pr"]["title"].endswith("copy paper")
           and tx["items"][0]["item"].endswith("copy paper")
           and tx["tx_stamp"][0] == "TRANSLATED COPY", tx and (tx["pr"], tx["items"]))
        ok("names untouched (vendor), original bundle not modified",
           tx["pr"]["vendor"] == "شركة النور" and bundle["pr"]["title"] == "كرتونة ورق تصوير")
        with app.test_request_context("/"):
            from flask import session
            session["uid"], session["ep"] = ids["ut_ar"], 0
            g.pop("user", None)
            ok("Arabic reader of an Arabic PR: nothing to translate -> plain original",
               R._tx_bundle(bundle) is None)
        try:
            from pypdf import PdfReader
            import io as _io
            pdf = P.pr_pdf(tx, money=False)
            txt = "".join(p.extract_text() or "" for p in PdfReader(_io.BytesIO(pdf)).pages)
            ok("the PDF carries the stamp and the translation",
               "TRANSLATED COPY" in txt and "copy paper" in txt, txt[-300:])
            plain = "".join(p.extract_text() or "" for p in
                            PdfReader(_io.BytesIO(P.pr_pdf(bundle, money=False))).pages)
            ok("the normal PR PDF has no stamp", "TRANSLATED COPY" not in plain)
        except ImportError:
            ok("pypdf missing: PDF builds", P.pr_pdf(tx, money=False)[:4] == b"%PDF")
        core._model_translate = fake
        ok("Turkish letters get a font that has them",
           arabic_pdf._LATIN_EXT_RE.search("ÇEVİRİ ğış") and arabic_pdf._latin_ext())

        def client(who):
            cl = app.test_client()
            if who:
                with cl.session_transaction() as s:
                    s["uid"], s["ep"], s["_csrf_token"] = ids[who], 0, "tok"
            return cl

        h = {"X-CSRF-Token": "tok"}
        r = client(None).post("/api/ut", json={"lang": "en", "texts": ["مرحبا"]})
        ok("signed out: refused", r.status_code in (302, 400, 401, 403), r.status_code)
        r = client("ut_en").post("/api/ut", json={"lang": "en", "texts": ["مرحبا يا فريق"]}, headers=h)
        ok("translates for a signed-in reader", r.status_code == 200
           and r.get_json()["out"] == ["[en] مرحبا يا فريق"], (r.status_code, r.get_data(as_text=True)[:200]))
        r = client("ut_en").post("/api/ut", json={"lang": "en", "texts": ["a"] * 41}, headers=h)
        ok("more than 40 texts: refused", r.status_code == 400)
        r = client("ut_en").post("/api/ut", json={"lang": "xx", "texts": ["a"]}, headers=h)
        ok("unknown language: refused", r.status_code == 400)
        r = client("ut_en").post("/api/ut", json={"lang": "en", "texts": ["ب" * 2000] * 9}, headers=h)
        ok("too much text: refused", r.status_code == 413)
        r = client("ut_en").post("/api/ut", json={"lang": "en", "texts": ["مرحبا"]})
        ok("no CSRF token: refused", r.status_code in (400, 403), r.status_code)

    print("\n%d/%d passed" % (sum(PASS), len(PASS)))
    print("RESULT: ALL GREEN" if all(PASS) else "RESULT: FAILURES ABOVE")
    return all(PASS)


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
