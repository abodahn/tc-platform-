"""DOAM Table 4 — budgeted versus unbudgeted spend, proved on the REAL flow.

§4.1 is titled "OPEX Ladder (BUDGETED)", so its tiers describe PLANNED spend.
Table 4, L1: "GM / CFO — major commitments within board-approved budgets AND
UNBUDGETED ITEMS UP TO THE L1 LIMIT." A request with no approved budget behind
it is therefore an L1 commitment whatever its size, and so is one that pushes a
department past the budget it has.

Every request below is created the way the UI creates one — no prices at all,
total = 0 — and priced afterwards at the pricing gate. That is the first moment
a real commitment value exists, so it is the only place this control can be
tested honestly.

Both outcomes are driven, because a control that always fires is as broken as
one that never does:
  * the same 5,000 EGP routes on the tier-1 ladder INSIDE a budget and picks up
    the CFO OUTSIDE one;
  * a request that tips its department past its budget escalates and records by
    how much;
  * giving the department a budget with room in it takes the rung back off;
  * and an unbudgeted request is never refused — it is signed all the way
    through, one signature higher.
"""
import sys
from pathlib import Path
import os
import tempfile


def _app():
    # Run as a script, sys.path[0] is this directory, not the repo root — so
    # `import config` raised before a single check ran.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    os.environ.setdefault("TC_ENV", "development")
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(), "budget.db")
    os.environ.pop("DATABASE_URL", None)
    from app import create_app
    from app.approvals import services as _whs  # noqa: E402
    _whs.wh_fields_missing = lambda items: []  # fixtures leave lines unclassified; the gate: tests_whclass
    from app.approvals import constants as _C
    _C.BUDGET_CONTROL = True   # this test covers the budget control itself (off in production)
    return create_app()


def _stages(conn, pr_id):
    return [r["stage"] for r in conn.execute(
        "SELECT stage FROM pr_steps WHERE pr_id=? ORDER BY seq", (pr_id,)).fetchall()]


def _unpriced(svc, title, dept, item, qty=1):
    """A request exactly as the UI makes one: no prices at all."""
    return svc.create_pr({"title": title, "department": dept},
                         [{"item": item, "qty": qty, "unit_price": 0}],
                         {"username": "tech", "id": 9}, priced=False)


# Owner's ladder (2026-11-17): every request already carries the CFO and the
# CEO (L1), so Table 4's unbudgeted escalation adds NO rung any more. What this
# file still proves: the budget state is decided and recorded the same way, the
# approver is told, the request page shows it, and nothing is refused.
FULL = ["warehouse", "warehouse_manager", "purchasing", "factory_manager", "control", "cfo", "ceo"]


