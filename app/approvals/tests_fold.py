# -*- coding: utf-8 -*-
"""The request page folds: what the reader must act on is open, the rest is one line.

Owner, 2026-12-23: the page ran to nine laptop screens on a seven-line request.

    python -m app.approvals.tests_fold
"""
import re
import sys
from html.parser import HTMLParser

from app.approvals.tests_reminder_emails import _app

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

PASS = []


def ok(label, cond, info=""):
    PASS.append(bool(cond))
    print(("  PASS  " if cond else "  FAIL  ") + label + ("" if cond else "  -> %r" % (info,)))


class Nest(HTMLParser):
    """Every <details>/<div> closed in order: a wrong close would swallow the sections after it."""
    def __init__(self):
        super().__init__()
        self.st, self.bad = [], []

    def handle_starttag(self, tag, attrs):
        if tag in ("div", "details", "form", "table", "section"):
            self.st.append((tag, self.getpos()[0]))

    def handle_endtag(self, tag):
        if tag in ("div", "details", "form", "table", "section"):
            if not self.st or self.st[-1][0] != tag:
                self.bad.append((tag, self.getpos()[0], self.st[-1:]))
            else:
                self.st.pop()


def folds(html):
    return {m.group(1): " open" in m.group(0) for m in re.finditer(r'<details[^>]*data-fold="(\w+)"[^>]*>', html)}


def nested(html):
    n = Nest()
    n.feed(html)
    return n.bad + n.st


def run():
    app = _app()
    from flask import g
    app.before_request(lambda: g.pop("user", None) and None)
    with app.app_context():
        from app.db import get_db
        from app.approvals import services as svc, constants as C
        conn = get_db()
        conn.execute("UPDATE users SET is_active=0")
        who = {}
        for st, role in [(s, "storekeeper" if s == "warehouse" else sorted(r)[0])
                         for s, r in C.STAGE_ROLES.items()] + [("req", "normal_user")]:
            u = "fd_" + st
            conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, email, "
                         "lang_pref, created_at) VALUES (?,'x',?,?,1,?,'en','2026-01-01')",
                         (u, u, role, u + "@example.test"))
            who[st] = {"username": u, "role": role, "id": conn.execute(
                "SELECT id FROM users WHERE username=?", (u,)).fetchone()["id"]}
        conn.commit()
        conn.close()

        def q(sql, args=()):
            c = get_db()
            try:
                return [dict(r) for r in c.execute(sql, args).fetchall()]
            finally:
                c.close()

        def make():
            pid = svc.create_pr({"title": "FOLD", "department": "IT", "currency": "EGP"},
                                [{"item": "FOLD-A", "qty": 100, "unit_price": 5000},
                                 {"item": "FOLD-B", "qty": 1, "unit_price": 10}],
                                who["req"], submit=True, priced=True)[0]
            return pid

        def move(pid, stage):
            """Sign everything below `stage` (the gates are other tests' business)."""
            c = get_db()
            for s in c.execute("SELECT id, seq, stage FROM pr_steps WHERE pr_id=? AND status='pending' "
                               "ORDER BY seq", (pid,)).fetchall():
                if s["stage"] == stage:
                    c.execute("UPDATE pr_requests SET current_seq=? WHERE id=?", (s["seq"], pid))
                    break
                c.execute("UPDATE pr_steps SET status='approved', approver_user=? WHERE id=?",
                          (who[s["stage"]]["username"], s["id"]))
            c.commit()
            c.close()

        def page(st, pid):
            cl = app.test_client()
            with cl.session_transaction() as s:
                s["uid"], s["ep"], s["_csrf_token"] = who[st]["id"], 0, "tok"
            return cl.get("/procurement/pr/%d" % pid).get_data(as_text=True)

        conn = get_db()
        conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, lang_pref, created_at) "
                     "VALUES ('fd_sa','x','fd_sa','super_admin',1,'en','2026-01-01')")
        who["sa"] = {"username": "fd_sa", "role": "super_admin",
                     "id": conn.execute("SELECT id FROM users WHERE username='fd_sa'").fetchone()["id"]}
        conn.commit()
        conn.close()

        a = make()
        move(a, "purchasing")
        svc.send_back(a, 1, "count again", who["purchasing"])
        f = folds(page("warehouse", a))
        ok("the store's own form is open, the same lines below it are not", f.get("whwork") and not f["items"], f)
        f = folds(page("req", a))
        ok("nobody else sees the form; the lines and the ladder are open", "whwork" not in f and f["items"] and f["ladder"], f)
        move(a, "cfo")
        svc.send_back(a, [r["seq"] for r in q("SELECT seq FROM pr_steps WHERE pr_id=? AND stage='purchasing'", (a,))][0],
                      "too dear", who["cfo"])
        html = {st: page(st, a) for st in ("purchasing", "sa", "req", "cfo")}
        f = folds(html["purchasing"])
        ok("Purchasing: pricing and quotes open, the repeated lines shut", f["pricing"] and f["quotes"] and not f["items"], f)
        ok("and that line says why", "proc.fold.same_above" in html["purchasing"])
        c = get_db()
        c.execute("UPDATE pr_items SET photo_att_id=1 WHERE pr_id=? AND item='FOLD-A'", (a,))
        c.commit()
        f = page("purchasing", a)
        ok("a photo is only in the lines: they stay open for Purchasing too",
           folds(f)["items"] and "proc.fold.same_above" not in f)
        c.execute("UPDATE pr_items SET photo_att_id=NULL WHERE pr_id=?", (a,))
        c.commit()
        c.close()
        f = folds(html["sa"])
        ok("super admin: the pricing form shut, the lines open", not f["pricing"] and f["items"], f)
        ok("signatures are one line for everyone", not any(folds(h)["sigs"] for h in html.values()))
        move(a, "cfo")
        f = folds(page("cfo", a))
        ok("the signer reads lines and quotes without a click", f["items"] and f["quotes"], f)
        c = get_db()
        c.execute("UPDATE pr_steps SET status='approved' WHERE pr_id=?", (a,))
        c.execute("UPDATE pr_requests SET status='po_issued', po_no='PO-FOLD' WHERE id=?", (a,))
        c.commit()
        c.close()
        html.update({"done_" + st: page(st, a) for st in ("sa", "req", "warehouse", "purchasing")})
        f = folds(html["done_sa"])
        ok("fully approved: ladder, quotes and documents shut", not (f["ladder"] or f["quotes"] or f["docs"]), f)
        ok("the store finds the receive form open", folds(html["done_warehouse"])["receive"])
        ok("Purchasing finds it one click away", folds(html["done_purchasing"])["receive"] is False)
        for st, h in html.items():
            ok("tags close in order: " + st, not nested(h), nested(h)[:3])
        for i in ("prItems", "prQuotes", "prDocs"):
            ok("one #%s on the page" % i, html["purchasing"].count('id="%s"' % i) == 1)
    n = len(PASS)
    print("\n%d/%d passed" % (sum(PASS), n))
    return all(PASS)


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
