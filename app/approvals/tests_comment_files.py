# -*- coding: utf-8 -*-
"""Files on request comments (owner 2026-12-15). Throwaway SQLite DB.

    python -m app.approvals.tests_comment_files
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

PASS = []
PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00"
       b"\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00"
       b"\x00\x00\x00IEND\xaeB`\x82")


def ok(label, cond, info=""):
    PASS.append(bool(cond))
    print(("  PASS  " if cond else "  FAIL  ") + label + ("" if cond else "  -> %r" % (info,)))


def run():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    os.environ.setdefault("TC_ENV", "development")
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="cmf_"), "c.db")
    config.Config.DATABASE_URL = ""
    config.Config.SMTP_HOST = ""
    from app import create_app
    from app.approvals import services as svc
    svc.wh_fields_missing = lambda items: []
    app = create_app()
    with app.app_context():
        from flask import g
        from app.db import get_db
        from app.approvals import vendors as V

        conn = get_db()
        for u, role in (("cf_req", "executive_viewer"), ("cf_out", "executive_viewer"),
                        ("cf_buy", "procurement_officer"), ("cf_store", "storekeeper")):
            conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, "
                         "created_at) VALUES (?,?,?,?,1,'2026-01-01')", (u, "x", u.upper(), role))
        conn.commit()
        U = {r["username"]: dict(r) for r in conn.execute(
            "SELECT * FROM users WHERE username LIKE 'cf_%'")}
        conn.close()
        req, out = U["cf_req"], U["cf_out"]

        def q(sql, a=()):
            c = get_db()
            try:
                return [dict(r) for r in c.execute(sql, a).fetchall()]
            finally:
                c.close()

        svc.set_budget("IT", 10000000)
        pid, _ = svc.create_pr({"title": "Toner", "department": "IT", "currency": "EGP"},
                               [{"item": "Toner", "unit": "Pcs", "qty": 2, "unit_price": 0}],
                               req, submit=False, priced=False)
        good, msg = svc.submit_pr(pid, req)
        assert good, msg

        print("\n--- service -------------------------------------------------")
        ok("empty comment refused", V.add_comment(pid, "  ", req) == (False, "comment_required"))
        ok("a file alone is a comment", V.add_comment(pid, "", req, files=[("spec.pdf", "application/pdf", PDF)]) == (True, ""))
        ok("text + 2 files", V.add_comment(pid, "see photos", req,
                                           files=[("a.png", "image/png", PNG), ("b.pdf", "application/pdf", PDF)]) == (True, ""))
        ok("4 files refused", V.add_comment(pid, "x", req, files=[("a.pdf", "", PDF)] * 4)[1] == "comment_files_many")
        ok(".exe refused", V.add_comment(pid, "x", req, files=[("run.exe", "", b"MZ")])[1] == "comment_file_type")
        ok("over 3 MB refused", V.add_comment(pid, "x", req,
                                              files=[("big.pdf", "", b"0" * (V.MAX_DOC + 1))])[1] == "comment_file_large")
        ok("nothing stored by a refused post", len(q("SELECT * FROM pr_comments WHERE pr_id=?", (pid,))) == 2)
        rows = V.list_comments(pid)
        ok("newest comment carries its 2 files in order",
           [f["filename"] for f in rows[0]["files"]] == ["a.png", "b.pdf"], rows[0]["files"])
        ok("list never carries the bytes", all("content_b64" not in f for r in rows for f in r["files"]))
        ok("file-only comment has an empty body + 1 file", rows[1]["body"] == "" and len(rows[1]["files"]) == 1)
        n = q("SELECT message FROM notifications WHERE title LIKE 'New comment on%' ORDER BY id DESC")
        ok("notification marks the files", any("📎 2" in r["message"] for r in n), n[:2])
        ok("outsider cannot comment", V.add_comment(pid, "hi", out, files=[("a.pdf", "", PDF)])[1] == "comment_forbidden")

        print("\n--- who may open ---------------------------------------------")
        f_req = rows[0]["files"][0]
        ok("no money view: not someone else's file", not V.comment_file_open(U["cf_store"], f_req, ""))
        ok("no money view: own file", V.comment_file_open(U["cf_store"], dict(f_req, uploaded_by="cf_store"), ""))
        ok("with the money view: may", V.comment_file_open(U["cf_buy"], f_req, "full"))
        steps = q("SELECT * FROM pr_steps WHERE pr_id=?", (pid,))
        prr = q("SELECT * FROM pr_requests WHERE id=?", (pid,))[0]
        ok("storekeeper has no money view on it", svc.money_view(U["cf_store"], prr, steps) == "")
        trail = q("SELECT detail FROM pr_events WHERE pr_id=? AND action='comment'", (pid,))
        ok("audit trail carries the count, never the names",
           any("[2 file(s)]" in r["detail"] for r in trail) and not any("a.png" in r["detail"] for r in trail), trail)

        print("\n--- pages -----------------------------------------------------")
        def client(user):
            c = app.test_client()
            with c.session_transaction() as s:
                s["uid"] = user["id"]
                s["ep"] = 0
            return c
        cl = client(req)
        g.pop("user", None)
        html = cl.get("/procurement/pr/%d" % pid).get_data(as_text=True)
        ok("form posts files (multipart)", 'enctype="multipart/form-data"' in html and 'name="files"' in html)
        ok("file chip links to the viewer", "/procurement/comment-file/%d?view=1" % f_req["id"] in html)
        g.pop("user", None)
        r = cl.get("/procurement/comment-file/%d?download=1" % f_req["id"])
        ok("requester opens it", r.status_code == 200 and r.data == PNG, r.status_code)
        g.pop("user", None)
        r = client(out).get("/procurement/comment-file/%d?download=1" % f_req["id"])
        ok("outsider gets 403", r.status_code in (302, 403), r.status_code)
        g.pop("user", None)
        ok("missing file is 404", cl.get("/procurement/comment-file/999999").status_code == 404)
        sk = client(U["cf_store"])
        g.pop("user", None)
        r = sk.get("/procurement/comment-file/%d?download=1" % f_req["id"])
        ok("storekeeper cannot open a requester's file", r.status_code == 403, r.status_code)
        g.pop("user", None)
        html = sk.get("/procurement/pr/%d" % pid).get_data(as_text=True)
        ok("storekeeper sees a locked chip without the name",
           "proc.cm.locked" in html and ">a.png<" not in html
           and "/procurement/comment-file/" not in html, "proc.cm.locked" in html)
        with cl.session_transaction() as s:
            tok = s.get("_csrf_token")
        g.pop("user", None)
        r = cl.post("/procurement/pr/%d/comment" % pid, content_type="multipart/form-data",
                    data={"_csrf": tok, "body": "quote attached",
                          "files": [(io.BytesIO(PDF), "quote.pdf"), (io.BytesIO(PNG), "pic.png")]})
        ok("POST with files redirects to the thread", r.status_code == 302 and "#prComments" in r.headers["Location"])
        last = V.list_comments(pid)[0]
        ok("POST stored the text and both files",
           last["body"] == "quote attached" and [f["filename"] for f in last["files"]] == ["quote.pdf", "pic.png"], last)
        g.pop("user", None)
        r = cl.post("/procurement/pr/%d/comment" % pid, content_type="multipart/form-data",
                    data={"_csrf": tok, "body": "", "files": [(io.BytesIO(b""), "")]})
        ok("POST with nothing stores nothing", len(q("SELECT * FROM pr_comments WHERE pr_id=?", (pid,))) == 3)

    print("\n%d/%d passed" % (sum(PASS), len(PASS)))
    return all(PASS)


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
