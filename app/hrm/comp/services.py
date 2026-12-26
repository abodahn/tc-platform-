"""HR lane F — compensation: salary bands per grade, merit / review cycles, salary of record.

Ported from the HR package (app/modules/compensation): bands min/mid/max per grade (config,
never statutory), cycles with a budget %, proposals flagged against the grade band, an approved
proposal writes the salary of record. Here the salary of record is hrm_salaries (component
'basic', app/hrm/contracts.set_salary) so payroll picks it up from the effective date.

Cycle:  draft --population--> open (line managers propose for their direct reports, HR may
        adjust) --send--> in_review: workflow pf_comp_cycle
        hr_review (HR manager) -> factory_manager (only when the largest raise % is above the
        owner's P2.4 threshold, hrm_settings.p24_fm_threshold_pct; signature) -> apply (writes
        the salary rows) -> applied.   HR rejects -> back to open; FM rejects -> back to HR review.
Controls: nobody decides or applies a cycle that holds a raise for themselves; a manager only
touches their direct reports; amounts need hrm_comp_view + hrm_pay_amounts_view (your own pay
is always yours to see); a stale snapshot (pay changed since the population was drawn) or a
salary row dated after the cycle's effective date stops the apply instead of overlapping history.
"""
import json
from decimal import Decimal

from app.db import get_db, utcnow
from app.hrm import contracts as k, workflow as wf

from app.hrm.dbx import bulk_insert

from .common import (Err, audit, bell, bell_many, can, dec, employee, holders, int_in, iso_date, level, money_in, my_emp, pct_in,
                     run, scope_clause, sign, today, usernames_of)

VIEW = ("hrm_comp_view", "hrm_comp_manage", "hrm_comp_approve")
STATUSES = ("draft", "open", "in_review", "approved", "applied", "cancelled")
REASONS = ("annual_review", "promotion", "market_adjustment", "correction")
HUNDRED = Decimal("100")


def show_amounts(user):
    return can(user, VIEW) and can(user, "hrm_pay_amounts_view")


# ---- bands ------------------------------------------------------------------------------
def grades(conn):
    return [dict(r) for r in conn.execute("SELECT id, code, name_en, name_ar, name_tr, level FROM hrm_grades "
                                          "WHERE COALESCE(active,1)=1 ORDER BY COALESCE(level, -1), name_en").fetchall()]


def band_on(conn, grade_id, on=None):
    """The band in force for a grade on `on` (latest effective_from <= on), else None."""
    if not grade_id:
        return None
    r = conn.execute("SELECT * FROM hrm_comp_bands WHERE grade_id=? AND effective_from<=? "
                     "ORDER BY effective_from DESC, id DESC LIMIT 1", (grade_id, on or today())).fetchone()
    return dict(r) if r else None


def bands_on(conn, on=None):
    """{grade_id: band_on()} for every grade (one query)."""
    return {r["grade_id"]: dict(r) for r in conn.execute(
        "SELECT * FROM hrm_comp_bands WHERE effective_from<=? ORDER BY effective_from, id", (on or today(),)).fetchall()}


def basics_on(conn, on):
    """{employee_id: salary_on()['basic']} for everybody with a basic in force on `on` (one query)."""
    return {emp_id: {"amount": Decimal(r["amount"]), "currency": r["currency"] or "EGP"}
            for emp_id, rows in k.salary_rows(conn, on, on).items() for r in rows if r["component"] == "basic"}


def _later_basics(conn, on):
    """Employees whose basic changes after `on` (a raise written from `on` would overlap it)."""
    return {r["employee_id"] for r in conn.execute(
        "SELECT DISTINCT employee_id FROM hrm_salaries WHERE component='basic' AND valid_from>?", (on,)).fetchall()}


def mid_of(band):
    if not band:
        return None
    if band.get("band_mid"):
        return Decimal(band["band_mid"])
    return k.money((Decimal(band["band_min"]) + Decimal(band["band_max"])) / 2)


def band_flag(band, amount):
    a = dec(amount)
    if not band or a is None:
        return "no_band"
    if a < Decimal(band["band_min"]):
        return "below"
    if a > Decimal(band["band_max"]):
        return "above"
    return "in"


def compa(band, amount):
    """Compa-ratio = pay / band midpoint (2 decimals), None without a band."""
    a, m = dec(amount), mid_of(band)
    if a is None or not m:
        return None
    return (a / m).quantize(Decimal("0.01"))


def bands(conn):
    return [dict(r) for r in conn.execute(
        "SELECT b.*, g.name_en AS g_en, g.name_ar AS g_ar, g.name_tr AS g_tr, g.code AS g_code "
        "FROM hrm_comp_bands b LEFT JOIN hrm_grades g ON g.id=b.grade_id "
        "ORDER BY COALESCE(g.level, -1), g.name_en, b.effective_from DESC, b.id DESC").fetchall()]


