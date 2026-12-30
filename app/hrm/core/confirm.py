"""Two-person confirmations the HR core owns, all on one page (/hr/confirmations):

  bank account    a new or changed payment account waits in hrm_bank_requests; payroll keeps paying the
                  old one until somebody else who may see pay confirms it. The employee hears of it when it
                  is asked for and when it is decided.
  agreed salary   the accepted offer's salary becomes the salary of record only when payroll confirms it.
  raise threshold a change of p24_fm_threshold_pct waits for the factory manager or the CEO.
Functions that take `conn` never commit."""
from datetime import date, timedelta

from app.db import get_db, utcnow
from app.hrm import contracts as k
from app.security import user_has_permission, user_permissions

from . import pii
from . import services as S

PAY = "hrm_pay_amounts_view"
THRESHOLD = "p24_fm_threshold_pct"
THRESHOLD_ROLES = ("factory_manager", "ceo")


def bell_money(conn, title, message, key, exclude=()):
    """The payroll manager and the HR manager: the two who may confirm pay items."""
    for r in conn.execute("SELECT username FROM users WHERE is_active=1 AND role IN ('payroll_manager','hr_manager')").fetchall():
        if r["username"] not in exclude:
            S.bell(conn, title, message, "/hr/confirmations", f"{key}:{r['username']}", r["username"])


def _scoped(conn, user, emp_id):
    """The employee row when `user` may confirm pay items about them, else Err (never about themselves)."""
    emp = S.get_employee(conn, emp_id)
    sql, args = S.dept_scope_sql(user, "e")
    if not emp or not user_has_permission(user, PAY) or not conn.execute(
            f"SELECT 1 FROM prob_employees e WHERE e.id=? AND {sql}", [emp_id] + args).fetchone():
        raise S.Err("hrm.core.err.forbidden")
    if S.my_employee_id(user, conn) == emp_id:
        raise S.Err("hrm.core.err.self_edit")
    return emp


# ---- bank account --------------------------------------------------------------------------
def _dest(r):
    """'bank ••1234' for the audit trail and the page: never the whole number."""
    return "-" if not r else r["channel"] + (f" ••{r['account_last4']}" if r["account_last4"] else "")


def _banks(conn, ids):
    """{employee id: the bank account in force today}; one query."""
    t, ids = S.today().isoformat(), sorted(set(ids))
    return {r["employee_id"]: dict(r) for r in conn.execute(       # the newest comes last and wins
        f"SELECT * FROM hrm_bank_accounts WHERE employee_id IN ({','.join('?' * len(ids))}) AND COALESCE(valid_from,'')<=? AND "
        "(valid_to IS NULL OR valid_to='' OR valid_to>=?) ORDER BY COALESCE(valid_from,''), id", (*ids, t, t)).fetchall()} if ids else {}


def current_bank(conn, emp_id):
    return _banks(conn, [emp_id]).get(emp_id)


def _tell(conn, emp_id, title, message, key):
    who = S.username_of_employee(conn, emp_id)
    if who:
        S.bell(conn, title, message, "/hr/me/profile", key, who, "warning")