def run():
    app = _app()
    with app.app_context():
        from app.db import get_db
        from app.approvals import services as svc
        buyer = {"username": "buyer", "role": "purchasing_manager", "id": 1}

        def price(pr_id, unit, tax=0):
            conn = get_db()
            li = conn.execute("SELECT id FROM pr_items WHERE pr_id=?", (pr_id,)).fetchone()["id"]
            conn.close()
            ok, msg = svc.price_pr(pr_id, {li: unit}, {"tax_rate": tax}, buyer)
            assert ok, "pricing failed: %s" % msg

        def look(pr_id):
            """(ladder, budget_state, budget_over_by, the note the approver reads)"""
            conn = get_db()
            try:
                r = conn.execute("SELECT budget_state, budget_over_by, status FROM "
                                 "pr_requests WHERE id=?", (pr_id,)).fetchone()
                note = conn.execute("SELECT detail FROM pr_events WHERE pr_id=? AND "
                                    "action='unbudgeted' ORDER BY id DESC LIMIT 1",
                                    (pr_id,)).fetchone()
                return (_stages(conn, pr_id), r["budget_state"], r["budget_over_by"],
                        r["status"], note["detail"] if note else "")
            finally:
                conn.close()

        # ---- inside an approved budget: the §4.1 ladder, unchanged -----------
        svc.set_budget("Quality", 1_000_000)
        a, _ = _unpriced(svc, "Filters", "Quality", "Air filter")
        price(a, 5000)
        la, sa, oa, _st, _n = look(a)
        assert sa == "budgeted", "5,000 inside a 1,000,000 budget is budgeted: %r" % sa
        assert oa is None, "nothing is over: %r" % oa
        assert la == FULL, "every request signs the full ladder: %s" % la

        # ---- the SAME value with no budget set: escalates to L1 --------------
        b, _ = _unpriced(svc, "Belts", "Cutting", "V-belt A42")
        price(b, 5000)
        lb, sb, ob, stb, nb = look(b)
        assert sb == "no_budget", "Cutting has no budget row: %r" % sb
        assert lb == FULL, "the L1 signature is already on the ladder: %s" % lb
        assert "UNBUDGETED" in nb and "no approved" in nb, (
            "the approver must be told the spend is unbudgeted: %r" % nb)
        assert "added to the ladder" not in nb, (
            "the note must not claim a rung was added when none was: %r" % nb)

        # ---- tips the department past its budget: escalates, and says by how much
        svc.set_budget("Finishing", 10_000)
        prior, _ = _unpriced(svc, "Bearings", "Finishing", "Bearing 6204")
        price(prior, 8000)
        lp, sp, _op, _stp, _np = look(prior)
        assert sp == "budgeted", "8,000 of a 10,000 budget still fits: %r" % sp
        assert lp == FULL, "and routes the full ladder: %s" % lp
        conn = get_db()                       # it is signed off -> committed spend
        conn.execute("UPDATE pr_requests SET status='approved' WHERE id=?", (prior,))
        conn.commit(); conn.close()

        c, _ = _unpriced(svc, "Lamps", "Finishing", "Desk lamp")
        price(c, 5000)                        # 8,000 committed + 5,000 = 13,000
        lc, sc, oc, _stc, nc = look(c)
        assert sc == "over_budget", "13,000 against a 10,000 budget: %r" % sc
        assert abs((oc or 0) - 3000) < 0.01, "over by 3,000, got %r" % oc
        assert lc == FULL, "spend past the budget keeps the full ladder: %s" % lc
        assert "3,000.00" in nc, "the note must state the overage: %r" % nc

        # ---- give the department a budget with room: the rung comes back off --
        svc.set_budget("Cutting", 50_000)
        price(b, 5000)                        # same price, re-saved
        lb2, sb2, _ob2, _stb2, _nb2 = look(b)
        assert sb2 == "budgeted", "Cutting now has room for it: %r" % sb2
        assert lb2 == FULL, "re-pricing keeps the full ladder: %s" % lb2

        # ---- and it is NOT refused: the unbudgeted request signs all the way --
        # §4.3's lowest sourcing band still wants one recorded quote; that gate is
        # not this control's business, so satisfy it and let the ladder run.
        svc.add_quote(c, {"payment_terms": "30 days", "vendor": "Lamp Co", "amount": 5000}, buyer, filename="q.pdf", content_type="application/pdf", content_b64="JVBERi0xLjQK")
        from app.approvals import constants as C
        for i in range(8):
            conn = get_db()
            st = conn.execute("SELECT s.* FROM pr_steps s JOIN pr_requests p ON "
                              "p.id=s.pr_id WHERE s.pr_id=? AND s.seq=p.current_seq "
                              "AND s.status='pending'", (c,)).fetchone()
            conn.close()
            if st is None:
                break
            # a real holder of the rung's role: admin roles sign nothing they do not hold
            role = sorted(r for r in svc.step_roles(st) if C.holds_authority(r, st["stage"]))[0]
            ok, msg = svc.act_on_step(c, {"username": "boss%d" % (i + 1), "role": role,
                                          "id": 101 + i}, "approve")
            if msg == "not_pending":
                break
            assert ok, "the DOAM permits unbudgeted spend up to the L1 limit — it " \
                       "must not be blocked, but rung %d refused it: %s" % (i + 1, msg)
        _lc2, _sc2, _oc2, stc2, _nc2 = look(c)
        assert stc2 == "approved", (
            "unbudgeted spend needs higher authority, not refusal: status %r" % stc2)

        # ---- the other routing moment: a draft Purchasing priced BEFORE submit -
        # (the UI's create -> price -> submit path, where the value already
        #  exists when the ladder is first built).
        def priced_draft(title, dept, item, unit):
            pid, _ = svc.create_pr({"title": title, "department": dept},
                                   [{"item": item, "qty": 1, "unit_price": unit}],
                                   buyer, submit=False)
            ok, msg = svc.submit_pr(pid, {"username": "tech", "id": 9})
            assert ok, "submit failed: %s" % msg
            return pid

        d = priced_draft("Gauges", "Embroidery", "Pressure gauge", 7000)
        ld, sd, _od, _std, nd = look(d)
        assert sd == "no_budget" and ld == FULL, (
            "submit-time routing must run the same check: %r / %s" % (sd, ld))
        assert "UNBUDGETED" in nd, "and record why at submit too: %r" % nd

        svc.set_budget("Embroidery", 100_000)
        e = priced_draft("Gauges 2", "Embroidery", "Vacuum gauge", 7000)
        le, se, _oe, _ste, _ne = look(e)
        assert se == "budgeted" and le == FULL, (
            "with a budget in place the same submit routes the full ladder: %r / %s"
            % (se, le))

        # ---- and it is on the REQUEST PAGE, not just in the database ---------
        conn = get_db()
        conn.execute("INSERT OR IGNORE INTO users (id, username, password_hash, "
                     "full_name, role, is_active, created_at) "
                     "VALUES (1,'viewer','x','Viewer','super_admin',1,'2026-01-01')")
        conn.commit(); conn.close()
        client = app.test_client()
        with client.session_transaction() as s:
            s["uid"] = 1
            s["ep"] = 0

        def page(pr_id):
            r = client.get("/procurement/pr/%d" % pr_id)
            assert r.status_code == 200, "request page %d -> %s" % (pr_id, r.status_code)
            return r.get_data(as_text=True)

        pa, pc = page(a), page(c)
        assert 'data-i18n="proc.budgeted"' in pa and 'data-i18n="proc.unbudgeted"' not in pa, \
            "the budgeted request must say so"
        assert 'data-i18n="proc.unbudgeted"' in pc, "the unbudgeted request must say so"
        assert 'data-i18n="proc.unbud_over"' in pc and "3,000" in pc, \
            "and state by how much it is over"
        pd_ = page(d)
        assert 'data-i18n="proc.unbud_none"' in pd_, (
            "a department with no budget at all must be named as unbudgeted too")

        # every new string is translated, or it renders as its own key
        import json
        keys = ("proc.budgeted", "proc.budgeted_why", "proc.unbudgeted",
                "proc.unbud_none", "proc.unbud_over", "proc.unbud_why")
        for lang in ("en", "ar", "tr"):
            with open(os.path.join(app.root_path, "static", "i18n", lang + ".json"),
                      encoding="utf-8") as fh:
                have = json.load(fh)
            missing = [k for k in keys if not (have.get(k) or "").strip()]
            assert not missing, "%s.json is missing %s" % (lang, missing)

        print("budgeted   5,000 Quality   ->", " -> ".join(la))
        print("unbudgeted 5,000 Cutting   ->", " -> ".join(lb))
        print("over budget 5,000 Finishing->", " -> ".join(lc), "(over by %.0f)" % oc)
        print("re-priced after a budget was set ->", " -> ".join(lb2))
        print("priced-then-submitted 7,000 Embroidery ->", " -> ".join(ld),
              "| with a budget:", " -> ".join(le))
        print("PASS: DOAM Table 4 records budgeted and unbudgeted spend, tells the "
              "approver, and refuses neither (the owner's ladder already carries L1)")
        return True


if __name__ == "__main__":
    run()
