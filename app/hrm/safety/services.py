"""HR lane G — HSE incidents (ported from the HR package's `safety` service).

Anyone signed in reports an incident, hazard or near miss (/hr/me/safety-report) and follows their
own (/hr/me/safety). HSE (hrm_safety_manage) investigates (root cause, re-rated severity, injury
details), assigns corrective / preventive actions with an owner and a due date, and closes the
incident once every action is done (lost-time days recorded). A line manager sees the incidents of
their own team. The timeline is append-only. Returns an error key or None."""
from collections import Counter
from datetime import date
from decimal import Decimal

from app.db import get_db, utcnow
from app.hrm import files as F
from app.hrm.contracts import days as _days
from app.hrm.core import services as S
from app.hrm.payroll import bell as B
from app.security import user_has_permission

KINDS = ("injury", "near_miss", "unsafe_condition", "property_damage", "fire", "environmental")
SEVERITIES = ("minor", "moderate", "serious", "critical")
ALERT = ("serious", "critical")          # these also ring the line manager and the factory manager
STATUSES = ("reported", "under_investigation", "actions_pending", "closed")
ROOT_CATEGORIES = ("people", "method", "machine", "material", "environment", "management")
ACTION_TYPES = ("corrective", "preventive")
ACTION_STATUSES = ("open", "in_progress", "done")
VIEW, MANAGE = ("hrm_safety_view", "hrm_safety_manage"), "hrm_safety_manage"


def today():
    return S.today()


def _inc(conn, iid):
    r = conn.execute("SELECT * FROM hrm_safety_incidents WHERE id=?", (iid,)).fetchone()
    return dict(r) if r else None


def _event(conn, iid, kind, detail, user):
    conn.execute("INSERT INTO hrm_safety_events (incident_id, kind, detail, actor, at) VALUES (?,?,?,?,?)",
                 (iid, kind, (detail or "")[:500] or None, (user or {}).get("username") or "system", utcnow()))


def _team_ids(conn, me):
    return {r["id"] for r in conn.execute("SELECT id FROM prob_employees WHERE manager_employee_id=?", (me,))} if me else set()


def _scope(user):
    """(sql, args) limiting a department-scoped viewer to incidents of employees in their scope
    (injured or reporting); (None, []) when unscoped. Same users.scope_department rule as ER."""
    sql, args = S.dept_scope_sql(user, "e")
    if sql == "1=1":
        return None, []
    sub = f"SELECT e.id FROM prob_employees e WHERE {sql}"
    return f"(i.injured_employee_id IN ({sub}) OR i.reporter_employee_id IN ({sub}))", args * 2


def access(conn, user, inc):
    """'hse' / 'team' / 'self' / None."""
    if not inc:
        return None
    if user_has_permission(user, VIEW):
        sc, a = _scope(user)
        if not sc or conn.execute(f"SELECT 1 FROM hrm_safety_incidents i WHERE i.id=? AND {sc}",
                                  [inc["id"]] + a).fetchone():
            return "hse"
    me = S.my_employee_id(user, conn)
    if inc["reporter_user_id"] == user["id"] or (me and inc["injured_employee_id"] == me):
        return "self"
    team = _team_ids(conn, me)
    if team and (inc["injured_employee_id"] in team or inc["reporter_employee_id"] in team):
        return "team"
    if conn.execute("SELECT 1 FROM hrm_safety_actions WHERE incident_id=? AND owner_user_id=?",
                    (inc["id"], user["id"])).fetchone():
        return "owner"                        # an action owner from another department
    return None


def _txt(form, k, n=300):
    return (form.get(k) or "").strip()[:n] or None


def _alert_serious(conn, inc, user):
    """A serious or critical incident also rings the direct manager of the injured person (of the reporter
    while nobody is named) and the factory manager. Rung once per person, so it is safe to call again."""
    if inc["severity"] not in ALERT:
        return
    who = [r["username"] for r in conn.execute(
        "SELECT username FROM users WHERE is_active=1 AND role='factory_manager'").fetchall()]
    boss = conn.execute("SELECT manager_employee_id AS m FROM prob_employees WHERE id=?",
                        (inc["injured_employee_id"] or inc["reporter_employee_id"],)).fetchone()
    if boss and boss["m"]:
        who.append(B.user_of_employee(conn, boss["m"]))
    B.to_users(conn, [u for u in who if u != user["username"]], f"hrm:safe:{inc['id']}:serious",
               "Serious safety incident", f"{inc['ref']}: {inc['kind'].replace('_', ' ')} ({inc['severity']})",
               f"/hr/safety/{inc['id']}")


