# -*- coding: utf-8 -*-
"""Receiving with the phone camera (feature 7).

Scan / type a line's code on the receive form, photograph the delivery note.
Covers: the code normalisation (Python, and the JavaScript mirror run through
node when node is installed), which codes a line answers to, the scan hooks a
storekeeper's receive page renders, and the photo attach on a receipt — real
image bytes only, the 3 MB limit, never without a booked receipt, CSRF kept.
No network, no SMTP.

    python -m app.approvals.tests_rcvscan
"""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = Path(__file__).resolve().parents[2]
FAILS = []


def check(cond, label):
    print(("  PASS  " if cond else "  FAIL  ") + label)
    if not cond:
        FAILS.append(label)


# (raw, normalised) — the same vectors drive rcvscan.norm and rcvNorm.
NORM_VECTORS = [
    ("abc-123", "ABC-123"),
    ("  ab c\t12 ", "ABC12"),
    ("]C1\x1d0101\x1d17", "]C1010117"),        # GS separators from a GS1 scanner
    ("﻿spr 001​", "SPR001"),
    ("١٢٣-x", "123-X"),          # Arabic-Indic digits
    ("۴۵", "45"),                     # Persian digits
    ("", ""),
    (None, ""),
]

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
WEBP = b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"\x00" * 64


def test_pure():
    from app.approvals import rcvscan
    print("normalisation + photo sniffing")
    for raw, want in NORM_VECTORS:
        check(rcvscan.norm(raw) == want, "norm(%r) == %r" % (raw, want))
    check(rcvscan.photo_kind(JPEG) == (".jpg", "image/jpeg"), "JPEG bytes recognised")
    check(rcvscan.photo_kind(PNG) == (".png", "image/png"), "PNG bytes recognised")
    check(rcvscan.photo_kind(WEBP) == (".webp", "image/webp"), "WebP bytes recognised")
    check(rcvscan.photo_kind(b"%PDF-1.7 not a photo") is None, "a PDF is not a photo")
    check(rcvscan.photo_kind(b"<svg onload=x>") is None, "an SVG is not a photo")
    check(rcvscan.photo_kind(b"") is None and rcvscan.photo_kind(None) is None, "empty is not a photo")
    heads = [rcvscan.norm(h) for h in rcvscan._heads("Bearing 6204")]
    check("BEARING" not in heads, "a generic first word is not a line code: %r" % heads)
    check("SPR77" in [rcvscan.norm(h) for h in rcvscan._heads("SPR77 Needle bearing")],
          "a first word with a digit still is")


def test_js_mirror():
    node = shutil.which("node")
    print("JavaScript mirror (rcvscan.js)")
    if not node:
        # shortcut: no node on this machine, the JS half is unchecked; install node to cover it.
        print("  SKIP  node not installed")
        return
    js = (ROOT / "app" / "static" / "js" / "rcvscan.js").as_posix()
    rows = [{"codes": ["BRG6204"], "left": 0, "locked": False},
            {"codes": ["BRG6204", "B-2"], "left": 4, "locked": False},
            {"codes": ["DEAD1"], "left": 3, "locked": True},
            {"codes": ["X1"], "left": 0, "locked": False},
            {"codes": ["SPARE#12"], "left": 2, "locked": False},
            {"codes": ["DUP"], "left": 1, "locked": False},
            {"codes": ["DUP"], "left": 2, "locked": False}]
    picks = ["brg 6204", "b-2", "dead1", "x1", "nope", "",
             "https://lan-host:7000/maintenance/spares/12", "http://cloud.example/maintenance/spares/123",
             "dup"]
    script = ("const m=require(%s);const V=%s;const R=%s;const P=%s;"
              "process.stdout.write(JSON.stringify({n:V.map(v=>m.rcvNorm(v)),"
              "p:P.map(p=>m.rcvPick(R,p))}));") % (
        json.dumps(js), json.dumps([v for v, _ in NORM_VECTORS]), json.dumps(rows), json.dumps(picks))
    out = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True,
                                    encoding="utf-8", check=True, timeout=30).stdout)
    for (raw, want), got in zip(NORM_VECTORS, out["n"]):
        check(got == want, "rcvNorm(%r) == %r (got %r)" % (raw, want, got))
    p = out["p"]
    check(p[0] == {"index": 1}, "two lines share a code: the one still outstanding wins")
    check(p[1] == {"index": 1}, "a second code of the same line matches it")
    check(p[2] == {"locked": True}, "a code only on a cancelled line is reported, not bumped")
    check(p[3] == {"index": 3}, "a fully received line still matches (over-delivery is recordable)")
    check(p[4] is None and p[5] is None, "an unknown or empty code matches nothing")
    check(p[6] == {"index": 4}, "a spare's printed QR (profile URL, any host) matches its line")
    check(p[7] is None, "spare 123's QR does not match spare 12")
    check(p[8] == {"ambiguous": True}, "two outstanding lines with one code: ambiguous, nothing bumped")


