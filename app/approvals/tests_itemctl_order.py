# -*- coding: utf-8 -*-
"""Item control signs after the Procurement Manager (owner, 2026-12-06).
    python -m app.approvals.tests_itemctl_order

Proves:
  * a new request carries Item control after Purchasing and before the Plant
    Director (factory_manager), both rungs of a GM request with a CHM line too;
  * the re-order of open requests (item_control.reorder_open, at the head of
    every escalation pass): a request waiting AT Item control (old order: after
    the store) now waits at the Warehouse Manager, who is prompted, the
    controller's prompt cleared, clocks moved, audited; a request still at the
    store only has its future rungs re-ordered (nobody prompted); two Item
    control rungs move together, department first; a request whose Item control
    is already signed, or that sits after a signed Plant Director, is left
    alone; a held one is re-ordered when the hold is lifted; signed rungs never move;
  * it is idempotent; a request left in the old order later (old instance during
    a deploy) is put right by the next pass; a request rejected in the old order
    and reopened by the super admin comes back in the new order;
  * the re-ordered request then runs to the end in the new order.
"""
import os
import sys
import tempfile
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                            # noqa: BLE001
    pass

REPO = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="itemctl_order_"))
sys.path.insert(0, str(REPO))
os.environ["TC_ENV"] = "development"
os.environ.pop("DATABASE_URL", None)

import config                                             # noqa: E402
config.Config.DB_PATH = TMP / "platform.db"

from app import create_app                                # noqa: E402
from app.approvals import services as _whs  # noqa: E402
_whs.wh_fields_missing = lambda items: []  # fixtures leave lines unclassified; the gate: tests_whclass

app = create_app()
PASS = []


def ok(label, cond, info=""):
    PASS.append(bool(cond))
    print(("  PASS  " if cond else "  FAIL  ") + label + ("" if cond else "  -> %r" % (info,)))


# The order before 2026-12-06: Item control right after the store.
OLD_RANK = ["hr_head", "warehouse", "item_control", "warehouse_manager", "purchasing",
            "factory_manager", "scd", "finance", "control", "cfo", "ceo", "bod"]