def add_band(user, form):
    def go(conn):
        if not can(user, "hrm_comp_manage"):
            raise Err("hrm.comp.err.forbidden")
        gid = int_in(form.get("grade_id"))
        if not conn.execute("SELECT id FROM hrm_grades WHERE id=?", (gid,)).fetchone():
            raise Err("hrm.comp.err.grade")
        lo, hi = money_in(form.get("band_min")), money_in(form.get("band_max"))
        mid = money_in(form.get("band_mid")) if str(form.get("band_mid") or "").strip() else None
        if lo > hi or (mid is not None and not lo <= mid <= hi):
            raise Err("hrm.comp.err.band_order")
        mid = k.money((lo + hi) / 2) if mid is None else mid      # blank = halfway, stored so every page shows it
        eff = iso_date(form.get("effective_from"), required=True)
        if conn.execute("SELECT id FROM hrm_comp_bands WHERE grade_id=? AND effective_from=?", (gid, eff)).fetchone():
            raise Err("hrm.comp.err.band_dup")
        bid = conn.execute("INSERT INTO hrm_comp_bands (grade_id, currency, band_min, band_mid, band_max, "
                           "effective_from, note, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                           (gid, "EGP", str(lo), str(mid), str(hi), eff,
                            (form.get("note") or "").strip()[:200] or None, user["username"], utcnow())).lastrowid
        audit(conn, user, "hrm_comp_band_add", f"grade {gid} from {eff}")
        return bid
    return run(go)


def grade_stats(conn, user):
    """Per grade, today: employees with a basic, how many sit below / in / above the band,
    average compa-ratio. Department scope applies."""
    sql, params = scope_clause(user, "e")
    rows = conn.execute("SELECT e.id, e.grade_id FROM prob_employees e WHERE COALESCE(e.is_deleted,0)=0 AND "
                        "(e.employment_status='active' OR (e.employment_status IS NULL AND COALESCE(e.active,1)=1)) "
                        f"AND e.grade_id IS NOT NULL AND {sql}", params).fetchall()
    on = today()
    out, basics, in_force = {}, basics_on(conn, on), bands_on(conn, on)
    for r in rows:
        basic = basics.get(r["id"])
        if not basic:
            continue
        band = in_force.get(r["grade_id"])
        s = out.setdefault(r["grade_id"], {"n": 0, "below": 0, "in": 0, "above": 0, "no_band": 0, "cr": []})
        s["n"] += 1
        s[band_flag(band, basic["amount"])] += 1
        c = compa(band, basic["amount"])
        if c is not None:
            s["cr"].append(c)
    for s in out.values():
        s["avg_cr"] = (sum(s["cr"]) / len(s["cr"])).quantize(Decimal("0.01")) if s["cr"] else None
        del s["cr"]
    return out


# ---- cycles -----------------------------------------------------------------------------
def _cycle(conn, cid):
    r = conn.execute("SELECT * FROM hrm_comp_cycles WHERE id=?", (cid,)).fetchone()
    return dict(r) if r else None


def create_cycle(user, form):
    def go(conn):
        if not can(user, "hrm_comp_manage"):
            raise Err("hrm.comp.err.forbidden")
        name = (form.get("name") or "").strip()[:120]
        if not name:
            raise Err("hrm.comp.err.name")
        bp = pct_in(form.get("budget_pct"), lo=Decimal("0"), hi=HUNDRED)
        gmin = pct_in(form.get("guide_min_pct"), lo=Decimal("0"), hi=HUNDRED)
        gmax = pct_in(form.get("guide_max_pct"), lo=Decimal("0"), hi=HUNDRED)
        if gmin is not None and gmax is not None and gmin > gmax:
            raise Err("hrm.comp.err.guide_order")
        eff = iso_date(form.get("effective_from"), required=True)
        if _locked_from(conn, eff):
            raise Err("hrm.comp.err.locked_period")
        dept = int_in(form.get("dept_id")) or None
        now = utcnow()
        cid = conn.execute(
            "INSERT INTO hrm_comp_cycles (name, period, status, budget_pct, guide_min_pct, guide_max_pct, "
            "effective_from, hired_before, dept_id, created_by, created_at, updated_at) "
            "VALUES (?,?,'draft',?,?,?,?,?,?,?,?,?)",
            (name, (form.get("period") or "").strip()[:20] or None, _s(bp), _s(gmin), _s(gmax), eff,
             iso_date(form.get("hired_before")), dept, user["username"], now, now)).lastrowid
        conn.execute("UPDATE hrm_comp_cycles SET ref=? WHERE id=?", (f"CMP-{cid:05d}", cid))
        audit(conn, user, "hrm_comp_cycle_create", f"CMP-{cid:05d}")
        return cid
    return run(go)


def _s(v):
    return None if v is None else str(v)


def _locked_from(conn, eff):
    """A payroll month from `eff` on is already locked / paid: its payslips used the old basic.
    shortcut: refuses the date instead of raising RETRO arrears; upgrade once HR/Finance confirm retro rules."""
    return bool(conn.execute("SELECT id FROM hrm_pay_periods WHERE period>=? AND status IN ('locked','paid')",
                             (eff[:7],)).fetchone())