def _tell_time_office(conn, inc, emp_id, d):
    """Lost days: the time office records the leave from the medical note (its dates are not in the incident,
    so none is created here). No medical detail in the bell."""
    e = conn.execute("SELECT employee_code FROM prob_employees WHERE id=?", (emp_id,)).fetchone()
    n = f"{format(d.normalize(), 'f')} days lost" if d else "days not known yet"
    B.to_perm(conn, "hrm_time_manage", f"hrm:safe:{inc['id']}:lost:{emp_id}:{d or 0}", "Work injury: record the absence",
              f"{inc['ref']}: employee {e['employee_code']}, {n}", f"/hr/me/time-requests/new?employee_id={emp_id}")


def _add_file(conn, iid, f, user):
    conn.execute("INSERT INTO hrm_safety_files (incident_id, file_name, content_type, file_size, content_b64, "
                 "uploaded_by, created_at) VALUES (?,?,?,?,?,?,?)", (iid, *f, user["username"], utcnow()))
    _event(conn, iid, "file_added", None, user)


def _may_add_file(user, inc, lv):
    return bool(lv) and inc["status"] != "closed" and (
        lv != "hse" or user_has_permission(user, MANAGE) or inc["reporter_user_id"] == user["id"])


def add_file(user, iid, upload):
    f, err = F.read(upload)
    if err:
        return err
    conn = get_db()
    try:
        inc = _inc(conn, iid)
        lv = access(conn, user, inc)
        if not lv:
            return "hrm.safe.err.not_found"
        if not _may_add_file(user, inc, lv):
            return "hrm.safe.err.forbidden"
        if conn.execute("SELECT COUNT(*) AS n FROM hrm_safety_files WHERE incident_id=?", (iid,)).fetchone()["n"] >= F.MAX_FILES:
            return "hrm.file.err.too_many"
        _add_file(conn, iid, f, user)
        S.audit(conn, user, "hrm_safety_file_add", inc["ref"])
        conn.commit()
        return None
    finally:
        conn.close()


def _file_sql(conn, user, inc, lv):
    """(sql, args) of the files this person may open: a photo of an injury follows the medical details."""
    if _show_injury(conn, user, inc, lv) or not (inc["injured_employee_id"] or inc["kind"] == "injury"):
        return "incident_id=?", [inc["id"]]
    return "incident_id=? AND uploaded_by=?", [inc["id"], user["username"]]


def file(user, iid, fid):
    """(name, mime, raw) or None. Every opening is audited."""
    conn = get_db()
    try:
        inc = _inc(conn, iid)
        lv = access(conn, user, inc)
        if not lv:
            return None
        sql, args = _file_sql(conn, user, inc, lv)
        r = conn.execute(f"SELECT * FROM hrm_safety_files WHERE id=? AND {sql}", [fid] + args).fetchone()
        if not r:
            return None
        S.audit(conn, user, "hrm_safety_file_open", f"{inc['ref']} file {fid}")
        conn.commit()
        return F.raw_of(r)
    finally:
        conn.close()


def _show_injury(conn, user, inc, lv):
    # medical details: HSE, the injured person, or the injured person's own line manager — not a co-worker
    # who only filed the report, nor their supervisor
    inj, me = inc["injured_employee_id"], S.my_employee_id(user, conn)
    return lv == "hse" or bool(inj and me and (inj == me or inj in _team_ids(conn, me)))


