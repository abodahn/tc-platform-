"""Payroll items no salary of the leaver will take any more: adjustments and imported inputs dated after the
exit month, penalty days carried out of it, and what a locked month left behind. Finance answers each one on
the settlement step: it becomes a settlement line, or it is not taken and says why (a line of 0.00). Nobody
approves or pays the settlement while one is unanswered; completion closes the items themselves."""
from decimal import Decimal

from app.db import utcnow
from app.hrm import contracts as k
from app.hrm.core import services as S
from app.hrm.payroll.constants import INPUT_CODES

_LOCKED = "(SELECT period FROM hrm_pay_periods WHERE status IN ('locked','paid'))"
_DEDUCTS = ("medical_exam", "premium_card")          # the input amounts payroll takes off (calculator.py)


def still_open(conn, x):
    """[{src, src_id, label, reason, period, days, amount}] amount: signed Decimal, or None = payroll has no
    price for it here (a count of hours or meals; a penalty day without a salary on file)."""
    from app.hrm.payroll_engine.settlement import penalty_day
    emp, month, out = x["employee_id"], x["lwd"][:7], []
    for r in conn.execute("SELECT id, target_period, label, category, amount, reason FROM hrm_pay_adjustments WHERE "
                          "employee_id=? AND status IN ('pending','approved') AND (target_period>? OR target_period IN "
                          f"{_LOCKED}) ORDER BY id", (emp, month)).fetchall():
        amt = k.money(r["amount"])
        out.append({"src": "adj", "src_id": r["id"], "label": r["label"] or r["target_period"], "reason": r["reason"],
                    "period": r["target_period"], "days": None, "amount": -amt if r["category"] == "DEDUCTION" else amt})
    pens = conn.execute("SELECT id, period, days, reason FROM hrm_penalty_ledger WHERE employee_id=? AND ("
                        "(kind='manual' AND status IN ('pending','approved') AND period>?) OR "
                        f"(kind='manual' AND status='pending' AND period IN {_LOCKED}) OR "
                        "(kind='carried' AND status='approved' AND period=?)) ORDER BY id", (emp, month, month)).fetchall()
    # carried: the exit month's row only. A later month's row is what is left of the same days
    rate = penalty_day(conn, emp, x["lwd"]) if pens else None
    for r in pens:
        out.append({"src": "pen", "src_id": r["id"], "label": r["period"], "reason": r["reason"], "period": r["period"],
                    "days": r["days"], "amount": None if rate is None else -k.money(rate * Decimal(r["days"]))})
    for r in conn.execute("SELECT i.id, i.period, i.code, i.value FROM hrm_pay_inputs i JOIN hrm_pay_batches b ON b.id=i.batch_id "
                          "WHERE i.employee_id=? AND i.status='ok' AND i.period>? AND b.status IN ('staged','approved') "
                          "ORDER BY i.id", (emp, month)).fetchall():
        v, money = Decimal(r["value"] or "0"), INPUT_CODES.get(r["code"], ("", "qty"))[1] == "amount"
        if v:
            out.append({"src": "inp", "src_id": r["id"], "label": r["code"], "reason": None, "period": r["period"],
                        "days": None if money else str(v),
                        "amount": None if not money else k.money(-v if r["code"] in _DEDUCTS else v)})
    return out


def _answers(conn, xid):
    return {(r["src"], r["src_id"]): k.money(r["amount"]) for r in conn.execute(
        "SELECT src, src_id, amount FROM hrm_exit_lines WHERE exit_id=? AND src IS NOT NULL", (xid,)).fetchall()}


def unanswered(conn, x):
    have = _answers(conn, x["id"])
    return [i for i in still_open(conn, x) if (i["src"], i["src_id"]) not in have]


def error(conn, x):
    """Why the settlement cannot go on: an item without an answer, or an answer whose item has changed since."""
    items, have = {(i["src"], i["src_id"]): i["amount"] for i in still_open(conn, x)}, _answers(conn, x["id"])
    if any(key not in items or (amt and amt != items[key]) for key, amt in have.items()):
        return "hrm.exit.err.items_changed"
    return "hrm.exit.err.items_open" if set(items) - set(have) else None


def answer(conn, x, user, form):
    """One item becomes a settlement line (do=add) or is left out with a reason (do=dismiss). -> error | None."""
    key = (form.get("src"), S.to_int(form.get("src_id")))
    it = next((i for i in unanswered(conn, x) if (i["src"], i["src_id"]) == key), None)
    if not it:
        return "hrm.exit.err.item_gone"
    add, why = form.get("do") == "add", (form.get("reason") or "").strip()[:300]
    if add and it["amount"] is None:
        return "hrm.exit.err.item_amount"
    if not add and not why:
        return "hrm.exit.err.reason"
    conn.execute("INSERT INTO hrm_exit_lines (exit_id, label, amount, reason, days, src, src_id, created_by, created_at) "
                 "VALUES (?,?,?,?,?,?,?,?,?)",
                 (x["id"], it["label"][:80], str(it["amount"]) if add else "0.00", why or it["reason"] or it["period"], it["days"],
                  it["src"], it["src_id"], user.get("username"), utcnow()))
    S.audit(conn, user, "hrm_exit_item", f"{x['reference']}: {it['src']} {it['src_id']} ({it['period']}) open -> "
            + ("settlement line" if add else f"not taken: {why[:200]}"))
    return None


def close(conn, x, user):
    """Completion: every answered item is closed where it came from, so nothing waits for a month that never comes."""
    by, now = (user or {}).get("username"), utcnow()
    for r in conn.execute("SELECT src, src_id, amount, reason FROM hrm_exit_lines WHERE exit_id=? AND src IS NOT NULL",
                          (x["id"],)).fetchall():
        taken = bool(k.money(r["amount"]))
        note = (f"in the final settlement {x['reference']}" if taken else f"not taken ({x['reference']}): {r['reason']}")[:300]
        if r["src"] == "adj":
            if taken:           # an expense claim paid this way is paid; one left out goes back to Finance (expenses sync)
                conn.execute("UPDATE hrm_exp_claims SET status='paid', pay_method='direct', paid_at=?, paid_by=?, pay_note=?, "
                             "updated_at=? WHERE pay_adjustment_id=? AND status='to_payroll'", (now, by, note[:200], now, r["src_id"]))
            conn.execute("UPDATE hrm_pay_adjustments SET status='void', checker=?, decided_at=?, decision_reason=? WHERE id=? AND "
                         "status IN ('pending','approved')", (by, now, note, r["src_id"]))
        elif r["src"] == "pen":
            conn.execute("UPDATE hrm_penalty_ledger SET status='void', checker=? WHERE id=?", (by, r["src_id"]))
            conn.execute("UPDATE hrm_penalty_ledger SET status='void', checker=? WHERE employee_id=? AND kind='carried' "
                         "AND status='approved' AND period>?", (by, x["employee_id"], x["lwd"][:7]))
        else:
            conn.execute("UPDATE hrm_pay_inputs SET status='settled', error=? WHERE id=?", (note, r["src_id"]))
        S.audit(conn, user, "hrm_exit_item_closed", f"{x['reference']}: {r['src']} {r['src_id']} -> closed, "
                + ("settled" if taken else "not taken"))