def _guard_manage(conn, user, cid, statuses):
    if not can(user, "hrm_comp_manage"):
        raise Err("hrm.comp.err.forbidden")
    c = _cycle(conn, cid)
    if not c:
        raise Err("hrm.comp.err.not_found")
    if c["status"] not in statuses:
        raise Err("hrm.comp.err.state")
    return c


# gone, or leaving before the raise would start (1 parameter: the cycle's effective date)
LEAVING = ("(e.employment_status='exited' OR EXISTS (SELECT 1 FROM hrm_exits x WHERE x.employee_id=e.id "
           "AND x.status IN ('in_progress','approved') AND x.lwd<?))")


def eligible(conn, c, user=None):
    """Active employees with a current basic, hired on or before `hired_before`, in the cycle's
    department (if set) and in the HR user's department scope; not those leaving before it starts."""
    sql, params = scope_clause(user, "e") if user else ("1=1", [])
    q = ("SELECT e.id, e.grade_id, e.hire_date FROM prob_employees e WHERE COALESCE(e.is_deleted,0)=0 AND "
         "(e.employment_status='active' OR (e.employment_status IS NULL AND COALESCE(e.active,1)=1)) AND NOT " + LEAVING + " AND " + sql)
    args = [c["effective_from"] or today()] + list(params)
    if c.get("dept_id"):
        q += " AND e.dept_id=?"
        args.append(c["dept_id"])
    if c.get("hired_before"):
        q += " AND e.hire_date IS NOT NULL AND e.hire_date<=?"
        args.append(c["hired_before"])
    out, basics = [], basics_on(conn, c["effective_from"] or today())
    for r in conn.execute(q + " ORDER BY e.employee_code", args).fetchall():
        basic = basics.get(r["id"])
        if basic and basic["currency"] == "EGP":
            out.append((r["id"], r["grade_id"], basic["amount"]))
    return out


def generate_population(user, cid):
    def go(conn):
        c = _guard_manage(conn, user, cid, ("draft", "open"))
        have = {r["employee_id"] for r in conn.execute("SELECT employee_id FROM hrm_comp_proposals WHERE cycle_id=?",
                                                       (cid,)).fetchall()}
        now = utcnow()
        new = [(cid, emp_id, grade_id, str(basic), "open", now, now)
               for emp_id, grade_id, basic in eligible(conn, c, user) if emp_id not in have]
        bulk_insert(conn, "hrm_comp_proposals", ("cycle_id", "employee_id", "grade_id", "current_basic", "status",
                                                 "created_at", "updated_at"), new)
        audit(conn, user, "hrm_comp_population", f"{c['ref']}: +{len(new)}")
        return len(new)
    return run(go)


def refresh_snapshots(user, cid):
    """Open cycle or HR review: re-read every current basic (a job change since the draw), recompute
    the new basic. At HR review this is how a stale apply (sent back from 'apply') is fixed."""
    def go(conn):
        c = _guard_manage(conn, user, cid, ("open", "in_review"))
        if c["status"] == "in_review" and not _hr_review_open(conn, c):
            raise Err("hrm.comp.err.state")
        n, basics = 0, basics_on(conn, c["effective_from"])
        for p in conn.execute("SELECT * FROM hrm_comp_proposals WHERE cycle_id=? AND status='open'", (cid,)).fetchall():
            basic = basics.get(p["employee_id"])
            cur = str(basic["amount"]) if basic else None
            if cur != p["current_basic"]:
                conn.execute("UPDATE hrm_comp_proposals SET current_basic=?, proposed_basic=?, updated_at=? WHERE id=?",
                             (cur, _new_basic(cur, p["proposed_pct"]), utcnow(), p["id"]))
                n += 1
        audit(conn, user, "hrm_comp_refresh", f"{c['ref']}: {n} changed")
        _sync_ctx(conn, c)
        return n
    return run(go)


def open_cycle(user, cid):
    def go(conn):
        c = _guard_manage(conn, user, cid, ("draft",))
        rows = conn.execute("SELECT p.employee_id, e.manager_employee_id FROM hrm_comp_proposals p "
                            "JOIN prob_employees e ON e.id=p.employee_id WHERE p.cycle_id=?", (cid,)).fetchall()
        if not rows:
            raise Err("hrm.comp.err.no_population")
        now = utcnow()
        conn.execute("UPDATE hrm_comp_cycles SET status='open', opened_at=?, updated_at=? WHERE id=?", (now, now, cid))
        mgrs = usernames_of(conn, {r["manager_employee_id"] for r in rows}).values()
        bell(conn, mgrs, f"hrm:comp:open:{cid}", "Merit proposals open",
             f"{c['ref']} {c['name']}: propose raises for your team", f"/hr/comp/cycles/{cid}")
        audit(conn, user, "hrm_comp_open", c["ref"])
    return run(go)


def cancel_cycle(user, cid, reason):
    def go(conn):
        c = _guard_manage(conn, user, cid, ("draft", "open"))
        if not (reason or "").strip():
            raise Err("hrm.msg.reason_required")
        conn.execute("UPDATE hrm_comp_cycles SET status='cancelled', updated_at=? WHERE id=?", (utcnow(), cid))
        audit(conn, user, "hrm_comp_cancel", f"{c['ref']}: {reason.strip()[:200]}")
    return run(go)


