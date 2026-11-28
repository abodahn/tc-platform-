# -*- coding: utf-8 -*-
"""Unusual quantity (qtyflag.py): a line far above what THIS department usually
asks for, for the SAME item, is marked for its signers — with the numbers.

Covers: the two thresholds and the admin knobs, the minimum-sample floor, a
unit mismatch, rejected/cancelled/other-department/own-request history left
out, the JSON endpoint's auth and payload, the chip + header count + details on
the request page, and that no price from history ever reaches either surface.

    python -m app.approvals.tests_qtyflag
"""
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

SECRET_PRICE = 98765.43          # on every history line; must never be printed


def _app():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    os.environ.setdefault("TC_ENV", "development")
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="qtyflag_"), "q.db")
    os.environ.pop("DATABASE_URL", None)
    from app import create_app
    return create_app()


def _ts(days_ago):
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")


_N = [0]


def _hist(conn, dept, item, qty, *, unit="Pcs", status="closed", days_ago=30, item_id=None):
    """One earlier request with one line, inserted directly so its date and
    status are exactly what the case needs."""
    _N[0] += 1
    no = "PR-QF-%04d" % _N[0]
    conn.execute("INSERT INTO pr_requests (pr_no, title, requester, department, status, "
                 "created_at, submitted_at, is_active) VALUES (?,?,?,?,?,?,?,1)",
                 (no, "hist", "qf.hist", dept, status, _ts(days_ago), _ts(days_ago)))
    pid = conn.execute("SELECT id FROM pr_requests WHERE pr_no=?", (no,)).fetchone()["id"]
    conn.execute("INSERT INTO pr_items (pr_id, seq, item, unit, qty, unit_price, est_cost, item_id) "
                 "VALUES (?,1,?,?,?,?,?,?)",
                 (pid, item, unit, qty, SECRET_PRICE, SECRET_PRICE * qty, item_id))
    return pid