def _app():
    sys.path.insert(0, str(ROOT))
    os.environ.setdefault("TC_ENV", "development")
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(), "rcvscan.db")
    os.environ.pop("DATABASE_URL", None)
    from app import create_app
    from app.approvals import services as _whs  # noqa: E402
    _whs.wh_fields_missing = lambda items: []  # fixtures leave lines unclassified; the gate: tests_whclass
    return create_app()


def test_http():
    app = _app()
    print("receive page + photo attach (storekeeper)")
    with app.app_context():
        from flask import g
        from app.db import get_db
        from app.approvals import services as svc
        from app.approvals.constants import STAGE_ROLES
        buyer = {"username": "buyer", "role": "purchasing_manager", "id": 1}

        def one(sql, *args):
            conn = get_db()
            try:
                r = conn.execute(sql, args).fetchone()
                return dict(r) if r else None
            finally:
                conn.close()

        def run(sql, *args):
            conn = get_db()
            try:
                conn.execute(sql, args)
                conn.commit()
            finally:
                conn.close()

        def make(item, qty):
            pr_id, _ = svc.create_pr({"title": "Scan test", "department": "Maintenance"},
                                     [{"item": item, "qty": qty, "unit_price": 0}],
                                     {"username": "tech", "id": 9}, priced=False)
            li = one("SELECT id FROM pr_items WHERE pr_id=?", pr_id)["id"]
            ok, msg = svc.price_pr(pr_id, {li: 50}, {"tax_rate": 0,
                                   "vendor": "Delta Industrial Supplies"}, buyer)
            assert ok, msg
            svc.set_single_source(pr_id, "Sole authorised supplier for this part", buyer)
            for _ in range(20):
                pr = one("SELECT status, current_seq FROM pr_requests WHERE id=?", pr_id)
                conn = get_db()
                steps = conn.execute("SELECT stage FROM pr_steps WHERE pr_id=? AND seq=? "
                                     "AND status='pending'", (pr_id, pr["current_seq"])).fetchall()
                conn.close()
                if pr["status"] != "pending" or not steps:
                    break
                for s in steps:
                    role = sorted(STAGE_ROLES[s["stage"]])[0]
                    ok, msg = svc.act_on_step(pr_id, {"username": "u_%s_%s" % (role, pr_id),
                                                      "role": role, "id": 100 + pr_id},
                                              "approve", "ok")
                    assert ok, msg
            svc.issue_po(pr_id, buyer)
            assert one("SELECT status FROM pr_requests WHERE id=?", pr_id)["status"] == "po_issued"
            return pr_id, li

        cl = app.test_client()
        tok = "t" * 64

        def login(username):
            u = one("SELECT * FROM users WHERE username=?", username)
            assert u, "no seeded %r account" % username
            g.pop("user", None)
            with cl.session_transaction() as s:
                s.clear()
                s.update({"uid": u["id"], "ep": u.get("session_epoch") or 0,
                          "username": u["username"], "role": u["role"], "_csrf_token": tok})
            return u["role"]

        pr_id, li = make("SPR-77 — Needle bearing", 10)
        run("INSERT INTO proc_items (code, name, unit, active) VALUES ('CAT-9001','Needle bearing','Pcs',1)")
        cat = one("SELECT id FROM proc_items WHERE code='CAT-9001'")["id"]
        run("UPDATE pr_items SET item_id=? WHERE id=?", cat, li)

        from app.approvals import rcvscan
        conn = get_db()
        try:
            codes = rcvscan.line_codes(conn, [one("SELECT * FROM pr_items WHERE id=?", li)])[li]
        finally:
            conn.close()
        check(codes[0] == "CAT-9001", "the catalogue item code comes first: %r" % codes)
        check("SPR-77" in codes, "the code at the head of the item text is matched too")

        run("INSERT INTO mnt_spare_parts (code, name, qr_token) VALUES ('SP-0042','Belt','PQRSP-0042')")
        sid = one("SELECT id FROM mnt_spare_parts WHERE code='SP-0042'")["id"]
        conn = get_db()
        try:
            sc = rcvscan.line_codes(conn, [{"id": -1, "item": "Belt", "spare_id": sid}])[-1]
        finally:
            conn.close()
        check("SP-0042" in sc and "PQRSP-0042" in sc and rcvscan.spare_key(sid) in sc,
              "a spare line answers to its code, QR token and label key: %r" % sc)

        check(login("store") == "storekeeper", "logged in as the seeded storekeeper")
        html = cl.get("/procurement/pr/%s" % pr_id).get_data(as_text=True)
        check("data-rcv-box" in html and "data-rcv-scan" in html, "receive form renders the scan hooks")
        check('data-rcv-codes="CAT-9001 SPR-77' in html, "each line carries its codes for the matcher")
        check('data-rcv-left="10"' in html, "each line carries the quantity still to receive")
        check('capture="environment"' in html and 'name="delivery_photo"' in html,
              "the photo input opens the rear camera")
        check('enctype="multipart/form-data"' in html and "js/rcvscan.js" in html,
              "the receive form can carry a file and loads rcvscan.js")

        def post(photo=None, qty="2", csrf=True):
            data = {"recv_item_id[]": str(li), "recv_qty[]": qty}
            if csrf:
                data["_csrf"] = tok
            if photo is not None:
                data["delivery_photo"] = (io.BytesIO(photo[1]), photo[0])
            return cl.post("/procurement/pr/%s/receive" % pr_id, data=data,
                           content_type="multipart/form-data")

        def atts():
            conn = get_db()
            try:
                return [dict(r) for r in conn.execute(
                    "SELECT filename, content_type, size, uploaded_by FROM pr_attachments "
                    "WHERE pr_id=? ORDER BY id", (pr_id,)).fetchall()]
            finally:
                conn.close()

        r = post(("IMG_0001.HEIC", JPEG))
        check(r.status_code == 302, "receipt with a photo posts (302)")
        a = atts()
        grn = one("SELECT grn_no FROM pr_grn WHERE pr_id=? ORDER BY id DESC", pr_id)["grn_no"]
        check(len(a) == 1 and a[0]["filename"] == "%s delivery note.jpg" % grn,
              "the photo is filed under its GRN, named by its real type: %r" % a)
        check(a and a[0]["content_type"] == "image/jpeg" and a[0]["uploaded_by"] == "store",
              "stored as image/jpeg, uploaded by the storekeeper")

        post(("note.jpg", b"MZ\x90\x00 an executable"))
        check(len(atts()) == 1, "a non-image named .jpg is refused")
        post(("big.jpg", JPEG + b"\x00" * (3 * 1024 * 1024)))
        check(len(atts()) == 1, "a photo over 3 MB is refused")
        check(abs(float(one("SELECT received_qty FROM pr_items WHERE id=?", li)["received_qty"]) - 6) < 1e-6,
              "a refused photo never loses its receipt (2+2+2 booked)")
        post(("n.jpg", JPEG), qty="")
        check(len(atts()) == 1, "no photo is attached without a booked receipt")
        r = post(("n.jpg", JPEG), csrf=False)
        check(r.status_code in (302, 400) and len(atts()) == 1, "no CSRF token, nothing attached")
        check(abs(float(one("SELECT received_qty FROM pr_items WHERE id=?", li)["received_qty"]) - 6) < 1e-6,
              "and nothing received")
        post(("p.png", PNG))
        a = atts()
        check(len(a) == 2 and a[-1]["content_type"] == "image/png" and a[-1]["filename"].endswith(".png"),
              "a PNG is kept as PNG")


def main():
    test_pure()
    test_js_mirror()
    test_http()
    print("\nRESULT: " + ("ALL GREEN" if not FAILS else "%d FAILED" % len(FAILS)))
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