with app.app_context():
    from app.db import get_db
    from app.approvals import services as svc
    from app.approvals import constants as C
    from app.approvals import item_control as IC
    from werkzeug.security import generate_password_hash

    conn = get_db()

    def mk(u, role, extra=None):
        conn.execute("INSERT INTO users (username, password_hash, full_name, role, is_active, "
                     "created_at, extra_perms) VALUES (?,?,?,?,1,'2026-01-01',?)",
                     (u, generate_password_hash("x"), "Test " + u, role, extra))
        conn.commit()
        return dict(conn.execute("SELECT * FROM users WHERE username=?", (u,)).fetchone())

    req = mk("o.req", "normal_user")
    store = mk("o.store", "storekeeper")
    whm = mk("o.whm", "warehouse_manager")
    buyer = mk("o.buyer", "purchasing_manager")
    fm = mk("o.fm", "factory_manager")
    padmin = mk("o.padmin", "purchasing_manager", '["proc_admin"]')
    ctl = mk("o.ctl", "maintenance_manager")
    chm = mk("o.chm", "normal_user")
    conn.execute("INSERT INTO proc_items (code, name, unit, category_code, category_name, active) "
                 "VALUES ('00-CHM-0001','Caustic soda','Kg','CHM','Chemicals',1)")
    conn.commit()
    CHM_ID = conn.execute("SELECT id FROM proc_items WHERE code='00-CHM-0001'").fetchone()[0]
    IC.save("general_maintenance", "o.ctl", "", True, padmin)
    IC.save("chemicals_stones", "o.chm", "", True, padmin)
    META = {"vendor": "Vendor A", "currency": "EGP", "tax_rate": 0, "payment_condition": "Net 30"}

    def raise_pr(dept, title, chm_line=False):
        lines = [{"item": "Bolt " + title, "qty": 2, "unit_price": 0}]
        if chm_line:
            lines.append({"item": "Caustic soda", "item_id": CHM_ID, "qty": 5, "unit_price": 0})
        pid, _ = svc.create_pr({"title": title, "department": dept, "currency": "EGP"},
                               lines, req, submit=True, priced=False)
        return pid

    def steps(pid):
        return [dict(r) for r in conn.execute(
            "SELECT * FROM pr_steps WHERE pr_id=? ORDER BY seq, id", (pid,)).fetchall()]

    def stages(pid):
        return [s["stage"] for s in steps(pid)]

    def current(pid):
        cur = conn.execute("SELECT current_seq FROM pr_requests WHERE id=?", (pid,)).fetchone()[0]
        return next((s for s in steps(pid) if s["seq"] == cur), None)

    def sign(pid, u):
        return svc.act_on_step(pid, u, "approve")

    def buy(pid):
        svc.price_pr(pid, {r["id"]: 10 for r in conn.execute(
            "SELECT id FROM pr_items WHERE pr_id=?", (pid,)).fetchall()}, META, buyer)
        for n in ("A", "B"):
            svc.add_quote(pid, {"payment_terms": "30 days", "vendor": "Quote " + n, "amount": 40},
                          buyer, filename="q.pdf", content_type="application/pdf",
                          content_b64="JVBERi0xLjQK")
        return sign(pid, buyer)

    def unread(user, pid):
        return conn.execute(
            "SELECT COUNT(*) FROM notifications WHERE target_user=? AND link=? AND "
            "title='New request to sign' AND COALESCE(is_read,0)=0",
            (user, "/procurement/pr/%d?sign=1" % pid)).fetchone()[0]

    def events(pid, action):
        return [r["detail"] for r in conn.execute(
            "SELECT detail FROM pr_events WHERE pr_id=? AND action=?", (pid, action)).fetchall()]

    def make_old(pid):
        """Re-number a fresh request's rungs into the pre-2026-12-06 order."""
        st = sorted(steps(pid), key=lambda s: (OLD_RANK.index(s["stage"]), s["seq"], s["id"]))
        for seq, s in enumerate(st, 1):
            conn.execute("UPDATE pr_steps SET seq=? WHERE id=?", (seq, s["id"]))
        conn.commit()
        svc.stamp_step_actions(conn, pid)
        conn.commit()

    print("\n--- new requests -----------------------------------------------------------")
    ok("LADDER_RANK: purchasing < item_control < factory_manager",
       C.LADDER_RANK.index("purchasing") < C.LADDER_RANK.index("item_control")
       < C.LADDER_RANK.index("factory_manager"))
    n1 = raise_pr("General Maintenance", "n1")
    st = stages(n1)
    i = st.index("item_control")
    ok("GM request: ..., purchasing, item_control, factory_manager, ...",
       st[i - 1:i + 2] == ["purchasing", "item_control", "factory_manager"], st)
    n2 = raise_pr("General Maintenance", "n2", chm_line=True)
    st = stages(n2)
    i = st.index("item_control")
    ok("GM request with a CHM line: both rungs there, GM first",
       st[i - 1:i + 3] == ["purchasing", "item_control", "item_control", "factory_manager"]
       and [s["assignee"] for s in steps(n2) if s["stage"] == "item_control"] == ["o.ctl", "o.chm"],
       st)
    ok("store, Warehouse Manager and Purchasing sign first",
       sign(n1, store) == (True, "advanced") and sign(n1, whm) == (True, "advanced")
       and buy(n1) == (True, "advanced") and current(n1)["stage"] == "item_control")
    ok("...the controller is told, sees the prices and signs; the Plant Director is next",
       unread("o.ctl", n1) == 1 and svc.money_view(ctl, dict(conn.execute(
           "SELECT * FROM pr_requests WHERE id=?", (n1,)).fetchone()), steps(n1)) == "full"
       and sign(n1, ctl) == (True, "advanced") and current(n1)["stage"] == "factory_manager")
    ok("new requests are already in order: the re-order leaves them alone",
       n1 not in IC.reorder_open(conn) and not events(n2, "ladder_reordered"))

    print("\n--- open requests in the old order ------------------------------------------")
    # a: waiting AT Item control (the store signed)
    a = raise_pr("General Maintenance", "a-at-ic")
    make_old(a)
    ok("a: old order, store signs, waits at item_control",
       stages(a)[:4] == ["warehouse", "item_control", "warehouse_manager", "purchasing"]
       and sign(a, store) == (True, "advanced") and current(a)["stage"] == "item_control"
       and unread("o.ctl", a) == 1, stages(a))
    a_store = next(s for s in steps(a) if s["stage"] == "warehouse")
    a_ic = current(a)
    # b: still at the store
    b = raise_pr("General Maintenance", "b-at-store")
    make_old(b)
    b_cur = current(b)
    # c: Item control already signed (old order), waiting at the Warehouse Manager
    c = raise_pr("General Maintenance", "c-ic-signed")
    make_old(c)
    sign(c, store)
    ok("c: Item control signed in the old order", sign(c, ctl) == (True, "advanced")
       and current(c)["stage"] == "warehouse_manager")
    c_before = steps(c)
    # d: two Item control rungs (GM + chemicals), waiting at the GM one
    d = raise_pr("General Maintenance", "d-two", chm_line=True)
    make_old(d)
    sign(d, store)
    ok("d: old order, waits at the GM rung", current(d)["assignee"] == "o.ctl"
       and stages(d)[:4] == ["warehouse", "item_control", "item_control", "warehouse_manager"])
    # e: a late Item control rung, added after the Plant Director signed
    IC.save("sewing_cutting", "", "", True, padmin)
    e = raise_pr("Sewing", "e-late")
    sign(e, store), sign(e, whm), buy(e), sign(e, fm)
    IC.save("sewing_cutting", "o.chm", "", True, padmin)
    e_before = steps(e)
    ok("e: late rung at the current step after the Plant Director",
       current(e)["stage"] == "item_control" and any(
           s["stage"] == "factory_manager" and s["status"] == "approved" for s in e_before))
    # h: like a, but on hold
    h = raise_pr("General Maintenance", "h-held")
    make_old(h)
    sign(h, store)
    ok("h: held at item_control", svc.hold_request(h, "query", ctl) == (True, "held"))
    h_before = steps(h)

    print("\n--- the one-time re-order ---------------------------------------------------")
    done = IC.reorder_open(conn)
    ok("re-ordered a, b, d only", sorted(done) == sorted([a, b, d]), done)

    st = steps(a)
    ok("a: purchasing, item_control, factory_manager after the signed store",
       [s["stage"] for s in st][:5] == ["warehouse", "warehouse_manager", "purchasing",
                                         "item_control", "factory_manager"], stages(a))
    ok("...the store's signature is untouched", next(s for s in st if s["id"] == a_store["id"])
       == a_store)
    ok("...now waits at the Warehouse Manager, clock started",
       current(a)["stage"] == "warehouse_manager" and current(a)["activated_at"])
    ok("...the Item control rung waits again later, clock reset", next(
        s for s in st if s["id"] == a_ic["id"])["activated_at"] is None)
    ok("...the controller's prompt is cleared, the Warehouse Manager is prompted",
       unread("o.ctl", a) == 0 and unread("o.whm", a) == 1)
    ok("...audited", any("item control after procurement manager" in x
                         for x in events(a, "ladder_reordered")))
    ok("...seqs are 1..n, no gaps", [s["seq"] for s in st] == list(range(1, len(st) + 1)))

    ok("b: still waits at the store, nobody prompted again",
       current(b)["id"] == b_cur["id"] and unread("o.whm", b) == 0 and unread("o.ctl", b) == 0)
    st = stages(b)
    i = st.index("item_control")
    ok("...its future rungs in the new order", st[i - 1:i + 2] == ["purchasing", "item_control",
                                                                   "factory_manager"], st)
    ok("c: Item control already signed -> untouched", steps(c) == c_before)
    st = steps(d)
    i = [s["stage"] for s in st].index("item_control")
    ok("d: both Item control rungs moved together, GM first",
       [s["stage"] for s in st][i - 1:i + 3] == ["purchasing", "item_control", "item_control",
                                                  "factory_manager"]
       and [s["assignee"] for s in st[i:i + 2]] == ["o.ctl", "o.chm"]
       and current(d)["stage"] == "warehouse_manager")
    ok("e: late rung after a signed Plant Director -> untouched", steps(e) == e_before)
    ok("h: held -> skipped, untouched", steps(h) == h_before and not events(h, "ladder_reordered"))

    print("\n--- idempotent, and on every escalation pass --------------------------------")
    snap = {p: steps(p) for p in (a, b, d)}
    ok("a second run changes nothing", IC.reorder_open(conn) == []
       and all(steps(p) == s for p, s in snap.items()))
    f = raise_pr("General Maintenance", "f-late-old")    # e.g. submitted by an old instance
    make_old(f)
    sign(f, store)
    svc.run_escalations()
    ok("a request left in the old order is put right by the next escalation pass",
       current(f)["stage"] == "warehouse_manager" and unread("o.whm", f) == 1
       and unread("o.ctl", f) == 0 and events(f, "ladder_reordered"), stages(f))
    ok("...and a pass with nothing out of order changes nothing",
       (svc.run_escalations() or True) and all(steps(p) == s for p, s in snap.items())
       and len(events(f, "ladder_reordered")) == 1)
    ok("h is re-ordered when its hold is lifted",
       svc.resume_request(h, "", ctl) == (True, "resumed")
       and current(h)["stage"] == "warehouse_manager" and unread("o.whm", h) == 1
       and unread("o.ctl", h) == 0 and events(h, "ladder_reordered"))
    ok("...and a resume of a request already in order changes nothing",
       svc.hold_request(n2, "q", store) == (True, "held")
       and svc.resume_request(n2, "", store) == (True, "resumed") and not events(n2, "ladder_reordered"))

    sa = mk("o.sa", "super_admin")
    rj = raise_pr("General Maintenance", "r-rejected-old")
    make_old(rj)
    sign(rj, store)
    ok("rj: rejected AT Item control in the old order",
       svc.act_on_step(rj, ctl, "reject", comment="wrong qty")[0]
       and conn.execute("SELECT status FROM pr_requests WHERE id=?", (rj,)).fetchone()[0] == "rejected")
    ok("...reopened by the super admin: back in the new order, waiting at the Warehouse Manager",
       svc.reopen_rejected(rj, "rejected by mistake", sa)[0]
       and current(rj)["stage"] == "warehouse_manager" and unread("o.whm", rj) == 1
       and unread("o.ctl", rj) == 0 and stages(rj)[:5] == [
           "warehouse", "warehouse_manager", "purchasing", "item_control", "factory_manager"],
       stages(rj))

    print("\n--- a re-ordered request runs to the end in the new order -------------------")
    ok("a: Warehouse Manager, Purchasing sign; the controller is prompted",
       sign(a, whm) == (True, "advanced") and buy(a) == (True, "advanced")
       and current(a)["stage"] == "item_control" and unread("o.ctl", a) == 1)
    ok("...the controller signs, then the Plant Director",
       sign(a, ctl) == (True, "advanced") and current(a)["stage"] == "factory_manager"
       and sign(a, fm) == (True, "advanced"))

conn.close()
print("\n%d checks, %d passed, %d failed" % (len(PASS), sum(PASS), len(PASS) - sum(PASS)))
sys.exit(0 if all(PASS) else 1)
