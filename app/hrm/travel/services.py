"""HR lane I — business travel: traveller profile, trip request + approval, itinerary, advance, expense link.

Workflow trv_travel (processes.py), subject 'travel', context employee_id:
  manager (direct manager, decision; reject -> notify the traveller) ->
  hr (HR manager, decision; reject -> notify) -> booking (travel coordinator / personnel:
  the itinerary is booked; needs at least one leg; reject = cannot be booked, ends it) -> booked.
Cancelling a booked trip withdraws its payroll advance while that is still in approval, and
rings payroll (and flags the trip) when the advance is already approved or paid out.
Close hook keeps hrm_trv_requests.status in step with the instance.

Who sees a trip: the traveller, whoever filed it, the traveller's direct manager, anyone with
an open task on it, and hrm_travel_view (limited to users.scope_department like employee files).
Passport number is encrypted (lane A pii) and shown masked unless hrm_sensitive_view; its expiry
date is masked the same way for anyone but the traveller. Revealing either is audited.
The travel advance is a payroll advance (lane C app.hrm.payroll.advances.request: manager ->
payroll manager -> finance). When Finance settles the linked expense claim, what is still owed on
the advance comes off it first (settle_advance); anything left keeps coming off the pay. The claim is
a soft link (a reference string) to the expenses module — that code is never imported here.
"""
from datetime import date, timedelta

from app.db import get_db, utcnow
from app.hrm import contracts as k
from app.hrm import workflow as wf
from app.hrm.core import pii
from app.hrm.core import services as S
from app.security import user_has_permission

PROCESS = "trv_travel"
VIEW, MANAGE = "hrm_travel_view", "hrm_travel_manage"   # approving is the workflow step owners
TRIP_TYPES = ("domestic", "international")
TRANSPORT = ("air", "train", "bus", "car", "other")
LEG_KINDS = ("flight", "train", "bus", "car", "hotel", "other")
STATUSES = ("in_approval", "booked", "rejected", "cancelled")
SEATS = ("", "window", "aisle")
NO_CLAIM = "(none)"       # expense_ref sentinel: the trip has no claim (never a valid typed reference)
MEALS = ("", "regular", "vegetarian", "halal", "other")


class Err(Exception):
    pass


def _s(v, n=200):
    return " ".join(str(v or "").split())[:n]


def _money(v, required=False):
    """Decimal >= 0 (or None when blank and not required). Raises Err."""
    d = S.dec(v)
    if d is None:
        if required or str(v or "").strip():
            raise Err("hrm.trv.err.amount")
        return None
    d = k.money(d)
    if d < 0:
        raise Err("hrm.trv.err.amount")
    return d


def _date(v):
    try:
        return date.fromisoformat(S.iso(v, required=True))
    except S.Err:
        raise Err("hrm.trv.err.date")


# ---- visibility -------------------------------------------------------------------------------
def _scope(user, conn):
    """(sql, args) on hrm_trv_requests r JOIN prob_employees e."""
    if user_has_permission(user, (VIEW, MANAGE)):
        return S.dept_scope_sql(user, "e")
    me = wf._employee_of_user(conn, user["id"])
    return "(r.employee_id=? OR r.requested_by=? OR e.manager_employee_id=?)", [me or -1, user["id"], me or -1]


def _has_task(user, inst_id):
    return bool(inst_id) and any(t["instance_id"] == inst_id for t in wf.pending_for(user))


def listing(user, f, lang="en"):
    conn = get_db()
    try:
        sql, args = _scope(user, conn)
        where = [sql]
        if f.get("status") in STATUSES:
            where.append("r.status=?")
            args.append(f["status"])
        q = _s(f.get("q"), 80)
        if q:
            where.append("(LOWER(COALESCE(r.ref,'')) LIKE LOWER(?) OR LOWER(r.destination) LIKE LOWER(?) "
                         "OR LOWER(e.employee_code) LIKE LOWER(?) OR LOWER(e.employee_name) LIKE LOWER(?))")
            args += [f"%{q}%"] * 4
        rows = conn.execute(
            "SELECT r.*, e.employee_code, e.employee_name, e.name_ar, "
            "(SELECT step_key FROM hrm_wf_tasks t WHERE t.instance_id=r.wf_instance_id AND t.status='open' "
            "ORDER BY t.id LIMIT 1) AS open_step FROM hrm_trv_requests r JOIN prob_employees e ON e.id=r.employee_id "
            "WHERE " + " AND ".join(where) + " ORDER BY r.depart_date DESC, r.id DESC LIMIT 300", args).fetchall()
        return [dict(r, display_name=(r["name_ar"] if lang == "ar" and r["name_ar"] else r["employee_name"]))
                for r in rows]
    finally:
        conn.close()