def report(user, form, upload=None):
    """Returns (incident_id, error)."""
    kind, sev = form.get("kind"), form.get("severity") or "minor"
    summary = _txt(form, "summary", 2000)
    if kind not in KINDS or sev not in SEVERITIES:
        return None, "hrm.safe.err.bad_input"
    if not summary:
        return None, "hrm.safe.err.required"
    try:
        on = S.iso(form.get("occurred_on")) or today().isoformat()
    except S.Err:
        return None, "hrm.safe.err.date"
    if on > today().isoformat():
        return None, "hrm.safe.err.future"
    tm = (form.get("occurred_time") or "").strip()[:5]
    if tm and not (len(tm) == 5 and tm[2] == ":" and tm.replace(":", "").isdigit()):
        return None, "hrm.safe.err.time"
    photo, err = F.read(upload) if F.picked(upload) else (None, None)
    if err:
        return None, err
    conn = get_db()
    try:
        me = S.my_employee_id(user, conn)
        dept = conn.execute("SELECT dept_id FROM prob_employees WHERE id=?", (me,)).fetchone() if me else None
        now = utcnow()
        iid = conn.execute(
            "INSERT INTO hrm_safety_incidents (kind, severity, status, occurred_on, occurred_time, location_text, "
            "department_id, summary, immediate_action, reporter_user_id, reporter_employee_id, injured_employee_id, "
            "created_at, updated_at) VALUES (?,?,'reported',?,?,?,?,?,?,?,?,?,?,?)",
            (kind, sev, on, tm or None, _txt(form, "location"), dept["dept_id"] if dept else None, summary,
             _txt(form, "immediate_action", 1000), user["id"], me,
             me if (form.get("i_was_injured") == "1" and me) else None, now, now)).lastrowid
        ref = f"HSE-{today().year}-{iid:04d}"
        conn.execute("UPDATE hrm_safety_incidents SET ref=? WHERE id=?", (ref, iid))
        _event(conn, iid, "reported", f"{kind} / {sev}", user)
        S.audit(conn, user, "hrm_safety_report", ref)
        B.to_perm(conn, MANAGE, f"hrm:safe:{iid}:new", "Safety incident reported",
                  f"{ref}: {kind.replace('_', ' ')} ({sev})", f"/hr/safety/{iid}", exclude=(user["username"],))
        if photo:
            _add_file(conn, iid, photo, user)
        _alert_serious(conn, _inc(conn, iid), user)
        conn.commit()
        return iid, None
    finally:
        conn.close()


_SQL = ("SELECT i.*, e.employee_code AS inj_code, e.employee_name AS inj_name, e.name_ar AS inj_name_ar, "
        "d.name_en AS dept_en, d.name_ar AS dept_ar, d.name_tr AS dept_tr, "
        "(SELECT COUNT(*) FROM hrm_safety_actions a WHERE a.incident_id=i.id AND a.status!='done') AS open_actions "
        "FROM hrm_safety_incidents i LEFT JOIN prob_employees e ON e.id=i.injured_employee_id "
        "LEFT JOIN hrm_departments d ON d.id=i.department_id ")


def _deco(r, lang):
    r = dict(r)
    r["inj_display"] = r.get("inj_name_ar") if lang == "ar" and r.get("inj_name_ar") else r.get("inj_name")
    r["dept"] = r.get(f"dept_{lang}") or r.get("dept_en")
    return r


def mine(user, lang="en"):
    conn = get_db()
    try:
        me = S.my_employee_id(user, conn)
        return [_deco(r, lang) for r in conn.execute(
            _SQL + "WHERE i.reporter_user_id=? OR (i.injured_employee_id IS NOT NULL AND i.injured_employee_id=?) "
            "ORDER BY i.id DESC LIMIT 200", (user["id"], me or -1))]
    finally:
        conn.close()


def _where(conn, user, f):
    """(where, args, level) for the incidents this user may list; level None = none."""
    where, args = [], []
    if user_has_permission(user, VIEW):
        lvl = "hse"
        sc, a = _scope(user)
        if sc:
            where.append(sc)
            args += a
    else:
        team = _team_ids(conn, S.my_employee_id(user, conn))
        if not team:
            return [], [], None
        ph = ",".join("?" * len(team))
        where.append(f"(i.injured_employee_id IN ({ph}) OR i.reporter_employee_id IN ({ph}))")
        args += list(team) * 2
        lvl = "team"
    for k in ("kind", "status", "severity"):
        if f.get(k):
            where.append(f"i.{k}=?")
            args.append(f[k])
    if f.get("year") and str(f["year"]).isdigit():
        where.append("i.occurred_on LIKE ?")
        args.append(f"{f['year']}-%")
    q = (f.get("q") or "").strip()
    if q:
        where.append("(LOWER(COALESCE(i.ref,'')) LIKE LOWER(?) OR LOWER(COALESCE(i.summary,'')) LIKE LOWER(?) "
                     "OR LOWER(COALESCE(i.location_text,'')) LIKE LOWER(?))")
        args += [f"%{q}%"] * 3
    return where, args, lvl