def run():
    app = _app()
    from flask import g
    app.before_request(lambda: g.pop("user", None) and None)
    checks = []

    def ok(name, cond):
        checks.append(name)
        assert cond, name

    with app.app_context():
        from app.db import get_db
        from app.approvals import services as svc, qtyflag as QF

        c = get_db()
        # Gloves, Sewing: 4 requests of 100/120/110/130 in different months.
        for q, d in ((100, 40), (120, 80), (110, 120), (130, 200)):
            _hist(c, "Sewing", "Nitrile gloves", q, days_ago=d)
        # Noise that must NOT count.
        _hist(c, "Sewing", "Nitrile gloves", 5000, status="rejected", days_ago=10)
        _hist(c, "Sewing", "Nitrile gloves", 5000, status="cancelled", days_ago=12)
        _hist(c, "Sewing", "Nitrile gloves", 5000, status="pending", days_ago=14)
        _hist(c, "Cutting", "Nitrile gloves", 5000, days_ago=15)        # other dept
        _hist(c, "Sewing", "Nitrile gloves", 5000, days_ago=400)        # > 12 months
        # Only 2 earlier requests: below the sample floor.
        _hist(c, "Sewing", "Chalk", 10, days_ago=20)
        _hist(c, "Sewing", "Chalk", 10, days_ago=50)
        # History only in another unit.
        for d in (20, 60, 90):
            _hist(c, "Sewing", "Thread cone", 4, unit="Box", days_ago=d)
        # Catalogue item: matched by id even though the line text differs.
        c.execute("INSERT INTO proc_items (code, name, active) VALUES ('QF-1','Needle DBx1',1)")
        iid = c.execute("SELECT id FROM proc_items WHERE code='QF-1'").fetchone()["id"]
        for q, d in ((20, 30), (25, 70), (30, 100)):
            _hist(c, "Sewing", "needles (old text)", q, days_ago=d, item_id=iid)
        c.commit()

        def one(dept, item, qty, unit="Pcs", **kw):
            return QF.assess(c, dept, [{"item": item, "unit": unit, "qty": qty, **kw}])[0]

        # median 115, busiest month 130 -> threshold max(345, 260) = 345
        r = one("Sewing", "Nitrile gloves", 500)
        ok("flags 500 against a usual 115", r["status"] == "flag")
        ok("median excludes rejected/cancelled/pending/other dept/old",
           r["n"] == 4 and r["median"] == 115 and r["max_month"] == 130)
        ok("threshold is max(3 x median, 2 x busiest month)", r["threshold"] == 345)
        ok("just under the threshold is not flagged",
           one("Sewing", "Nitrile gloves", 345)["status"] == "ok")
        ok("name is normalised (case / spaces)",
           one(" sewing ", "  NITRILE   gloves ", 500)["status"] == "flag")
        ok("other department has its own baseline (none here)",
           one("Cutting", "Nitrile gloves", 500)["status"] == "few")
        ok("unknown item -> no history, no flag",
           one("Sewing", "Unobtainium", 10 ** 6)["status"] == "none")
        ok("below min samples -> no flag", one("Sewing", "Chalk", 10 ** 6)["status"] == "few")
        ok("unit mismatch -> no flag",
           one("Sewing", "Thread cone", 10 ** 6, unit="Pcs")["status"] == "unit_mismatch")
        ok("same unit compares", one("Sewing", "Thread cone", 100, unit="Box")["status"] == "flag")
        ok("catalogue id matched across differing text",
           one("Sewing", "Needles new text", 200, item_id=iid)["status"] == "flag"
           and one("Sewing", "Needles new text", 200, item_id=iid)["n"] == 3)
        ok("recent list carries no price",
           all(set(h) == {"pr_no", "date", "qty"} for h in r["recent"]))

        # Knobs: admin-editable, bounded.
        ok("knob saved", svc.set_setting("qtyflag_median_x", "5")[0])
        ok("raising the multiplier clears the flag",
           one("Sewing", "Nitrile gloves", 500)["status"] == "ok")
        ok("min samples floor is enforced", svc.set_setting("qtyflag_min_samples", "1")[1] == "out_of_range")
        svc.set_setting("qtyflag_min_samples", "2")
        ok("lower sample floor lets 2 requests count",
           one("Sewing", "Chalk", 10 ** 6)["status"] == "flag")
        svc.reset_setting("qtyflag_median_x")
        svc.reset_setting("qtyflag_min_samples")

        class Counting:                     # counts round trips through assess()
            def __init__(self, conn):
                self.conn, self.n = conn, 0

            def execute(self, *a):
                self.n += 1
                return self.conn.execute(*a)
        cc = Counting(c)
        QF.assess(cc, "Sewing", [{"item": "Nitrile gloves", "unit": "Pcs", "qty": 500},
                                 {"item": "Chalk", "unit": "Pcs", "qty": 9}])
        ok("two queries per assess, however many lines (%d)" % cc.n, cc.n == 2)
        c.close()

        from flask import render_template_string
        with app.test_request_context():
            big = render_template_string(
                "{% include 'approvals/_qtyflag_line.html' %}", it={"id": 1, "unit": "Pcs"},
                qty_flag_recent=True, qty_flags={1: {
                    "status": "flag", "qty": 1500000.0, "median": 1234567.0, "n": 4,
                    "threshold": 3703701.0, "max_month": 2500000.5,
                    "recent": [{"pr_no": "PR-X", "date": "2026-01-01", "qty": 250000.0}]}})
        ok("large quantities print as plain digits",
           "1,500,000" in big and "1,234,567" in big and "2,500,000.5" in big
           and "250,000" in big and "e+" not in big)

        # The request under review: raised by a plain requester, Sewing, 500 gloves.
        c = get_db()
        c.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at) "
                  "VALUES ('qf.req','x','QF Req','normal_user',1,'2026-01-01')")
        c.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, created_at) "
                  "VALUES ('qf.desk','x','QF Desk','itsm_user',1,'2026-01-01')")
        c.commit()
        req = dict(c.execute("SELECT id, username, role, session_epoch FROM users "
                             "WHERE username='qf.req'").fetchone())
        desk = dict(c.execute("SELECT id, session_epoch FROM users WHERE username='qf.desk'").fetchone())
        admin = dict(c.execute("SELECT id, session_epoch FROM users WHERE role='super_admin' "
                               "AND is_active=1 ORDER BY id LIMIT 1").fetchone())
        c.close()
        pr_id, _ = svc.create_pr({"title": "Gloves", "department": "Sewing"},
                                 [{"item": "Nitrile gloves", "qty": 500, "unit": "Pcs", "unit_price": 0},
                                  {"item": "Nitrile gloves", "qty": 100, "unit": "Pcs", "unit_price": 0},
                                  {"item": "Chalk", "qty": 999, "unit": "Pcs", "unit_price": 0}],
                                 {"username": req["username"], "id": req["id"]},
                                 submit=True, priced=False)
        c = get_db()
        flags = QF.for_pr(c, svc.get_pr(pr_id)["pr"], svc.get_pr(pr_id)["items"])
        c.close()
        ok("own request excluded and only the 500 line flagged",
           sorted(r["status"] for r in flags.values()) == ["few", "flag", "ok"])

    def login(cl, u):
        with cl.session_transaction() as s:
            s["uid"] = u["id"]
            s["ep"] = u["session_epoch"] or 0

    q = "/procurement/api/qty-check?department=Sewing&item=Nitrile+gloves&unit=Pcs&qty=500"
    with app.test_client() as cl:
        ok("endpoint: anonymous is sent to login", cl.get(q).status_code in (301, 302))
    with app.test_client() as cl:
        login(cl, desk)
        _r = cl.get(q)
        ok("endpoint: a user without proc_create is refused (%s)" % _r.status_code, _r.status_code in (302, 403) and not _r.is_json)
    with app.test_client() as cl:
        login(cl, req)
        r = cl.get(q)
        ok("endpoint: requester gets 200", r.status_code == 200)
        d = r.get_json()
        ok("endpoint: flag with numbers", d["status"] == "flag" and d["median"] == 115 and d["n"] == 4)
        body = r.get_data(as_text=True)
        ok("endpoint: aggregates only (no PR numbers, no prices)",
           "PR-QF" not in body and "98765" not in body and "recent" not in d)
        d = cl.get("/procurement/api/qty-check?department=Sewing&item=Nitrile+gloves"
                   "&unit=Box+(24)&qty=20").get_json()
        ok("endpoint: pack unit converted to pieces before comparing",
           d["status"] == "flag" and d["qty"] == 480)
        ok("endpoint: says which unit it compared in", d.get("unit") == "Pcs")
        ok("endpoint: no history -> no flag",
           cl.get("/procurement/api/qty-check?department=Sewing&item=Nope&unit=Pcs&qty=9").get_json()
           ["status"] == "none")

        # The requester's own page: chip + count, but not other people's PR numbers.
        html = cl.get("/procurement/pr/%d" % pr_id).get_data(as_text=True)
        ok("requester page: chip shown", 'data-i18n="qtyflag.chip"' in html)
        ok("requester page: no list of other requests", "PR-QF" not in html)
        ok("requester page: no history price", "98765" not in html)

    with app.test_client() as cl:
        login(cl, admin)
        html = cl.get("/procurement/pr/%d" % pr_id).get_data(as_text=True)
        ok("signer page: exactly one chip", html.count('data-i18n="qtyflag.chip"') == 1)
        ok("signer page: header count", 'data-i18n="qtyflag.head_one"' in html)
        ok("signer page: numbers in the chip",
           re.search(r"<bdi>500</bdi>.*?<bdi>115</bdi>.*?<bdi>4</bdi>", html, re.S) is not None)
        ok("signer page: last requests listed", "PR-QF-0001" in html)
        # The page itself may show prices to a full-money viewer (the existing
        # "last order" line); the qtyflag blocks never do.
        qf_html = "".join(re.findall(r'<details class="qf">.*?</details>', html, re.S))
        ok("signer page: no price inside the qtyflag block", qf_html and "98765" not in qf_html)
        new = cl.get("/procurement/new").get_data(as_text=True)
        ok("form wires the check", "api/qty-check" in new and "li-qtyflag" in new)
        ok("form note shows the compared unit", "d.unit" in new and "fmtN(d.median)" in new)

    import json
    root = Path(__file__).resolve().parents[2]
    used = set(re.findall(r"(?<=[\"'])qtyflag\.[a-z_0-9]+", html + new))
    for lg in ("en", "ar", "tr"):
        d = json.loads((root / "app" / "static" / "i18n" / (lg + ".json")).read_text("utf-8"))
        miss = sorted(k for k in used if k not in d)
        ok("i18n %s has every qtyflag key used (%s)" % (lg, miss), not miss)

    print("PASS: unusual quantity — %d checks" % len(checks))
    return True


if __name__ == "__main__":
    run()