def get(user, rid, lang="en"):
    """The trip with its legs, or None when this user may not see it (IDOR-safe)."""
    conn = get_db()
    try:
        sql, args = _scope(user, conn)
        r = conn.execute("SELECT r.* FROM hrm_trv_requests r JOIN prob_employees e ON e.id=r.employee_id "
                         f"WHERE r.id=? AND {sql}", [rid] + args).fetchone()
        if not r:
            r = conn.execute("SELECT * FROM hrm_trv_requests WHERE id=?", (rid,)).fetchone()
            if not r or not _has_task(user, r["wf_instance_id"]):
                return None
        t = dict(r)
        t["emp"] = S.get_employee(conn, t["employee_id"], lang)
        t["legs"] = [dict(x) for x in conn.execute("SELECT * FROM hrm_trv_legs WHERE request_id=? "
                                                   "ORDER BY leg_date, COALESCE(leg_time, ''), id", (rid,)).fetchall()]
        t["legs_cost"] = sum((k.money(x["cost"]) for x in t["legs"] if x["cost"]), k.money(0))
        me = wf._employee_of_user(conn, user["id"])
        t["mine"] = me == t["employee_id"] or t["requested_by"] == user["id"]
        t["is_traveller"] = me == t["employee_id"]
        t["can_edit_legs"] = t["status"] in ("in_approval", "booked") and (
            user_has_permission(user, MANAGE) or (t["mine"] and t["status"] == "in_approval"))
        t["advance"] = None
        if t["advance_id"]:
            a = conn.execute("SELECT id, ref, principal, status FROM hrm_advances WHERE id=?",
                             (t["advance_id"],)).fetchone()
            t["advance"] = dict(a) if a else None
        # money paid out (or about to be) for a trip that will not happen: payroll must recover it
        t["advance_orphan"] = (t["status"] == "cancelled" and bool(t["advance"])
                               and t["advance"]["status"] in ("approved", "disbursed"))
        return t
    finally:
        conn.close()