def register(user, f, lang="en"):
    """(rows, level). HSE sees every incident (in their department scope); a line manager their team's."""
    conn = get_db()
    try:
        where, args, lvl = _where(conn, user, f)
        if not lvl:
            return [], None
        sql = _SQL + ("WHERE " + " AND ".join(where) if where else "") + " ORDER BY i.occurred_on DESC, i.id DESC LIMIT 500"
        return [_deco(r, lang) for r in conn.execute(sql, args)], lvl
    finally:
        conn.close()


def stats(user):
    """Dashboard figures over every incident this user may see (SQL aggregates, no row cap), this
    Cairo year. A lost-time injury counts from the moment HSE records it, whatever its status."""
    t = today()
    y = str(t.year)
    months = [f"{(t.year * 12 + t.month - 1 - i) // 12:04d}-{(t.month - 1 - i) % 12 + 1:02d}" for i in range(11, -1, -1)]
    conn = get_db()
    try:
        where, args, lvl = _where(conn, user, {})
        if not lvl:
            return None
        w = " AND ".join(where) or "1=1"

        def rows(sql, extra=()):
            return conn.execute(sql.replace("{w}", w), list(args) + list(extra)).fetchall()

        by = lambda col, cond, a: Counter({r["k"]: r["n"] for r in rows(          # noqa: E731
            f"SELECT {col} AS k, COUNT(*) AS n FROM hrm_safety_incidents i WHERE {{w}} AND {cond} GROUP BY {col}", a)})
        by_kind = by("i.kind", "i.occurred_on LIKE ?", (f"{y}-%",))
        lti = rows("SELECT i.lost_days, i.occurred_on FROM hrm_safety_incidents i WHERE {w} AND i.is_lost_time=1")
        last_lti = max((r["occurred_on"] for r in lti if r["occurred_on"]), default=None)
        per_month = Counter({r["k"]: r["n"] for r in rows(
            "SELECT substr(i.occurred_on, 1, 7) AS k, COUNT(*) AS n FROM hrm_safety_incidents i WHERE {w} AND "
            "i.occurred_on>=? GROUP BY substr(i.occurred_on, 1, 7)", (months[0] + "-01",))})
        peak = max([per_month[m] for m in months] + [1])
        open_actions = rows("SELECT COUNT(*) AS n FROM hrm_safety_actions a JOIN hrm_safety_incidents i ON "
                            "i.id=a.incident_id WHERE {w} AND a.status!='done'")[0]["n"]
        by_status = by("i.status", "1=1", ())
        year_lti = [r for r in lti if (r["occurred_on"] or "")[:4] == y]
        return {"year": t.year, "total": sum(by_kind.values()),
                "injuries": by_kind.get("injury", 0), "near_misses": by_kind.get("near_miss", 0),
                "lti": len(year_lti),
                "lost_days": sum((_days(r["lost_days"]) for r in year_lti if r["lost_days"]), Decimal("0.000")),
                "open": sum(n for k, n in by_status.items() if k != "closed"), "open_actions": open_actions,
                "days_since_lti": (t - date.fromisoformat(last_lti)).days if last_lti else None,
                "by_kind": by_kind, "by_severity": by("i.severity", "i.occurred_on LIKE ?", (f"{y}-%",)),
                "by_status": by_status,
                "trend": [(m, per_month[m], round(per_month[m] * 100 / peak)) for m in months]}
    finally:
        conn.close()