def _new_basic(current, pct):
    cur, p = dec(current), dec(pct)
    if cur is None or p is None:
        return None
    return str(k.money(cur * (1 + p / HUNDRED)))


def outside_guide(c, pct):
    p = dec(pct)
    if p is None:
        return False
    lo, hi = dec(c.get("guide_min_pct")), dec(c.get("guide_max_pct"))
    return (lo is not None and p < lo) or (hi is not None and p > hi)


def _hr_review_open(conn, c):
    if c["status"] != "in_review" or not c["wf_instance_id"]:
        return False
    return bool(conn.execute("SELECT id FROM hrm_wf_tasks WHERE instance_id=? AND status='open' AND step_key='hr_review'",
                             (c["wf_instance_id"],)).fetchone())


def _proposal_access(conn, user, pid):
    """(proposal, cycle, role) where role is 'hr' (HR edit) or 'manager' (direct report)."""
    p = conn.execute("SELECT p.*, e.manager_employee_id FROM hrm_comp_proposals p JOIN prob_employees e "
                     "ON e.id=p.employee_id WHERE p.id=?", (pid,)).fetchone()
    if not p:
        raise Err("hrm.comp.err.not_found")
    p, c = dict(p), _cycle(conn, p["cycle_id"])
    me = my_emp(conn, user)
    if me and me == p["employee_id"]:
        raise Err("hrm.comp.err.self_edit")
    emp = employee(conn, p["employee_id"])
    if can(user, "hrm_comp_manage") and level(conn, user, emp, "hrm_comp_manage") == "hr":
        if c["status"] == "open" or _hr_review_open(conn, c):
            return p, c, "hr"
        raise Err("hrm.comp.err.state")
    if me and p["manager_employee_id"] == me:
        if c["status"] != "open":
            raise Err("hrm.comp.err.state")
        if p["submitted_at"]:
            raise Err("hrm.comp.err.submitted")
        return p, c, "manager"
    raise Err("hrm.comp.err.not_found")


def save_proposal(user, pid, form):
    def go(conn):
        p, c, role = _proposal_access(conn, user, pid)
        if p["status"] != "open":
            raise Err("hrm.comp.err.state")
        pct = pct_in(form.get("proposed_pct"), lo=Decimal("0"), hi=HUNDRED)
        reason = form.get("change_reason") or "annual_review"
        if reason not in REASONS:
            raise Err("hrm.comp.err.reason")
        why = (form.get("rationale") or "").strip()[:500]
        if outside_guide(c, pct) and not why:
            raise Err("hrm.comp.err.justify")
        # the same % saved again keeps the exact amount a merit plan sent (its % is rounded to 0.01)
        same = p["proposed_basic"] and pct is not None and pct == dec(p["proposed_pct"])
        new_basic = p["proposed_basic"] if same else _new_basic(p["current_basic"], pct)
        conn.execute("UPDATE hrm_comp_proposals SET proposed_pct=?, proposed_basic=?, change_reason=?, rationale=?, "
                     "hr_note=COALESCE(?, hr_note), updated_by=?, updated_at=? WHERE id=?",
                     (_s(pct), new_basic, reason, why or None,
                      ((form.get("hr_note") or "").strip()[:300] or None) if role == "hr" else None,
                      user["username"], utcnow(), pid))
        audit(conn, user, "hrm_comp_proposal", f"{c['ref']} proposal {pid}: {pct}% ({role})")
        _review_edit(conn, c, user, f"proposal {pid}: {pct}%")
        _sync_ctx(conn, c)
        return c["id"]
    return run(go)


def set_proposal_status(user, pid, rejected, note):
    """HR excludes a proposal (with a note) or restores it, while open or at HR review."""
    def go(conn):
        p, c, role = _proposal_access(conn, user, pid)
        if role != "hr":
            raise Err("hrm.comp.err.forbidden")
        if rejected and not (note or "").strip():
            raise Err("hrm.msg.reason_required")
        conn.execute("UPDATE hrm_comp_proposals SET status=?, hr_note=?, updated_by=?, updated_at=? WHERE id=?",
                     ("rejected" if rejected else "open", (note or "").strip()[:300] or p["hr_note"],
                      user["username"], utcnow(), pid))
        audit(conn, user, "hrm_comp_proposal_" + ("reject" if rejected else "restore"), f"{c['ref']} {pid}")
        if not rejected:            # leaving someone out raises nobody's pay; bringing them back does
            _review_edit(conn, c, user, f"proposal {pid}: restored")
        _sync_ctx(conn, c)
        return c["id"]
    return run(go)