# ---- request -------------------------------------------------------------------------------------
def create(user, form):
    """(request_id, None) or (None, error). An employee files for themselves; hrm_travel_manage for anyone."""
    conn = get_db()
    try:
        me = wf._employee_of_user(conn, user["id"])
        emp_id = S.to_int(form.get("employee_id")) or me
        if not emp_id:
            return None, "hrm.trv.err.not_linked"
        if emp_id != me and not user_has_permission(user, MANAGE):
            return None, "hrm.trv.err.forbidden"
        emp = S.get_employee(conn, emp_id)
        if not emp or emp["status"] == "exited":
            return None, "hrm.trv.err.no_employee"
        if emp_id != me:              # travel HR files only inside its department scope (as it lists)
            sql, args = S.dept_scope_sql(user, "e")
            if not conn.execute(f"SELECT 1 FROM prob_employees e WHERE e.id=? AND {sql}", [emp_id] + args).fetchone():
                return None, "hrm.trv.err.forbidden"
        try:
            dep, ret = _date(form.get("depart_date")), _date(form.get("return_date"))
            est = _money(form.get("est_cost"))
            adv = _money(form.get("advance_amount"))
        except Err as e:
            return None, str(e)
        if ret < dep:
            return None, "hrm.trv.err.dates"
        if dep < S.today():
            return None, "hrm.trv.err.past"
        purpose, dest = _s(form.get("purpose"), 500), _s(form.get("destination"), 120)
        if not purpose or not dest:
            return None, "hrm.trv.err.required"
        trip = form.get("trip_type") if form.get("trip_type") in TRIP_TYPES else "domestic"
        transport = form.get("transport") if form.get("transport") in TRANSPORT else "other"
        if adv and est is not None and adv > est:
            return None, "hrm.trv.err.advance_over"
        if trip == "international":
            p = conn.execute("SELECT passport_enc, passport_expiry FROM hrm_trv_profiles WHERE employee_id=?",
                             (emp_id,)).fetchone()
            if not p or not p["passport_enc"] or not p["passport_expiry"]:
                return None, "hrm.trv.err.no_passport"
            if p["passport_expiry"] < ret.isoformat():
                return None, "hrm.trv.err.passport_expires"
        clash = conn.execute("SELECT ref FROM hrm_trv_requests WHERE employee_id=? AND status IN ('in_approval','booked') "
                             "AND depart_date<=? AND return_date>=?", (emp_id, ret.isoformat(), dep.isoformat())).fetchone()
        if clash:
            return None, "hrm.trv.err.overlap"
        now = utcnow()
        rid = conn.execute(
            "INSERT INTO hrm_trv_requests (employee_id, purpose, trip_type, destination, country, depart_date, "
            "return_date, transport, needs_hotel, est_cost, advance_amount, currency, status, requested_by, created_at, "
            "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,'EGP','in_approval',?,?,?)",
            (emp_id, purpose, trip, dest, _s(form.get("country"), 80) or None, dep.isoformat(), ret.isoformat(),
             transport, 1 if form.get("needs_hotel") else 0, str(est) if est is not None else None,
             str(adv) if adv else None, user["id"], now, now)).lastrowid
        conn.execute("UPDATE hrm_trv_requests SET ref=? WHERE id=?", (f"TRV-{rid:05d}", rid))
        S.audit(conn, user, "hrm_trv_request", f"TRV-{rid:05d} employee {emp_id} {dest} {dep}..{ret}")
        conn.commit()
    finally:
        conn.close()
    inst = wf.start(PROCESS, "travel", rid, user, {"employee_id": emp_id, "request_id": rid})
    conn = get_db()
    try:
        conn.execute("UPDATE hrm_trv_requests SET wf_instance_id=? WHERE id=?", (inst["id"], rid))
        conn.commit()
    finally:
        conn.close()
    return rid, None


def cancel(user, rid, reason):
    """The requester withdraws before anyone decided (engine rule), or HR travel cancels a booked trip."""
    t = get(user, rid)
    if not t:
        return "hrm.trv.err.not_found"
    if t["status"] == "in_approval":
        res = wf.cancel(t["wf_instance_id"], user, reason)
        return None if res["ok"] else "hrm.trv.err.cancel_" + res["error"]
    if t["status"] == "booked" and user_has_permission(user, MANAGE):
        if not (reason or "").strip():
            return "hrm.trv.err.reason"
        conn = get_db()
        try:
            if not conn.execute("UPDATE hrm_trv_requests SET status='cancelled', updated_at=? WHERE id=? AND "
                                "status='booked'", (utcnow(), rid)).rowcount:
                return "hrm.trv.err.forbidden"
            _advance_on_cancel(conn, user, t)
            S.audit(conn, user, "hrm_trv_cancel", f"{t['ref']}: {_s(reason, 200)}")
            who = S.username_of_employee(conn, t["employee_id"])
            if who:
                S.bell(conn, "Trip cancelled", f"{t['ref']} was cancelled by travel HR", f"/hr/travel/{rid}",
                       ext_key=f"hrm:trv:cancel:{rid}", target_user=who)
            conn.commit()
        finally:
            conn.close()
        return None
    return "hrm.trv.err.forbidden"