def detail(user, iid, lang="en"):
    conn = get_db()
    try:
        inc = _inc(conn, iid)
        lv = access(conn, user, inc)
        if not lv:
            return None
        inc = _deco(conn.execute(_SQL + "WHERE i.id=?", (iid,)).fetchone(), lang)
        acts = [dict(r) for r in conn.execute(
            "SELECT a.*, u.username AS owner_name, u.full_name AS owner_full FROM hrm_safety_actions a "
            "LEFT JOIN users u ON u.id=a.owner_user_id WHERE a.incident_id=? ORDER BY a.id", (iid,))]
        t = today().isoformat()
        for a in acts:
            a["overdue"] = a["status"] != "done" and a["due_date"] and a["due_date"] < t
            a["can_update"] = a["status"] != "done" and (a["owner_user_id"] == user["id"]
                                                         or user_has_permission(user, MANAGE))
        manage = lv == "hse" and user_has_permission(user, MANAGE)
        inj = inc["injured_employee_id"]
        show_injury = _show_injury(conn, user, inc, lv)
        fsql, fargs = _file_sql(conn, user, inc, lv)
        out = {"i": inc, "level": lv, "actions": acts, "can_manage": manage and inc["status"] != "closed",
               "show_injury": show_injury, "can_add_file": _may_add_file(user, inc, lv),
               "files": [dict(r) for r in conn.execute("SELECT id, file_name, uploaded_by, created_at FROM "
                                                       f"hrm_safety_files WHERE {fsql} ORDER BY id", fargs)],
               "can_reopen": manage and inc["status"] == "closed",
               "events": [dict(r) for r in conn.execute("SELECT * FROM hrm_safety_events WHERE incident_id=? "
                                                        "ORDER BY id", (iid,))] if lv in ("hse", "team") else [],
               "owners": [], "employees": []}
        if out["can_manage"]:
            out["owners"] = [dict(r) for r in conn.execute("SELECT id, username, full_name FROM users WHERE is_active=1 "
                                                           "ORDER BY username")]
            out["employees"] = [_emp(r, lang) for r in conn.execute(
                f"SELECT e.id, e.employee_code, e.employee_name, e.name_ar FROM prob_employees e WHERE "
                f"COALESCE(e.is_deleted,0)=0 AND {S.ACTIVE_SQL} ORDER BY e.employee_code LIMIT 20000")]
            if inj and all(e["id"] != inj for e in out["employees"]):     # never drop the linked person
                r = conn.execute("SELECT id, employee_code, employee_name, name_ar FROM prob_employees WHERE id=?",
                                 (inj,)).fetchone()
                if r:
                    out["employees"].insert(0, _emp(r, lang))
        return out
    finally:
        conn.close()


def _emp(r, lang):
    r = dict(r)
    r["display_name"] = r["name_ar"] if lang == "ar" and r.get("name_ar") else r["employee_name"]
    return r


def _manageable(conn, user, iid):
    inc = _inc(conn, iid)
    if not inc or access(conn, user, inc) != "hse":
        return None, "hrm.safe.err.not_found"
    if not user_has_permission(user, MANAGE):
        return None, "hrm.safe.err.forbidden"
    if inc["status"] == "closed":
        return None, "hrm.safe.err.closed"
    return inc, None


def _touch(conn, iid, **cols):
    cols["updated_at"] = utcnow()
    conn.execute("UPDATE hrm_safety_incidents SET " + ", ".join(f"{k}=?" for k in cols) + " WHERE id=?",
                 tuple(cols.values()) + (iid,))


def _lost_days(v):
    """Decimal lost days in (0, 366], or None when invalid (NaN / Infinity included)."""
    try:
        d = _days(str(v or "").strip())
        return d if d.is_finite() and 0 < d <= 366 else None
    except Exception:
        return None


def investigate(user, iid, form):
    """Root cause, re-rated severity / kind, injury details, and the lost-time flag with the running
    lost days (so a lost-time injury shows on the dashboard before its actions are closed)."""
    kind, sev, cat = form.get("kind"), form.get("severity"), form.get("root_cause_category") or None
    root = _txt(form, "root_cause", 4000)
    if kind not in KINDS or sev not in SEVERITIES or (cat and cat not in ROOT_CATEGORIES):
        return "hrm.safe.err.bad_input"
    if not root:
        return "hrm.safe.err.root_cause"
    conn = get_db()
    try:
        inc, err = _manageable(conn, user, iid)
        if err:
            return err
        # a form without the field keeps the linked person (never cleared by omission)
        inj = S.to_int(form.get("injured_employee_id")) if "injured_employee_id" in form else inc["injured_employee_id"]
        if inj and not conn.execute("SELECT 1 FROM prob_employees WHERE id=?", (inj,)).fetchone():
            return "hrm.safe.err.bad_input"
        lost, d = form.get("is_lost_time") == "1", None
        if lost:
            if kind != "injury" or not inj:
                return "hrm.safe.err.lost_time_injury"
            if (form.get("lost_days") or "").strip():          # running figure; the final one is needed at close
                d = _lost_days(form.get("lost_days"))
                if d is None:
                    return "hrm.safe.err.lost_days"
        changes = [f"{k}: {inc[k]} -> {v}" for k, v in (("kind", kind), ("severity", sev)) if inc[k] != v]
        if lost != bool(inc["is_lost_time"]) or (d and str(d) != (inc["lost_days"] or "")):
            changes.append(f"lost time: {'yes' if lost else 'no'}" + (f", {d} days" if d else ""))
        _touch(conn, iid, kind=kind, severity=sev, root_cause=root, root_cause_category=cat,
               is_lost_time=1 if lost else 0, lost_days=str(d) if d else (inc["lost_days"] if lost else None),
               injured_employee_id=inj, injury_body_part=_txt(form, "injury_body_part", 120),
               injury_nature=_txt(form, "injury_nature", 120), first_aid=1 if form.get("first_aid") == "1" else 0,
               investigated_by=user["username"], investigated_at=utcnow(),
               status="under_investigation" if inc["status"] == "reported" else inc["status"])
        _event(conn, iid, "investigated", "; ".join(changes), user)
        S.audit(conn, user, "hrm_safety_investigate", inc["ref"])
        _alert_serious(conn, _inc(conn, iid), user)
        if lost:
            _tell_time_office(conn, inc, inj, d or (_lost_days(inc["lost_days"])))
        conn.commit()
        return None
    finally:
        conn.close()


