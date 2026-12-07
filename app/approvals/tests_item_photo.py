# -*- coding: utf-8 -*-
"""A photo on every request line.

The requester attaches a photo of the item to each line of the request form.
Covers: the form renders one photo input per line, create with photos (a blank
row in between does not shift them), real image bytes only, the 3 MB limit, a
refused photo never loses the request, an edit keeps an untouched photo,
replace, remove, a replaced/removed/dropped photo is kept as evidence, photos do
not count as files in the fast-sign report, the request page shows
the thumbnail, and only someone who may open the request can open the photo.

    python -m app.approvals.tests_item_photo
"""
import io
import os
import sys
import tempfile
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

ROOT = Path(__file__).resolve().parents[2]
FAILS = []

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def check(cond, label):
    print(("  PASS  " if cond else "  FAIL  ") + label)
    if not cond:
        FAILS.append(label)


def _app():
    sys.path.insert(0, str(ROOT))
    os.environ.setdefault("TC_ENV", "development")
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(), "itemphoto.db")
    os.environ.pop("DATABASE_URL", None)
    from app import create_app
    return create_app()


def main():
    app = _app()
    with app.app_context():
        from flask import g
        from app.db import get_db
        from werkzeug.security import generate_password_hash

        def q(sql, *args):
            conn = get_db()
            try:
                return [dict(r) for r in conn.execute(sql, args).fetchall()]
            finally:
                conn.close()

        conn = get_db()
        try:
            for name, role in (("ph_owner", "normal_user"), ("ph_other", "normal_user"),
                               ("ph_store", "storekeeper")):
                conn.execute("INSERT INTO users (username,password_hash,full_name,role,"
                             "is_active,created_at) VALUES (?,?,?,?,1,'2026-01-01')",
                             (name, generate_password_hash("x"), name, role))
            conn.commit()
        finally:
            conn.close()

        cl = app.test_client()
        tok = "t" * 64

        def login(username):
            u = q("SELECT * FROM users WHERE username=?", username)[0]
            g.pop("user", None)
            with cl.session_transaction() as s:
                s.clear()
                s.update({"uid": u["id"], "ep": u.get("session_epoch") or 0,
                          "username": u["username"], "role": u["role"], "_csrf_token": tok})

        def flashes():
            with cl.session_transaction() as s:
                return " ".join(m for _c, m in s.pop("_flashes", []))

        def form(lines, **extra):
            """lines: (description, photo_key, line_id, photo_del, file-or-None)"""
            data = {"_csrf": tok, "title": "Photo test", "department": "Maintenance",
                    "expenditure_kind": "opex", "action": "draft",
                    "item[]": [], "description[]": [], "unit[]": [], "qty[]": [],
                    "line_id[]": [], "photo_key[]": [], "photo_del[]": []}
            for desc, key, lid, dele, f in lines:
                data["item[]"].append("")
                data["description[]"].append(desc)
                data["unit[]"].append("Pcs")
                data["qty[]"].append("1")
                data["line_id[]"].append(str(lid or ""))
                data["photo_key[]"].append(key)
                data["photo_del[]"].append("1" if dele else "")
                if f is not None:
                    data["photo_" + key] = (io.BytesIO(f[1]), f[0])
            data.update(extra)
            return data

        def lines(pid):
            return q("SELECT i.id, i.description, i.photo_att_id, a.content_type, a.filename "
                     "FROM pr_items i LEFT JOIN pr_attachments a ON a.id=i.photo_att_id "
                     "WHERE i.pr_id=? ORDER BY i.seq", pid)

        print("the form")
        login("ph_owner")
        html = cl.get("/procurement/new").get_data(as_text=True)
        check('enctype="multipart/form-data"' in html, "the request form can carry files")
        check('name="photo_key[]"' in html and 'accept="image/*"' in html
              and "js/rcvscan.js" in html, "each line gets a photo input, shrunk by rcvscan.js")

        print("create")
        r = cl.post("/procurement/new", content_type="multipart/form-data", data=form([
            ("Bolt M8", "p1", None, False, ("IMG_1.HEIC", JPEG)),
            ("", "p2", None, False, ("blank.jpg", JPEG)),          # blank row: skipped
            ("Nut M8", "p3", None, False, ("nut.jpg", b"MZ\x90\x00 not an image")),
            ("Washer", "p4", None, False, ("w.png", PNG)),
        ]))
        check(r.status_code == 302, "the request posts (302)")
        pid = q("SELECT id FROM pr_requests WHERE title='Photo test' ORDER BY id DESC")[0]["id"]
        msg = flashes()
        L = lines(pid)
        check([x["description"] for x in L] == ["Bolt M8", "Nut M8", "Washer"],
              "the request is saved with its three lines despite a bad photo")
        check(L[0]["content_type"] == "image/jpeg" and L[0]["filename"].endswith("line 1 photo.jpg"),
              "line 1 photo stored as JPEG under a server-made name: %r" % L[0]["filename"])
        check(L[1]["photo_att_id"] is None, "bad bytes named .jpg are refused")
        check(L[2]["content_type"] == "image/png", "the blank row did not shift line 3's photo")
        check("photo was not attached" in msg and msg.rstrip().endswith("Line: 2"),
              "the refusal names the line: %r" % msg[-80:])

        print("edit")
        ids = [x["id"] for x in L]
        big = ("big.jpg", JPEG + b"\x00" * (3 * 1024 * 1024))
        r = cl.post("/procurement/pr/%s/edit" % pid, content_type="multipart/form-data", data=form([
            ("Bolt M8", "p1", ids[0], False, None),
            ("Nut M8", "p2", ids[1], False, big),
            ("Washer", "p3", ids[2], False, None),
        ]))
        msg = flashes()
        L2 = lines(pid)
        check(r.status_code == 302 and L2[0]["photo_att_id"] == L[0]["photo_att_id"],
              "an edit that does not touch a photo keeps it")
        check(L2[1]["photo_att_id"] is None and "Line: 2" in msg, "a photo over 3 MB is refused and named")
        edit_html = cl.get("/procurement/pr/%s/edit" % pid).get_data(as_text=True)
        check('"photo_att_id": %d' % L[0]["photo_att_id"] in edit_html
              and "/procurement/pr/%s/line/0/photo" % pid in edit_html,
              "the edit form gets each line's saved photo")

        old = L2[0]["photo_att_id"]
        cl.post("/procurement/pr/%s/edit" % pid, content_type="multipart/form-data", data=form([
            ("Bolt M8", "p1", ids[0], False, ("new.png", PNG)),
            ("Nut M8", "p2", ids[1], False, None),
            ("Washer", "p3", ids[2], True, None),
        ]))
        L3 = lines(pid)
        check(L3[0]["photo_att_id"] not in (None, old) and L3[0]["content_type"] == "image/png",
              "replace: the line points at the new photo")
        check(q("SELECT id FROM pr_attachments WHERE id=?", old), "replace: the old photo is kept")
        washer_att = L2[2]["photo_att_id"]
        check(L3[2]["photo_att_id"] is None and q("SELECT id FROM pr_attachments WHERE id=?",
                                                   washer_att), "remove: pointer gone, photo kept")
        from app.approvals import fastsign
        conn = get_db()
        try:
            check(pid not in fastsign._first_file_by_pr(conn, [pid]),
                  "line photos (current or replaced) are not files in the fast-sign report")
        finally:
            conn.close()
        ev = q("SELECT detail FROM pr_events WHERE pr_id=? AND action='attachment'", pid)
        check(any("Removed the photo of line 3" in e["detail"] for e in ev)
              and any(e["detail"].endswith("line 1 photo.png") for e in ev),
              "photo added / removed are in the request's history")

        print("view")
        bolt = L3[0]
        url = "/procurement/pr/%s/line/%s/photo" % (pid, ids[0])
        detail = cl.get("/procurement/pr/%s" % pid).get_data(as_text=True)
        check(url + "?view=1" in detail and url + "?inline=1" in detail and "data-file-view" in detail,
              "the request page shows the line's thumbnail, opening the file viewer")
        r = cl.get(url + "?inline=1")
        check(r.status_code == 200 and r.data == PNG and r.mimetype == "image/png",
              "the owner opens the photo")
        check(cl.get("/procurement/pr/%s/line/%s/photo" % (pid, ids[1])).status_code == 404,
              "a line without a photo has none to open")
        login("ph_other")
        check(cl.get(url + "?inline=1").status_code in (403, 404),
              "someone who cannot see the request cannot open the photo")
        check(cl.get("/procurement/attachment/%s" % bolt["photo_att_id"]).status_code in (403, 404),
              "nor through the documents download")
        other_pid = q("SELECT id FROM pr_requests WHERE id<>? ORDER BY id DESC", pid)
        if other_pid:
            check(cl.get("/procurement/pr/%s/line/%s/photo" % (other_pid[0]["id"], ids[0]))
                  .status_code == 404, "a line is only served under its own request")
        login("ph_store")
        check(cl.get(url + "?inline=1").status_code == 200,
              "a storekeeper who sees every request but no money still sees the photo")

        print("drop a line")
        login("ph_owner")
        cl.post("/procurement/pr/%s/edit" % pid, content_type="multipart/form-data", data=form([
            ("Nut M8", "p1", ids[1], False, None),
            ("Washer", "p2", ids[2], False, None),
        ]))
        check(len(lines(pid)) == 2 and q("SELECT id FROM pr_attachments WHERE id=?",
                                         bolt["photo_att_id"]),
              "a dropped line's photo is kept as evidence")

    print("\nRESULT: " + ("ALL GREEN" if not FAILS else "%d FAILED" % len(FAILS)))
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