def request_bank(conn, emp, form, user):
    """Store the typed account as waiting; an older waiting one is replaced."""
    ch, acct = form.get("channel"), pii.clean(form.get("account"))
    if ch not in S.BANK_CHANNELS or (ch != "cash" and not acct) or (acct and not acct.isalnum()):
        raise S.Err("hrm.core.err.bank")
    vf = S.iso(form.get("valid_from")) or S.today().isoformat()
    conn.execute("UPDATE hrm_bank_requests SET status='replaced', decided_by=?, decided_at=? WHERE employee_id=? AND "
                 "status='pending'", (user.get("username"), utcnow(), emp["id"]))
    new = {"channel": ch, "account_last4": acct[-4:] if acct else None}
    rid = conn.execute("INSERT INTO hrm_bank_requests (employee_id, channel, bank_code, account_enc, account_last4, valid_from, "
                       "status, created_by, created_at) VALUES (?,?,?,?,?,?,'pending',?,?)",
                       (emp["id"], ch, (form.get("bank_code") or "").strip()[:20] or None, pii.enc(acct) if acct else None,
                        new["account_last4"], vf, user.get("username"), utcnow())).lastrowid
    S.audit(conn, user, "hrm_bank_request", f"{emp['employee_code']}: {_dest(current_bank(conn, emp['id']))} -> {_dest(new)} "
                                            f"from {vf}, waiting for a second person")
    _tell(conn, emp["id"], "Your payment account is being changed", f"New account ({_dest(new)}) waits for a second check. "
          "Tell HR if you did not ask for this.", f"hrm:bankreq:{rid}")
    bell_money(conn, "Payment account to confirm", f"{emp['employee_code']} — new payment account waiting for a second person",
               f"hrm:bankreq:{rid}", exclude=(user.get("username"),))
    return rid


def write_bank(conn, emp_id, r, valid_from, user):
    """The confirmed account becomes the one payroll reads from valid_from on."""
    prev = (date.fromisoformat(valid_from) - timedelta(days=1)).isoformat()
    conn.execute("UPDATE hrm_bank_accounts SET valid_to=? WHERE employee_id=? AND valid_to IS NULL", (prev, emp_id))
    conn.execute("INSERT INTO hrm_bank_accounts (employee_id, channel, bank_code, account_enc, account_last4, "
                 "valid_from, created_by, created_at) VALUES (?,?,?,?,?,?,?,?)",
                 (emp_id, r["channel"], r["bank_code"], r["account_enc"], r["account_last4"], valid_from,
                  r.get("created_by") or user.get("username"), utcnow()))


def decide_bank(rid, ok, user):
    """Confirm: another person than the one who typed it. Reject: that person too, to withdraw it."""
    def go(conn):
        r = conn.execute("SELECT * FROM hrm_bank_requests WHERE id=?", (rid,)).fetchone()
        if not r:
            raise S.Err("hrm.core.err.not_found")
        r = dict(r)
        emp = (S._guard_hr_write(conn, user, r["employee_id"]) if not ok and r["created_by"] == user.get("username")
               else _scoped(conn, user, r["employee_id"]))
        if ok and r["created_by"] == user.get("username"):
            raise S.Err("hrm.core.err.second_person")
        if not (conn.execute("UPDATE hrm_bank_requests SET status=?, decided_by=?, decided_at=? WHERE id=? AND status='pending'",
                             ("confirmed" if ok else "rejected", user.get("username"), utcnow(), rid)).rowcount or 0):
            raise S.Err("hrm.core.err.decided")
        old = current_bank(conn, emp["id"])
        if ok:
            vf = max(r["valid_from"], S.today().isoformat())       # never before the confirmation itself
            write_bank(conn, emp["id"], r, vf, user)
            _tell(conn, emp["id"], "Your payment account was changed", f"Your pay goes to {_dest(r)} from {vf}. "
                  "Tell HR if you did not ask for this.", f"hrm:bankreq:{rid}:done")
        else:
            _tell(conn, emp["id"], "Payment account not changed", f"The new account ({_dest(r)}) was not accepted; your pay "
                  "goes where it went before.", f"hrm:bankreq:{rid}:done")
        S.audit(conn, user, "hrm_bank_confirm" if ok else "hrm_bank_reject",
                f"{emp['employee_code']}: {_dest(old)} -> {_dest(r)}, asked by {r['created_by']}")
    return S._run(go)


def bank_waiting(conn, emp_id):
    r = conn.execute("SELECT * FROM hrm_bank_requests WHERE employee_id=? AND status='pending' ORDER BY id DESC LIMIT 1",
                     (emp_id,)).fetchone()
    return dict(r, dest=_dest(r)) if r else None