def add_action(user, iid, form):
    atype, desc, owner = form.get("action_type"), _txt(form, "description", 1000), S.to_int(form.get("owner_user_id"))
    try:
        due = S.iso(form.get("due_date"), required=True)
    except S.Err:
        return "hrm.safe.err.date"
    if atype not in ACTION_TYPES or not desc or not owner:
        return "hrm.safe.err.required"
    conn = get_db()
    try:
        inc, err = _manageable(conn, user, iid)
        if err:
            return err
        if not conn.execute("SELECT 1 FROM users WHERE id=? AND is_active=1", (owner,)).fetchone():
            return "hrm.safe.err.bad_owner"
        aid = conn.execute("INSERT INTO hrm_safety_actions (incident_id, action_type, description, owner_user_id, "
                           "due_date, status, created_by, created_at) VALUES (?,?,?,?,?,'open',?,?)",
                           (iid, atype, desc, owner, due, user["username"], utcnow())).lastrowid
        _touch(conn, iid, status="actions_pending")
        _event(conn, iid, "action_added", f"{atype}: {desc[:120]} (due {due})", user)
        B.to_users(conn, [B.username_of(conn, owner)], f"hrm:safe:act:{aid}", "Safety action assigned to you",
                   f"{inc['ref']}: due {due}", f"/hr/safety/{iid}")
        S.audit(conn, user, "hrm_safety_action", f"{inc['ref']} action {aid}")
        conn.commit()
        return None
    finally:
        conn.close()


def update_action(user, aid, form):
    """Returns (incident_id, error). The owner or HSE moves an action on; 'done' needs a note."""
    status, note = form.get("status"), _txt(form, "done_note", 1000)
    if status not in ("in_progress", "done"):
        return None, "hrm.safe.err.bad_input"
    if status == "done" and not note:
        return None, "hrm.safe.err.done_note"
    conn = get_db()
    try:
        a = conn.execute("SELECT * FROM hrm_safety_actions WHERE id=?", (aid,)).fetchone()
        inc = _inc(conn, a["incident_id"]) if a else None
        if not a or not (a["owner_user_id"] == user["id"] or (access(conn, user, inc) == "hse"
                                                              and user_has_permission(user, MANAGE))):
            return None, "hrm.safe.err.not_found"
        if a["status"] == "done" or inc["status"] == "closed":
            return a["incident_id"], "hrm.safe.err.closed"
        conn.execute("UPDATE hrm_safety_actions SET status=?, done_note=COALESCE(?, done_note), done_by=?, done_at=? "
                     "WHERE id=?", (status, note, user["username"] if status == "done" else None,
                                    utcnow() if status == "done" else None, aid))
        _event(conn, a["incident_id"], "action_" + status, (note or "")[:200], user)
        S.audit(conn, user, "hrm_safety_action_" + status, f"{inc['ref']} action {aid}")
        if status == "done":
            B.to_perm(conn, MANAGE, f"hrm:safe:act:{aid}:done", "Safety action done", f"{inc['ref']}: action {aid} is done",
                      f"/hr/safety/{inc['id']}", exclude=(user["username"],))
        conn.commit()
        return a["incident_id"], None
    finally:
        conn.close()