def submit_team(user, cid):
    """A line manager hands in the proposals of their direct reports (no more edits by them)."""
    def go(conn):
        c = _cycle(conn, cid)
        me = my_emp(conn, user)
        if not c or not me:
            raise Err("hrm.comp.err.not_found")
        if c["status"] != "open":
            raise Err("hrm.comp.err.state")
        now = utcnow()
        n = conn.execute("UPDATE hrm_comp_proposals SET submitted_at=?, submitted_by=? WHERE cycle_id=? AND "
                         "submitted_at IS NULL AND employee_id IN (SELECT id FROM prob_employees WHERE "
                         "manager_employee_id=?)", (now, user["username"], cid, me)).rowcount or 0
        if not n:
            raise Err("hrm.comp.err.nothing")
        bell(conn, holders(conn, "hrm_comp_manage"), f"hrm:comp:team:{cid}:{me}", "Merit proposals handed in",
             f"{c['ref']}: a manager submitted {n} proposal(s)", f"/hr/comp/cycles/{cid}")
        audit(conn, user, "hrm_comp_team_submit", f"{c['ref']}: {n}")
        return n
    return run(go)


def _review_edit(conn, c, user, what):
    """An HR change made during the review goes on the workflow trail; its author may not then
    approve that review (maker-checker)."""
    if c["status"] == "in_review" and c["wf_instance_id"]:
        wf._log(conn, c["wf_instance_id"], "comp_edit", user["username"], reason=what)


def _live(conn, cid):
    """The proposals that count: not left out by HR, and not of someone who resigned since the draw."""
    return [dict(r) for r in conn.execute(
        "SELECT p.* FROM hrm_comp_proposals p JOIN prob_employees e ON e.id=p.employee_id JOIN hrm_comp_cycles c "
        "ON c.id=p.cycle_id WHERE p.cycle_id=? AND p.status!='rejected' AND (p.status='applied' OR NOT "
        + LEAVING.replace("?", "c.effective_from") + ") ORDER BY p.id", (cid,)).fetchall()]


def _ctx(conn, c):
    pcts = [abs(dec(p["proposed_pct"])) for p in _live(conn, c["id"]) if dec(p["proposed_pct"])]
    return {"kind": "salary", "change_pct": str(max(pcts) if pcts else Decimal("0")), "cycle_id": c["id"]}


def _sync_ctx(conn, c):
    """The FM condition reads the instance context: keep it equal to the live proposals."""
    if c["status"] == "in_review" and c["wf_instance_id"]:
        conn.execute("UPDATE hrm_wf_instances SET context_json=? WHERE id=? AND status='open'",
                     (json.dumps(_ctx(conn, c)), c["wf_instance_id"]))


def exit_proposals(conn, emp_id, lwd, user, reason):
    """A leaver's raise proposals in a running cycle are taken out (called by exit/people_close, the caller
    commits), and the cycle's approval context follows. -> what was closed."""
    out = []
    for p in conn.execute("SELECT p.id, p.cycle_id FROM hrm_comp_proposals p JOIN hrm_comp_cycles c ON c.id=p.cycle_id "
                          "WHERE p.employee_id=? AND p.status='open' AND c.status IN "
                          "('draft','open','in_review','approved') ORDER BY p.id", (emp_id,)).fetchall():
        conn.execute("UPDATE hrm_comp_proposals SET status='rejected', hr_note=?, updated_by=?, updated_at=? WHERE id=?",
                     (reason[:300], (user or {}).get("username") or "system", utcnow(), p["id"]))
        _sync_ctx(conn, _cycle(conn, p["cycle_id"]))
        out.append(f"raise proposal {p['id']}: open -> rejected")
    return out


def send_for_approval(user, cid):
    conn = get_db()
    try:
        c = _cycle(conn, cid)
        if not can(user, "hrm_comp_manage"):
            return "hrm.comp.err.forbidden"
        if not c or c["status"] != "open":
            return "hrm.comp.err.state"
        if not [p for p in _live(conn, cid) if dec(p["proposed_pct"])]:
            return "hrm.comp.err.no_raise"
        ctx = _ctx(conn, c)
    finally:
        conn.close()
    inst = wf.start("pf_comp_cycle", "comp_cycle", cid, user, ctx)

    def go(conn):
        if not (conn.execute("UPDATE hrm_comp_cycles SET status='in_review', wf_instance_id=?, updated_at=? "
                             "WHERE id=? AND status='open'", (inst["id"], utcnow(), cid)).rowcount or 0):
            raise Err("hrm.comp.err.state")          # someone else sent it a moment ago
        audit(conn, user, "hrm_comp_send", f"cycle {cid}")
    err = run(go)[1]
    if err:
        wf.cancel(inst["id"], user, "duplicate send")
    return err


def act(user, cid, task_id, decision, reason):
    conn = get_db()
    try:
        c = _cycle(conn, cid)
        t = conn.execute("SELECT instance_id FROM hrm_wf_tasks WHERE id=?", (task_id,)).fetchone()
        if not c or not t or t["instance_id"] != c["wf_instance_id"]:
            return "hrm.comp.err.not_found"
        _sync_ctx(conn, c)
        conn.commit()
    finally:
        conn.close()
    res = wf.act(task_id, user, decision, reason)
    return None if res["ok"] else res["error"]