# ---- agreed salary of the accepted offer ----------------------------------------------------
def agreed_salary(conn, emp):
    """{basic, allowances, currency, ref} of the accepted offer that led to THIS employment, while the
    active employee has no basic salary of record; else None."""
    if S.status_of(emp) != "active" or not emp.get("hire_date"):
        return None
    gone = max([ev["effective_date"] for ev in k.events(conn, employee_id=emp["id"], kind="exited")] or [""])
    if conn.execute("SELECT 1 FROM hrm_salaries WHERE employee_id=? AND component='basic' AND "      # after a rehire the pay
                    "(valid_to IS NULL OR valid_to>=?) AND valid_from>? LIMIT 1",     # of the earlier service does not count
                    (emp["id"], emp["hire_date"], gone)).fetchone():
        return None
    o = conn.execute("SELECT id, basic_salary, allowances, currency, created_at FROM hrm_offers WHERE status='accepted' AND "
                     "(id=? OR employee_id=?) ORDER BY id DESC LIMIT 1", (emp.get("offer_id") or 0, emp["id"])).fetchone()
    if not o or not o["basic_salary"]:
        return None
    if gone and (o["created_at"] or "")[:10] <= gone:
        return None                      # the offer of an employment that ended
    return {"basic": k.money(o["basic_salary"]), "allowances": k.money(o["allowances"]) if o["allowances"] else None,
            "currency": o["currency"] or "EGP", "ref": f"offer:{o['id']}", "from": emp["hire_date"]}


def confirm_salary(emp_id, user):
    def go(conn):
        emp = _scoped(conn, user, emp_id)
        # two confirmers at once: the second waits on this row and then finds the salary on record
        conn.execute("UPDATE prob_employees SET updated_at=? WHERE id=?", (utcnow(), emp_id))
        a = agreed_salary(conn, emp)
        if not a:
            raise S.Err("hrm.core.err.decided")
        for comp in ("basic", "allowances"):
            if a[comp]:
                k.set_salary(conn, emp_id, comp, a[comp], a["from"], a["currency"], source=a["ref"], by=user.get("username"))
        S.audit(conn, user, "hrm_salary_agreed", f"{emp['employee_code']}: {a['ref']} is the salary of record from {a['from']}")
    return S._run(go)


# ---- raise threshold ------------------------------------------------------------------------
def may_decide_threshold(user):
    return (user or {}).get("role") in THRESHOLD_ROLES or "*" in user_permissions(user)


def hold_threshold(conn, change_id, old, new, who):
    """Called by the settings writer: the change waits for the factory manager / CEO, who hear of it."""
    conn.execute("UPDATE hrm_adm_setting_changes SET status='superseded' WHERE key=? AND status='to_confirm' AND id<>?",
                 (THRESHOLD, change_id))
    conn.execute("UPDATE hrm_adm_setting_changes SET status='to_confirm' WHERE id=?", (change_id,))
    for r in conn.execute("SELECT username FROM users WHERE is_active=1 AND role IN (?,?)", THRESHOLD_ROLES).fetchall():
        S.bell(conn, "Raise limit change to confirm", f"{who} asks to change the raise limit from {old or '-'}% to {new or '-'}%",
               "/hr/confirmations", f"hrm:threshold:{change_id}:{r['username']}", r["username"], "warning")


