"""Request list "Waiting for": the STAGE only, never the people who may sign it.

Run: python -m app.approvals.tests_list_waiting
"""
import os
import sys
import tempfile
from pathlib import Path

OK = [True]


def chk(label, cond, extra=""):
    OK[0] &= bool(cond)
    print(("  PASS  " if cond else "  FAIL  ") + label
          + ((" | " + str(extra)[:300]) if extra else ""))


def run():
    os.environ["TC_ENV"] = "development"
    os.environ.pop("DATABASE_URL", None)
    os.environ.pop("TC_DATABASE_URL", None)
    os.environ["TC_AUTO_TICKET_ENABLED"] = "false"
    with tempfile.TemporaryDirectory(prefix="list_wait_", ignore_cleanup_errors=True) as tmp:
        import config
        config.Config.DB_PATH = Path(tmp) / "test.db"
        config.Config.DATABASE_URL = ""
        config.Config.UPLOAD_DIR = Path(tmp) / "uploads"
        from app import create_app
        app = create_app()
        from app.db import get_db
        from app.approvals import services as svc
        from werkzeug.security import generate_password_hash

        with app.app_context():
            conn = get_db()
            try:
                users = {}
                # Several store signers: the old cell listed every one of them.
                for name, role, full in (("req", "normal_user", "LW Requester"),
                                         ("buyer", "purchasing_manager", "LW Buyer"),
                                         ("st1", "storekeeper", "LW Signer One"),
                                         ("st2", "storekeeper", "LW Signer Two"),
                                         ("st3", "warehouse_manager", "LW Signer Three")):
                    username = "lwait_" + name
                    conn.execute(
                        "INSERT INTO users (username,password_hash,full_name,role,"
                        "is_active,created_at) VALUES (?,?,?,?,1,'2026-01-01')",
                        (username, generate_password_hash("x"), full, role))
                    users[name] = dict(conn.execute(
                        "SELECT * FROM users WHERE username=?", (username,)).fetchone())
                conn.commit()
            finally:
                conn.close()

            ids = {}
            for state in ("sign", "nobody", "hold", "requester", "approved"):
                pid, _ = svc.create_pr(
                    {"title": "lw " + state, "department": "Maintenance", "currency": "EGP"},
                    [{"item": "Bearing 6205", "qty": 2, "unit": "Pcs", "unit_price": 0}],
                    users["req"], submit=True, priced=False)
                ids[state] = pid
            c = get_db()
            # priced, so the money gate below is what decides whether 4,321 shows
            # (an UNPRICED request shows "Not priced yet" whatever its total)
            c.execute("UPDATE pr_requests SET total=4321, pricing_status='priced' WHERE id IN (%s)"
                      % ",".join(str(i) for i in ids.values()))
            c.execute("UPDATE pr_steps SET stage='item_control', assignee=NULL WHERE pr_id=? "
                      "AND status='pending' AND seq=(SELECT current_seq FROM pr_requests WHERE id=?)",
                      (ids["nobody"], ids["nobody"]))
            c.execute("UPDATE pr_requests SET hold_reason='budget' WHERE id=?", (ids["hold"],))
            c.execute("UPDATE pr_requests SET status='rejected' WHERE id=?", (ids["requester"],))
            c.execute("UPDATE pr_requests SET status='approved' WHERE id=?", (ids["approved"],))
            c.commit()
            c.close()

            prs = [p for p in svc.list_prs() if p["id"] in ids.values()]
            w = svc.waiting_on(prs)
            ws = w.get(ids["sign"], {})
            chk("pending request waits on a stage", ws.get("kind") == "sign" and ws.get("stages"), ws)
            chk("waiting_on still names the signers for /my-work",
                "LW Signer One" in ws.get("who", []), ws)
            chk("each stage once", len(ws["stages"]) == len({k for k, _ in ws["stages"]}), ws)
            chk("unsignable rung -> nobody", w.get(ids["nobody"], {}).get("kind") == "nobody",
                w.get(ids["nobody"]))
            chk("hold / requester kinds unchanged",
                w.get(ids["hold"], {}).get("kind") == "hold"
                and w.get(ids["requester"], {}).get("kind") == "requester")
            stage_key = ws["stages"][0][0]
            # Sort by "Waiting for": pending in ladder order, then hold, requester, the rest.
            from app.approvals import constants as C
            got = [p["id"] for p in svc.list_prs(sort="waiting") if p["id"] in ids.values()]
            pend = sorted(("sign", "nobody"), key=lambda k: (
                C.LADDER_RANK.index(stage_key if k == "sign" else "item_control"), -ids[k]))
            want = [ids[k] for k in pend + ["hold", "requester", "approved"]]
            chk("sort by waiting: ladder order, then hold, requester, closed", got == want, (got, want))

        def row(html, pid):
            i = html.find('class="pl-link nw" href="/procurement/pr/%d"' % pid)
            return html[i:html.find("</tr>", i)] if i >= 0 else ""

        for who in ("buyer", "req", "st1"):   # st1: a viewer the money gate may hide
            cl = app.test_client()
            with cl.session_transaction() as session:
                session["uid"] = users[who]["id"]
                session["ep"] = 0
            r = cl.get("/procurement/list")
            html = r.get_data(as_text=True)
            chk("%s list opens" % who, r.status_code == 200, r.status_code)
            chk("%s every row is a real link" % who, all(row(html, p) for p in ids.values()))
            chk("%s pending row shows the stage chip" % who,
                'data-i18n="proc.analytics.stg.%s"' % stage_key in row(html, ids["sign"]),
                row(html, ids["sign"]))
            rows = "".join(row(html, p) for p in ids.values())
            chk("%s no signer username or name in any row" % who,
                not any(s in rows for s in ("lwait_st", "LW Signer", "lwait_buyer", "Storekeeper")))
            chk("%s nobody state in the critical colour" % who,
                'class="pl-nobody" data-i18n="proc.waiting_nobody"' in row(html, ids["nobody"])
                and 'data-i18n="proc.analytics.stg.item_control"' in row(html, ids["nobody"]))
            chk("%s Waiting-for header sorts" % who, "sort=waiting" in html)
            chk("%s on hold" % who, 'data-i18n="proc.waiting_hold"' in row(html, ids["hold"]))
            chk("%s back with the requester, no name in the chip" % who,
                '<span class="tag" data-i18n="proc.waiting_requester">Requester</span>'
                in row(html, ids["requester"]))
            chk("%s approved row waits on nobody" % who,
                'pl-wait is-none' in row(html, ids["approved"]))
            with app.app_context():
                gate = svc.money_views(users[who], prs)
            for pid in ids.values():
                seen = "4,321" in row(html, pid)
                chk("%s money gate row %d (%s)" % (who, pid, bool(gate.get(pid))),
                    seen == bool(gate.get(pid))
                    and (("is-nil" in row(html, pid)) != seen))
            # A filter that matches nothing says so; it must not claim the register is empty.
            html = cl.get("/procurement/list?q=zzznomatch").get_data(as_text=True)
            chk("%s filtered empty state" % who,
                'data-i18n="proc.flt.none"' in html and 'data-i18n="proc.none"' not in html)
            chk("%s title is a bidi island" % who,
                'class="pl-title" dir="auto"' in row(cl.get("/procurement/list").get_data(as_text=True), ids["sign"]))
        with app.app_context():
            c = get_db()
            c.execute("UPDATE pr_requests SET pricing_status='unpriced' WHERE id=?", (ids["sign"],))
            c.commit()
            c.close()
        cl = app.test_client()
        with cl.session_transaction() as session:
            session["uid"] = users["buyer"]["id"]
            session["ep"] = 0
        r_ = row(cl.get("/procurement/list").get_data(as_text=True), ids["sign"])
        chk("an unpriced request says 'Not priced yet', never its total",
            'data-i18n="proc.q.unpriced"' in r_ and "4,321" not in r_, r_)
        print("\n" + ("RESULT: ALL GREEN" if OK[0] else "RESULT: FAILURES ABOVE"))
        return OK[0]


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