def close(user, iid, form):
    lost = form.get("is_lost_time") == "1"
    conn = get_db()
    try:
        inc, err = _manageable(conn, user, iid)
        if err:
            return err
        if not inc["root_cause"]:
            return "hrm.safe.err.root_cause"
        if conn.execute("SELECT 1 FROM hrm_safety_actions WHERE incident_id=? AND status!='done'", (iid,)).fetchone():
            return "hrm.safe.err.actions_open"
        d = None
        if lost:
            if inc["kind"] != "injury" or not inc["injured_employee_id"]:
                return "hrm.safe.err.lost_time_injury"
            d = _lost_days(form.get("lost_days"))
            if d is None:
                return "hrm.safe.err.lost_days"
        _touch(conn, iid, status="closed", is_lost_time=1 if lost else 0, lost_days=str(d) if d else None,
               closed_by=user["username"], closed_at=utcnow())
        _event(conn, iid, "closed", f"lost days {d}" if d else "", user)
        S.audit(conn, user, "hrm_safety_close", inc["ref"])
        if lost:
            _tell_time_office(conn, inc, inc["injured_employee_id"], d)
        if inc["reporter_user_id"] != user["id"]:
            B.to_users(conn, [B.username_of(conn, inc["reporter_user_id"])], f"hrm:safe:{iid}:closed",
                       "Safety incident closed", f"{inc['ref']} is closed", f"/hr/safety/{iid}")
        conn.commit()
        return None
    finally:
        conn.close()


def reopen(user, iid, reason):
    reason = (reason or "").strip()[:300]
    if not reason:
        return "hrm.safe.err.required"
    conn = get_db()
    try:
        inc = _inc(conn, iid)
        if not inc or access(conn, user, inc) != "hse" or not user_has_permission(user, MANAGE):
            return "hrm.safe.err.not_found"
        if inc["status"] != "closed":
            return "hrm.safe.err.bad_input"
        _touch(conn, iid, status="under_investigation", closed_by=None, closed_at=None)
        _event(conn, iid, "reopened", reason, user)
        S.audit(conn, user, "hrm_safety_reopen", inc["ref"])
        conn.commit()
        return None
    finally:
        conn.close()


def my_actions(user):
    conn = get_db()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT a.*, i.ref FROM hrm_safety_actions a JOIN hrm_safety_incidents i ON i.id=a.incident_id "
            "WHERE a.owner_user_id=? AND a.status!='done' AND i.status!='closed' ORDER BY a.due_date", (user["id"],))]
    finally:
        conn.close()


def sweep():
    """One bell per overdue action: to its owner, or to the safety officers once the owner's account is closed."""
    conn = get_db()
    try:
        n = 0
        hse = B.holders(conn, MANAGE)
        for a in conn.execute("SELECT a.id, a.incident_id, a.due_date, i.ref, u.username, u.is_active FROM "
                              "hrm_safety_actions a JOIN hrm_safety_incidents i ON i.id=a.incident_id LEFT JOIN users u "
                              "ON u.id=a.owner_user_id WHERE a.status!='done' AND "
                              "i.status!='closed' AND a.due_date<?", (today().isoformat(),)).fetchall():
            B.to_users(conn, [a["username"]] if a["is_active"] else hse, f"hrm:safe:overdue:{a['id']}:{a['due_date']}",
                       "Safety action overdue", f"{a['ref']}: was due {a['due_date']}", f"/hr/safety/{a['incident_id']}")
            n += 1
        conn.commit()
        return n
    finally:
        conn.close()


def search(user, q, lang="en"):
    if not user_has_permission(user, VIEW) or len((q or "").strip()) < 2:
        return []
    return [{"type": "Safety incident", "name": r["ref"], "sub": (r["summary"] or "")[:80], "url": f"/hr/safety/{r['id']}"}
            for r in register(user, {"q": q}, lang)[0][:10]]


def work_items(user):
    out = []
    n = len(my_actions(user))
    if n:
        out.append(("hrm.safe.mw.actions", "Safety actions assigned to me", n, "/hr/me/safety"))
    if user_has_permission(user, MANAGE):
        conn = get_db()
        try:
            where, args, _ = _where(conn, user, {"status": "reported"})
            n = conn.execute("SELECT COUNT(*) AS n FROM hrm_safety_incidents i WHERE " + " AND ".join(where),
                             args).fetchone()["n"]
        finally:
            conn.close()
        if n:
            out.append(("hrm.safe.mw.new", "Safety incidents to investigate", n, "/hr/safety?status=reported"))
    return out