def decide_threshold(change_id, ok, user):
    from app.hrm.admin import services as AD

    def go(conn):
        r = conn.execute("SELECT * FROM hrm_adm_setting_changes WHERE id=? AND key=?", (change_id, THRESHOLD)).fetchone()
        if not r:
            raise S.Err("hrm.core.err.not_found")
        own = r["requested_by"] == user.get("username")
        if ok and own:
            raise S.Err("hrm.core.err.second_person")
        if not may_decide_threshold(user) and not (own and not ok):
            raise S.Err("hrm.core.err.forbidden")
        if not (conn.execute("UPDATE hrm_adm_setting_changes SET status=? WHERE id=? AND status='to_confirm'",
                             ("pending" if ok else "cancelled", change_id)).rowcount or 0):
            raise S.Err("hrm.core.err.decided")
        S.audit(conn, user, "hrm_threshold_confirm" if ok else "hrm_threshold_reject",
                f"{THRESHOLD}: {r['old_value'] or '-'} -> {r['new_value'] or '-'}, asked by {r['requested_by']}")
        if not own:
            S.bell(conn, "Raise limit change decided", f"The change to {r['new_value'] or '-'}% was "
                   f"{'confirmed' if ok else 'refused'}", "/hr/settings/lifecycle", f"hrm:threshold:{change_id}:done",
                   r["requested_by"])
    err = S._run(go)
    if ok and not err:
        AD.apply_due()                   # due today: written now; a later day waits for its date
    return err


def threshold_waiting(conn):
    r = conn.execute("SELECT * FROM hrm_adm_setting_changes WHERE key=? AND status='to_confirm' ORDER BY id DESC LIMIT 1",
                     (THRESHOLD,)).fetchone()
    return dict(r) if r else None


# ---- the page --------------------------------------------------------------------------------
def waiting(user, lang="en"):
    """Everything that waits for a second person and that this user may decide or at least see."""
    conn = get_db()
    try:
        thr = threshold_waiting(conn) if may_decide_threshold(user) or user_has_permission(user, "hrm_core_manage") else None
        n = 1 if thr and may_decide_threshold(user) and thr["requested_by"] != (user or {}).get("username") else 0
        if not user_has_permission(user, PAY):          # the limit is a percent, nobody's pay
            return {"bank": [], "salary": [], "imports": [], "threshold": thr, "n": n}
        sql, args = S.dept_scope_sql(user, "e")
        me, who = S.my_employee_id(user, conn), user.get("username")
        rows = [r for r in conn.execute(
            "SELECT r.*, e.employee_code, e.employee_name, e.name_ar FROM hrm_bank_requests r JOIN prob_employees e ON "
            f"e.id=r.employee_id WHERE r.status='pending' AND {sql} ORDER BY r.id LIMIT 200", args).fetchall()
            if r["employee_id"] != me]
        now = _banks(conn, [r["employee_id"] for r in rows])
        bank = [dict(r, dest=_dest(r), old=_dest(now.get(r["employee_id"])), mine=r["created_by"] == who) for r in rows]
        salary = []
        for r in conn.execute(
                "SELECT DISTINCT e.* FROM prob_employees e JOIN hrm_offers o ON o.employee_id=e.id AND o.status='accepted' "
                f"WHERE {S.ACTIVE_SQL} AND COALESCE(e.is_deleted,0)=0 AND {sql} AND NOT EXISTS (SELECT 1 FROM hrm_salaries s "
                "WHERE s.employee_id=e.id AND s.component='basic' AND s.valid_from>=e.hire_date "
                "AND (s.valid_to IS NULL OR s.valid_to>=e.hire_date)) "
                "ORDER BY e.id LIMIT 200", args).fetchall():
            a = agreed_salary(conn, dict(r)) if r["id"] != me else None
            if a:
                salary.append(dict(a, employee_id=r["id"], employee_code=r["employee_code"], employee_name=r["employee_name"],
                                   name_ar=r["name_ar"]))
        imports = [dict(r) for r in conn.execute(
            "SELECT * FROM hrm_import_batches WHERE status IN ('staged','applying') AND (with_salary=1 OR with_bank=1) AND "
            "created_by<>? ORDER BY id DESC LIMIT 20", (who,)).fetchall()]
        n += sum(1 for b in bank if not b["mine"]) + len(salary) + len(imports)
        return {"bank": bank, "salary": salary, "imports": imports, "threshold": thr, "n": n}
    finally:
        conn.close()