def _advance_on_cancel(conn, user, t):
    """The trip's payroll advance follows the cancel: still in approval -> withdrawn with it (lane C has no
    cancel API, so its instance is closed the way wf.cancel closes one); approved or paid -> payroll is rung."""
    if not t["advance_id"] or t["advance_id"] < 0:
        return
    a = conn.execute("SELECT id, ref, status, wf_instance_id FROM hrm_advances WHERE id=?", (t["advance_id"],)).fetchone()
    if not a:
        return
    if a["status"] == "in_approval":
        conn.execute("UPDATE hrm_advances SET status='cancelled', closed_at=? WHERE id=? AND status='in_approval'",
                     (utcnow(), a["id"]))
        inst = wf._load(conn, a["wf_instance_id"]) if a["wf_instance_id"] else None
        if inst and inst["status"] == "open":
            conn.execute("UPDATE hrm_wf_tasks SET status='cancelled' WHERE instance_id=? AND status='open'", (inst["id"],))
            wf._close(conn, inst, "cancelled", "cancelled", user.get("username"), inst["current_step"])
        S.audit(conn, user, "hrm_trv_advance_withdrawn", f"{t['ref']}: advance {a['ref'] or a['id']} withdrawn")
    elif a["status"] in ("approved", "disbursed"):
        from app.hrm.payroll import bell as PB
        PB.to_perm(conn, "hrm_payroll_manage", f"hrm:trv:adv_orphan:{a['id']}", "Advance for a cancelled trip",
                   f"{a['ref'] or a['id']} belongs to {t['ref']}, which is cancelled: recover or settle it",
                   f"/hr/payroll/advances/{a['id']}")


def cancel_for_leaver(conn, emp_id, lwd, user):
    """An exit completed: the leaver's trips still in approval, and booked trips that start after the last
    working day `lwd` ('YYYY-MM-DD'), are cancelled (a trip already under way that day stays). Inside the
    caller's transaction: never commits. Returns the number of trips cancelled."""
    from app.hrm.payroll import bell as PB
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM hrm_trv_requests WHERE employee_id=? AND (status='in_approval' OR (status='booked' "
        "AND depart_date>?)) ORDER BY id", (emp_id, str(lwd)[:10])).fetchall()]
    for t in rows:
        inst = wf._load(conn, t["wf_instance_id"]) if t["wf_instance_id"] else None
        if inst and inst["status"] == "open":
            conn.execute("UPDATE hrm_wf_tasks SET status='cancelled' WHERE instance_id=? AND status='open'", (inst["id"],))
            wf._close(conn, inst, "cancelled", "cancelled", user.get("username"), inst["current_step"])
        conn.execute("UPDATE hrm_trv_requests SET status='cancelled', updated_at=? WHERE id=?", (utcnow(), t["id"]))
        _advance_on_cancel(conn, user, t)
        S.audit(conn, user, "hrm_trv_cancel", f"{t['ref']}: {t['status']} -> cancelled, the employee left on {lwd}")
        if t["status"] == "booked":
            PB.to_perm(conn, MANAGE, f"hrm:trv:leaver:{t['id']}", "Trip cancelled",
                       f"{t['ref']} was cancelled because the employee left: cancel its bookings", f"/hr/travel/{t['id']}")
    return len(rows)


def add_leg(user, rid, form):
    t = get(user, rid)
    if not t or not t["can_edit_legs"]:
        return "hrm.trv.err.forbidden"
    kind = form.get("kind")
    if kind not in LEG_KINDS:
        return "hrm.trv.err.required"
    try:
        d = _date(form.get("leg_date"))
        cost = _money(form.get("cost"))
    except Err as e:
        return str(e)
    if not (t["depart_date"] <= d.isoformat() <= t["return_date"]):
        return "hrm.trv.err.leg_outside"
    tm = _s(form.get("leg_time"), 5)
    if tm and not (len(tm) == 5 and tm[2] == ":" and tm[:2].isdigit() and tm[3:].isdigit()
                   and int(tm[:2]) < 24 and int(tm[3:]) < 60):
        return "hrm.trv.err.time"
    conn = get_db()
    try:
        conn.execute("INSERT INTO hrm_trv_legs (request_id, kind, from_place, to_place, leg_date, leg_time, carrier, "
                     "booking_ref, cost, note, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                     (rid, kind, _s(form.get("from_place"), 120) or None, _s(form.get("to_place"), 120) or None,
                      d.isoformat(), tm or None, _s(form.get("carrier"), 80) or None,
                      _s(form.get("booking_ref"), 40) or None, str(cost) if cost is not None else None,
                      _s(form.get("note"), 300) or None, user["username"], utcnow()))
        S.audit(conn, user, "hrm_trv_leg_add", f"{t['ref']} {kind} {d}")
        conn.commit()
    finally:
        conn.close()
    return None