# ---- workflow hooks -------------------------------------------------------------------
def _cycle_of(conn, inst):
    r = conn.execute("SELECT * FROM hrm_comp_cycles WHERE wf_instance_id=?", (inst["id"],)).fetchone()
    return dict(r) if r else None


def _pre(conn, inst, task, decision, user):
    c = _cycle_of(conn, inst)
    if not c:
        return None
    me = my_emp(conn, user)
    if me and decision == "approve" and any(p["employee_id"] == me and dec(p["proposed_pct"])
                                            for p in _live(conn, c["id"])):
        return "hrm.comp.err.self_in_cycle"     # deciding a raise for yourself is setting your own pay
    if task["step_key"] == "hr_review" and decision == "approve" and conn.execute(
            "SELECT id FROM hrm_wf_log WHERE instance_id=? AND action='comp_edit' AND actor=?",
            (inst["id"], user["username"])).fetchone():
        return "hrm.comp.err.reviewer_edited"
    if task["step_key"] == "factory_manager":
        return sign(conn, task, decision, user, f"comp:{c['id']}:{_ctx(conn, c)['change_pct']}")
    if task["step_key"] == "apply" and decision == "approve":
        return _apply(conn, c, user)
    return None


def _apply(conn, c, user):
    """Write the new basic of every live proposal with a raise to hrm_salaries from the cycle's
    effective date. All or nothing: any stale or overlapping row refuses the whole apply."""
    eff, now = c["effective_from"], utcnow()
    if _locked_from(conn, eff):
        return "hrm.comp.err.locked_period"
    todo = [p for p in _live(conn, c["id"]) if dec(p["proposed_pct"])]
    basics, later = basics_on(conn, eff), _later_basics(conn, eff)
    for p in todo:
        cur = basics.get(p["employee_id"])
        if not cur or str(cur["amount"]) != p["current_basic"]:
            return "hrm.comp.err.stale"
        if p["employee_id"] in later:
            return "hrm.comp.err.later_salary"
    for p in todo:
        sid = k.set_salary(conn, p["employee_id"], "basic", p["proposed_basic"], eff,
                           source=f"comp:{c['id']}:{p['id']}", by=user["username"])
        conn.execute("UPDATE hrm_comp_proposals SET status='applied', salary_row_id=?, updated_at=? WHERE id=?",
                     (sid, now, p["id"]))
        k.add_event(conn, p["employee_id"], "changed", eff, ref=f"comp:{c['id']}", by=user["username"])
    bell_many(conn, [(u, f"hrm:comp:applied:{c['id']}", "Compensation review",
                      f"{c['ref']}: your salary review is applied from {eff}", f"/hr/comp/employee/{emp_id}")
                     for emp_id, u in usernames_of(conn, {p["employee_id"] for p in todo}).items()])
    conn.execute("UPDATE hrm_comp_cycles SET applied_by=?, applied_at=?, updated_at=? WHERE id=?",
                 (user["username"], now, now, c["id"]))
    audit(conn, user, "hrm_comp_apply", f"{c['ref']}: {len(todo)} salary rows from {eff}")
    return None


def _post(conn, inst, ctx, step_key, decision, user, data):
    c = _cycle_of(conn, inst)
    if c and inst["status"] == "open":
        st = "approved" if inst["current_step"] == "apply" else "in_review"
        conn.execute("UPDATE hrm_comp_cycles SET status=?, updated_at=? WHERE id=?", (st, utcnow(), c["id"]))
    return None


def _on_close(conn, inst, status, outcome):
    c = _cycle_of(conn, inst)
    if not c:
        return
    st = "applied" if status == "completed" else "open"      # HR rejected / withdrawn: back to the managers' stage
    conn.execute("UPDATE hrm_comp_cycles SET status=?, wf_instance_id=?, updated_at=? WHERE id=?",
                 (st, c["wf_instance_id"] if st == "applied" else None, utcnow(), c["id"]))
    if status == "rejected":        # the managers may revise again: undo their hand-in and tell them
        conn.execute("UPDATE hrm_comp_proposals SET submitted_at=NULL, submitted_by=NULL WHERE cycle_id=? "
                     "AND status='open'", (c["id"],))
        mgrs = usernames_of(conn, {r["manager_employee_id"] for r in conn.execute(
            "SELECT DISTINCT e.manager_employee_id FROM hrm_comp_proposals p JOIN prob_employees e ON "
            "e.id=p.employee_id WHERE p.cycle_id=? AND e.manager_employee_id IS NOT NULL", (c["id"],)).fetchall()}).values()
        bell(conn, mgrs, f"hrm:comp:returned:{c['id']}:{inst['id']}", "Merit proposals returned",
             f"{c['ref']}: HR sent the proposals back for revision", f"/hr/comp/cycles/{c['id']}")


wf.PRE_HOOKS["pf_comp_cycle"] = _pre
wf.HOOKS["pf_comp_cycle"] = _post
wf.ON_CLOSE["pf_comp_cycle"] = _on_close