def delete_leg(user, rid, leg_id):
    t = get(user, rid)
    if not t or not t["can_edit_legs"]:
        return "hrm.trv.err.forbidden"
    conn = get_db()
    try:
        if not conn.execute("DELETE FROM hrm_trv_legs WHERE id=? AND request_id=?", (leg_id, rid)).rowcount:
            return "hrm.trv.err.not_found"
        S.audit(conn, user, "hrm_trv_leg_delete", f"{t['ref']} leg {leg_id}")
        conn.commit()
    finally:
        conn.close()
    return None


def request_advance(user, rid, installments):
    """The traveller asks for the approved trip's advance as a payroll advance (lane C chain)."""
    t = get(user, rid)
    if not t or not t["is_traveller"]:
        return "hrm.trv.err.forbidden"
    if t["status"] != "booked" or not t["advance_amount"]:
        return "hrm.trv.err.advance_state"
    if t["advance_id"]:
        return "hrm.trv.err.advance_done"
    try:
        from app.hrm.payroll import advances as adv
    except Exception:
        return "hrm.trv.err.no_payroll"
    conn = get_db()
    try:                    # claim the slot first (-1 = being filed): a double post never files two advances
        if not conn.execute("UPDATE hrm_trv_requests SET advance_id=-1 WHERE id=? AND advance_id IS NULL",
                            (rid,)).rowcount:
            return "hrm.trv.err.advance_done"
        conn.commit()
    finally:
        conn.close()
    aid, err = None, "save_failed"
    try:
        aid, err = adv.request(user, t["employee_id"], "advance", t["advance_amount"], installments or 1,
                               f"Travel {t['ref']} {t['destination']}")
    finally:
        conn = get_db()
        try:
            conn.execute("UPDATE hrm_trv_requests SET advance_id=?, updated_at=? WHERE id=? AND advance_id=-1",
                         (None if err else aid, utcnow(), rid))
            if not err:
                S.audit(conn, user, "hrm_trv_advance", f"{t['ref']} -> advance {aid}")
            conn.commit()
        finally:
            conn.close()
    return "hrm.pay.err." + err if err else None


def set_expense_ref(user, rid, ref, no_claim=False):
    """Soft link to the expense claim filed for this trip (a reference, checked for shape only).
    no_claim records that the trip has nothing to claim (clears the /my-work reminder)."""
    t = get(user, rid)
    if not t or not (t["mine"] or user_has_permission(user, MANAGE)):
        return "hrm.trv.err.forbidden"
    if t["status"] != "booked":
        return "hrm.trv.err.expense_state"
    ref = NO_CLAIM if no_claim else _s(ref, 40)
    if ref and ref != NO_CLAIM and not all(ch.isalnum() or ch in "-_/" for ch in ref):
        return "hrm.trv.err.expense_ref"
    conn = get_db()
    try:
        conn.execute("UPDATE hrm_trv_requests SET expense_ref=?, updated_at=? WHERE id=?", (ref or None, utcnow(), rid))
        S.audit(conn, user, "hrm_trv_expense_link", f"{t['ref']} -> {ref or '(none)'}")
        conn.commit()
    finally:
        conn.close()
    return None


# ---- the advance against the trip's expense claim ----------------------------------------------------
def advances_on_claim(conn, claim, left):
    """[(trip, advance_id, amount)]: what the paid-out advances of the trips linked to this expense claim
    take off the `left` still to pay on it."""
    from app.hrm.payroll.advances import outstanding
    out = []
    for t in conn.execute(
            "SELECT t.id, t.ref, t.advance_id FROM hrm_trv_requests t JOIN hrm_advances a ON a.id=t.advance_id "
            "WHERE t.employee_id=? AND a.employee_id=t.employee_id AND UPPER(t.expense_ref)=UPPER(?) "
            "AND a.status='disbursed' ORDER BY t.id", (claim["employee_id"], claim["ref"])).fetchall():
        amt = min(left, outstanding(conn, t["advance_id"]))
        if amt > 0:
            out.append((dict(t), t["advance_id"], amt))
            left -= amt
    return out


def settle_advance(conn, claim, left, user):
    """Take those advances off the claim being settled: a 'trip_settlement' line on each advance's ledger, so
    payroll deducts only what remains. Inside the caller's transaction. Returns the amount taken off."""
    from app.hrm.payroll.advances import outstanding
    total, now, period = k.money(0), utcnow(), S.today().strftime("%Y-%m")
    for t, adv_id, amt in advances_on_claim(conn, claim, left):
        # one ledger line per advance, type and month: a second claim in the same month adds to it
        old = conn.execute("SELECT id, amount FROM hrm_advance_ledger WHERE advance_id=? AND "
                           "entry_type='trip_settlement' AND period=?", (adv_id, period)).fetchone()
        if old:
            conn.execute("UPDATE hrm_advance_ledger SET amount=? WHERE id=?",
                         (str(k.money(S.dec(old["amount"]) - amt)), old["id"]))
        else:
            conn.execute("INSERT INTO hrm_advance_ledger (advance_id, entry_type, amount, period, created_by, created_at) "
                         "VALUES (?,'trip_settlement',?,?,?,?)", (adv_id, str(-amt), period, user["username"], now))
        done = outstanding(conn, adv_id) <= 0
        if done:
            conn.execute("UPDATE hrm_advances SET status='settled', closed_at=? WHERE id=?", (now, adv_id))
        S.audit(conn, user, "hrm_trv_advance_netted",
                f"{t['ref']}: advance {adv_id} disbursed -> {'settled' if done else 'part settled'} by {claim['ref']}")
        total += amt
    return k.money(total)


# ---- workflow hooks ----------------------------------------------------------------------------------
def _hook(conn, inst, ctx, step_key, decision, user, data):
    """Booking is only done when the itinerary has at least one leg."""
    if step_key == "booking" and decision == "approve":
        rid = inst["subject_id"]
        if not conn.execute("SELECT 1 FROM hrm_trv_legs WHERE request_id=?", (rid,)).fetchone():
            return "hrm.trv.err.no_legs"
    return None


def _on_close(conn, inst, status, outcome):
    new = {"completed": "booked", "rejected": "rejected", "cancelled": "cancelled"}.get(status)
    if not new:
        return
    rid = inst["subject_id"]
    conn.execute("UPDATE hrm_trv_requests SET status=?, updated_at=? WHERE id=?", (new, utcnow(), rid))
    if new == "booked":
        r = conn.execute("SELECT ref, employee_id FROM hrm_trv_requests WHERE id=?", (rid,)).fetchone()
        who = S.username_of_employee(conn, r["employee_id"]) if r else None
        if who:
            S.bell(conn, "Trip booked", f"{r['ref']} is approved and booked", f"/hr/travel/{rid}",
                   ext_key=f"hrm:trv:booked:{rid}", target_user=who)


wf.HOOKS[PROCESS] = _hook
wf.ON_CLOSE[PROCESS] = _on_close


# ---- traveller profile ----------------------------------------------------------------------------
def profile(user, emp_id, conn=None):
    """{"row", "can_edit", "show_sensitive", "number", "expiry"} or None (no access).
    The traveller and travel HR see it; the passport number is masked unless hrm_sensitive_view,
    the expiry is masked for anyone but the traveller unless hrm_sensitive_view."""
    own = conn is None
    conn = conn or get_db()
    try:
        me = wf._employee_of_user(conn, user["id"])
        is_self = me == emp_id
        if not is_self:
            if not user_has_permission(user, (VIEW, MANAGE)):
                return None
            sql, args = S.dept_scope_sql(user, "e")
            if not conn.execute(f"SELECT 1 FROM prob_employees e WHERE e.id=? AND {sql}", [emp_id] + args).fetchone():
                return None
        r = conn.execute("SELECT * FROM hrm_trv_profiles WHERE employee_id=?", (emp_id,)).fetchone()
        r = dict(r) if r else {}
        sens = user_has_permission(user, "hrm_sensitive_view")
        number = pii.dec(r.get("passport_enc")) if r.get("passport_enc") else ""
        exp = r.get("passport_expiry") or ""
        return {"row": r, "is_self": is_self, "show_sensitive": sens,
                "can_edit": is_self or user_has_permission(user, MANAGE),
                "number": pii.mask(number, show=sens),
                "expiry": exp if (sens or is_self) else ("••••-••-••" if exp else ""),
                "expiring": bool(exp) and exp <= (S.today() + timedelta(days=warn_days())).isoformat()}
    finally:
        if own:
            conn.close()