# ---- reading --------------------------------------------------------------------------
def cycles(user):
    """HR (comp view): every cycle. A line manager: the cycles that hold a direct report."""
    conn = get_db()
    try:
        if can(user, VIEW):
            rows = conn.execute("SELECT c.*, (SELECT COUNT(*) FROM hrm_comp_proposals p WHERE p.cycle_id=c.id) AS n "
                                "FROM hrm_comp_cycles c ORDER BY c.id DESC LIMIT 200").fetchall()
        else:
            me = my_emp(conn, user)
            rows = conn.execute(
                "SELECT c.*, COUNT(p.id) AS n FROM hrm_comp_cycles c JOIN hrm_comp_proposals p ON p.cycle_id=c.id "
                "JOIN prob_employees e ON e.id=p.employee_id WHERE e.manager_employee_id=? AND c.status NOT IN "
                "('draft','cancelled') GROUP BY c.id ORDER BY c.id DESC", (me or -1,)).fetchall() if me else []
        return [dict(r) for r in rows]
    finally:
        conn.close()


def cycle_detail(user, cid, lang="en"):
    """None when the user may see nothing of the cycle (404, never 403)."""
    conn = get_db()
    try:
        c = _cycle(conn, cid)
        if not c:
            return None
        me = my_emp(conn, user)
        hr = can(user, VIEW)
        amounts = show_amounts(user)        # band position is pay information too
        sql, params = scope_clause(user, "e")
        q = ("SELECT p.*, e.employee_code, e.employee_name, e.name_ar, e.manager_employee_id, "
             "CASE WHEN p.status='open' AND " + LEAVING.replace("?", "c.effective_from") + " THEN 1 ELSE 0 END AS leaving, "
             "g.name_en AS g_en, g.name_ar AS g_ar, g.name_tr AS g_tr FROM hrm_comp_proposals p "
             "JOIN prob_employees e ON e.id=p.employee_id JOIN hrm_comp_cycles c ON c.id=p.cycle_id "
             "LEFT JOIN hrm_grades g ON g.id=p.grade_id WHERE p.cycle_id=?")
        if hr:
            rows = conn.execute(q + f" AND {sql} ORDER BY e.employee_code", [cid] + params).fetchall()
        elif me:
            rows = conn.execute(q + " AND e.manager_employee_id=? ORDER BY e.employee_code", (cid, me)).fetchall()
        else:
            rows = []
        if not hr and (not rows or c["status"] in ("draft", "cancelled")):
            return None
        props = []
        on = c["effective_from"] or today()
        from app.hrm.er.services import raise_holds
        holds = raise_holds(conn, {r["employee_id"] for r in rows})
        in_force, live = bands_on(conn, on), hr and c["status"] in ("open", "in_review", "approved")
        basics, later = (basics_on(conn, on), _later_basics(conn, on)) if live else ({}, set())
        for r in rows:
            p = dict(r)
            band = in_force.get(p["grade_id"])
            p["name"] = (p["name_ar"] if lang == "ar" and p["name_ar"] else p["employee_name"])
            p["grade"] = p.get(f"g_{lang}") or p.get("g_en")
            p["flag_now"] = band_flag(band, p["current_basic"]) if amounts else None
            p["flag_new"] = band_flag(band, p["proposed_basic"] or p["current_basic"]) if amounts else None
            p["compa_now"] = compa(band, p["current_basic"]) if amounts else None
            p["compa_new"] = compa(band, p["proposed_basic"]) if amounts else None
            p["stale"] = bool(live and p["status"] == "open" and not p["leaving"]
                              and _stale(p, basics.get(p["employee_id"]), later))
            p["outside"] = outside_guide(c, p["proposed_pct"])
            p["mine"] = bool(me and p["manager_employee_id"] == me)
            p["self"] = bool(me and p["employee_id"] == me)
            p["hold"] = None if p["self"] else holds.get(p["employee_id"])
            props.append(p)
        # the last shared appraisal result, only on lines whose review this user may open (their team, or HR
        # performance in scope); information only, never a raise formula
        from app.hrm.perf.services import last_shared_rating
        seen = [p["employee_id"] for p in props if p["self"] or p["mine"] or can(user, "hrm_perf_view")]
        last = last_shared_rating(conn, seen)
        for p in props:
            p["last_rating"] = last.get(p["employee_id"])
        c["proposals"] = props
        c["summary"] = summarize(c, props)
        c["hr_review_open"] = _hr_review_open(conn, c)
        c["n_stale"] = sum(1 for p in props if p["stale"])
        c["team_open"] = [p for p in props if p["mine"] and not p["submitted_at"]]
        c["unsubmitted_teams"] = len({p["manager_employee_id"] for p in props
                                      if not p["submitted_at"] and p["manager_employee_id"]})
        return c
    finally:
        conn.close()


def _stale(p, cur, later):
    """The apply would refuse this row: the basic moved since the snapshot, or a later basic exists."""
    return not cur or str(cur["amount"]) != p["current_basic"] or p["employee_id"] in later