def warn_days():
    return S.to_int(S.setting("trv.passport_warn_days", "60")) or 60


def save_profile(user, emp_id, form):
    p = profile(user, emp_id)
    if not p or not p["can_edit"]:
        return "hrm.trv.err.forbidden"
    num = pii.clean(form.get("passport_no"))
    if num and not (5 <= len(num) <= 20 and num.isalnum()):
        return "hrm.trv.err.passport_no"
    exp = None
    if (form.get("passport_expiry") or "").strip():
        try:
            exp = _date(form.get("passport_expiry")).isoformat()
        except Err as e:
            return str(e)
    elif not (p["is_self"] or p["show_sensitive"]):
        exp = p["row"].get("passport_expiry")     # the field was masked (rendered blank): blank keeps it
    seat = form.get("seat_pref") if form.get("seat_pref") in SEATS else ""
    meal = form.get("meal_pref") if form.get("meal_pref") in MEALS else ""
    phone = _s(form.get("emergency_phone"), 30)
    if phone and not all(ch.isdigit() or ch in "+ -()" for ch in phone):
        return "hrm.trv.err.phone"
    conn = get_db()
    try:
        now = utcnow()
        row = p["row"]
        vals = {"passport_country": _s(form.get("passport_country"), 60) or None, "passport_expiry": exp,
                "seat_pref": seat or None, "meal_pref": meal or None,
                "emergency_name": _s(form.get("emergency_name"), 120) or None, "emergency_phone": phone or None,
                "notes": _s(form.get("notes"), 500) or None, "updated_by": user["username"], "updated_at": now}
        if num:                                # blank keeps the stored number (it is never echoed back)
            vals["passport_enc"] = pii.enc(num)
        if form.get("clear_passport") == "1":
            vals["passport_enc"], vals["passport_expiry"] = None, None
        if row.get("expiry_warned") and vals.get("passport_expiry") != row.get("passport_expiry"):
            vals["expiry_warned"] = None       # a new expiry date is warned about afresh
        if row:
            conn.execute("UPDATE hrm_trv_profiles SET " + ", ".join(f"{c}=?" for c in vals) + " WHERE employee_id=?",
                         list(vals.values()) + [emp_id])
        else:
            vals.update(employee_id=emp_id, created_at=now)
            conn.execute(f"INSERT INTO hrm_trv_profiles ({', '.join(vals)}) VALUES ({','.join('?' * len(vals))})",
                         list(vals.values()))
        S.audit(conn, user, "hrm_trv_profile_save", f"employee {emp_id} passport {'changed' if num else 'kept'}")
        conn.commit()
    finally:
        conn.close()
    return None


def audit_reveal(user, emp_id):
    conn = get_db()
    try:
        S.audit(conn, user, "hrm_trv_profile_reveal", f"employee {emp_id} passport shown unmasked")
        conn.commit()
    finally:
        conn.close()


def expiring(user):
    """Passports expiring within the warning window (travel HR, department-scoped)."""
    if not user_has_permission(user, (VIEW, MANAGE)):
        return []
    soon = (S.today() + timedelta(days=warn_days())).isoformat()
    conn = get_db()
    try:
        sql, args = S.dept_scope_sql(user, "e")
        rows = conn.execute("SELECT p.employee_id, p.passport_expiry, e.employee_code, e.employee_name FROM "
                            "hrm_trv_profiles p JOIN prob_employees e ON e.id=p.employee_id WHERE p.passport_expiry "
                            f"IS NOT NULL AND p.passport_expiry<=? AND {sql} ORDER BY p.passport_expiry",
                            [soon] + args).fetchall()
        show = user_has_permission(user, "hrm_sensitive_view")
        return [dict(r, passport_expiry=r["passport_expiry"] if show else None,
                     expired=r["passport_expiry"] < S.today().isoformat()) for r in rows]
    finally:
        conn.close()