def summarize(c, props):
    live = [p for p in props if p["status"] != "rejected" and not p["leaving"]]
    cur = sum((Decimal(p["current_basic"]) for p in live if p["current_basic"]), Decimal("0"))
    new = sum((Decimal(p["proposed_basic"] or p["current_basic"]) for p in live if p["current_basic"]), Decimal("0"))
    pcts = [Decimal(p["proposed_pct"]) for p in live if p["proposed_pct"] not in (None, "")]
    bp = dec(c.get("budget_pct"))
    budget = k.money(cur * bp / HUNDRED) if bp is not None else None
    inc = k.money(new - cur)
    return {"count": len(props), "live": len(live), "proposed": len(pcts),
            "rejected": sum(1 for p in props if p["status"] == "rejected"),
            "avg_pct": (sum(pcts) / len(pcts)).quantize(Decimal("0.01")) if pcts else None,
            "max_pct": max(pcts) if pcts else None,
            "total_current": k.money(cur), "total_increase": inc, "budget": budget,
            "use_pct": (inc / budget * HUNDRED).quantize(Decimal("0.1")) if budget else None,
            "over_budget": bool(budget is not None and inc > budget),
            "outside": sum(1 for p in live if p["outside"])}


def fm_threshold():
    return wf._settings().get("p24_fm_threshold_pct")


def employee_view(user, emp_id, lang="en"):
    """Salary of record for one employee, or None (404). amounts: self always; others need
    hrm_comp_view + hrm_pay_amounts_view. History is withheld when amounts are (a masked list of
    dates would still tell a manager when their report got a rise). Every viewing of another
    person's pay is audited."""
    conn = get_db()
    try:
        emp = employee(conn, emp_id, lang)
        lvl = level(conn, user, emp, VIEW)
        if not lvl:
            return None
        show = lvl == "self" or (lvl == "hr" and show_amounts(user))
        on = today()
        cur = k.salary_on(conn, emp_id, on)
        band = band_on(conn, emp.get("grade_id"), on)
        basic = cur.get("basic")
        out = {"emp": emp, "level": lvl, "show": show, "has_record": bool(cur), "band": band if show else None,
               "current": [{"component": c, **v} for c, v in sorted(cur.items())] if show else [],
               "flag": band_flag(band, basic and basic["amount"]) if show else None,
               "compa": compa(band, basic and basic["amount"]) if show else None, "history": [], "proposals": []}
        if show:
            out["history"] = [dict(r) for r in conn.execute(
                "SELECT * FROM hrm_salaries WHERE employee_id=? ORDER BY COALESCE(valid_from,'') DESC, id DESC LIMIT 120",
                (emp_id,)).fetchall()]
            out["names"] = {code: a.get(f"name_{lang}") or a["name_en"] for code, a in k.allowances(conn).items()}
            out["proposals"] = [dict(r) for r in conn.execute(
                "SELECT p.*, c.ref, c.name AS cycle_name, c.status AS cycle_status FROM hrm_comp_proposals p "
                "JOIN hrm_comp_cycles c ON c.id=p.cycle_id WHERE p.employee_id=? "
                + ("" if lvl == "hr" else "AND p.status='applied' ") + "ORDER BY p.id DESC", (emp_id,)).fetchall()]
            if lvl != "self":
                audit(conn, user, "hrm_comp_salary_view", f"{emp['employee_code']}")
                conn.commit()
        return out
    finally:
        conn.close()


def employee_by_code(user, code):
    conn = get_db()
    try:
        r = conn.execute("SELECT id FROM prob_employees WHERE employee_code=? AND COALESCE(is_deleted,0)=0",
                         ((code or "").strip(),)).fetchone()
        return r["id"] if r else None
    finally:
        conn.close()


# ---- cross-surface --------------------------------------------------------------------
def my_work_items(user):
    """(i18n key, English, count, url): a line manager's proposals still to hand in."""
    conn = get_db()
    try:
        me = my_emp(conn, user)
        if not me:
            return []
        out = []
        for r in conn.execute("SELECT c.id, c.ref, COUNT(p.id) AS n FROM hrm_comp_cycles c JOIN hrm_comp_proposals p "
                              "ON p.cycle_id=c.id JOIN prob_employees e ON e.id=p.employee_id WHERE c.status='open' "
                              "AND p.submitted_at IS NULL AND e.manager_employee_id=? GROUP BY c.id, c.ref",
                              (me,)).fetchall():
            out.append(("hrm.comp.mw.proposals", f"Merit proposals to hand in · {r['ref']}", r["n"],
                        f"/hr/comp/cycles/{r['id']}"))
        return out
    finally:
        conn.close()


def search(user, q):
    if not can(user, VIEW):
        return []
    conn = get_db()
    try:
        like = f"%{q.lower()}%"
        return [{"type": "comp_cycle", "name": f"{r['ref']} · {r['name']}", "sub": "Merit review cycle",
                 "url": f"/hr/comp/cycles/{r['id']}"} for r in conn.execute(
            "SELECT id, ref, name FROM hrm_comp_cycles WHERE LOWER(ref) LIKE ? OR LOWER(name) LIKE ? "
            "ORDER BY id DESC LIMIT 5", (like, like)).fetchall()]
    finally:
        conn.close()