def expiry_sweep():
    """Daily: ring the traveller and every travel HR user (hrm_travel_manage) once per expiry date."""
    soon = (S.today() + timedelta(days=warn_days())).isoformat()
    conn = get_db()
    try:
        n = 0
        for r in conn.execute("SELECT p.id, p.employee_id, p.passport_expiry FROM hrm_trv_profiles p WHERE "
                              "p.passport_expiry IS NOT NULL AND p.passport_expiry<=? AND "
                              "(p.expiry_warned IS NULL OR p.expiry_warned<>p.passport_expiry)", (soon,)).fetchall():
            who = S.username_of_employee(conn, r["employee_id"])
            if who:
                S.bell(conn, "Passport expiring", f"Your passport expires on {r['passport_expiry']}",
                       "/hr/travel/profile", ext_key=f"hrm:trv:pp:{r['id']}:{r['passport_expiry']}", target_user=who)
            from app.hrm.payroll import bell as PB
            PB.to_perm(conn, MANAGE, f"hrm:trv:pp:hr:{r['id']}:{r['passport_expiry']}", "Passport expiring",
                       "A traveller's passport is about to expire", "/hr/travel")
            conn.execute("UPDATE hrm_trv_profiles SET expiry_warned=? WHERE id=?", (r["passport_expiry"], r["id"]))
            n += 1
        conn.commit()
        return n
    except Exception:
        conn.rollback()
        return 0
    finally:
        conn.close()


# ---- cross-surface --------------------------------------------------------------------------------
def my_work_items(user):
    """(i18n key, count, url) rows for /my-work."""
    out = []
    conn = get_db()
    try:
        me = wf._employee_of_user(conn, user["id"])
        t = S.today().isoformat()
        if me:
            n = conn.execute("SELECT COUNT(*) AS n FROM hrm_trv_requests WHERE employee_id=? AND status='booked' "
                             "AND return_date<? AND expense_ref IS NULL", (me, t)).fetchone()["n"]
            if n:
                out.append(("hrm.trv.mw.expense", n, "/hr/travel"))
            p = conn.execute("SELECT passport_expiry FROM hrm_trv_profiles WHERE employee_id=?", (me,)).fetchone()
            if p and p["passport_expiry"] and p["passport_expiry"] <= (S.today() + timedelta(days=warn_days())).isoformat():
                out.append(("hrm.trv.mw.passport", 1, "/hr/travel/profile"))
        if user_has_permission(user, MANAGE):
            sql, args = S.dept_scope_sql(user, "e")
            n = conn.execute("SELECT COUNT(*) AS n FROM hrm_trv_requests r JOIN prob_employees e ON e.id=r.employee_id "
                             f"WHERE r.status='booked' AND r.depart_date>=? AND r.depart_date<=? AND {sql}",
                             [t, (S.today() + timedelta(days=7)).isoformat()] + args).fetchone()["n"]
            if n:
                out.append(("hrm.trv.mw.departing", n, "/hr/travel?status=booked"))
        if user_has_permission(user, "hrm_payroll_manage"):
            n = conn.execute("SELECT COUNT(*) AS n FROM hrm_trv_requests r JOIN hrm_advances a ON a.id=r.advance_id "
                             "WHERE r.status='cancelled' AND a.status IN ('approved','disbursed')").fetchone()["n"]
            if n:
                out.append(("hrm.trv.mw.orphan_adv", n, "/hr/payroll/advances"))
        return out
    except Exception:
        conn.rollback()
        return out
    finally:
        conn.close()


def employee_choices(user, lang="en"):
    """Who travel HR may file a trip for: active employees in its department scope (as the trip list)."""
    if not user_has_permission(user, MANAGE):
        return []
    conn = get_db()
    try:
        sql, args = S.dept_scope_sql(user, "e")
        rows = conn.execute("SELECT e.id, e.employee_code, e.employee_name, e.name_ar FROM prob_employees e WHERE "
                            "COALESCE(e.is_deleted,0)=0 AND COALESCE(e.employment_status,'active') NOT IN "
                            f"('exited','draft') AND {sql} ORDER BY e.employee_code LIMIT 20000", args).fetchall()
        return [dict(r, display_name=(r["name_ar"] if lang == "ar" and r["name_ar"] else r["employee_name"]))
                for r in rows]
    finally:
        conn.close()


def search_entities(user, q):
    return [{"type": "travel", "name": f"{r['ref']} · {r['destination']}", "sub": r["employee_name"],
             "url": f"/hr/travel/{r['id']}"} for r in listing(user, {"q": q})[:6]]
