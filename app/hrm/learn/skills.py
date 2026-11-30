"""
HR lane E — skills framework over the People skill matrix.

ppl_skills (app/people) stays the ONE current level per employee and operation — planning /
MES read it through people.services.best_operators and /people/skills edits it. This module
adds what the HR package's skills graph had: a catalogue (hrm_skills, operation = the
ppl_skills key), named levels, a dated assessment history with evidence and a certificate
expiry (hrm_skill_assessments), the worker passport and the qualified-people search.
An assessment writes through to ppl_skills (level only; the measured efficiency is kept).
"""
from datetime import timedelta

from app.db import get_db, utcnow
from app.hrm.core import services as S
from app.hrm.learn import services as L
from app.hrm.learn.schema import backfill_skills

CATEGORIES = ("sewing", "cutting", "finishing", "quality", "machine", "general")
PASSPORT_SOON = 90        # HR package: skill certificates expiring within 90 days


def skills(conn, category=None, active_only=False):
    where, args = ["1=1"], []
    if category in CATEGORIES:
        where.append("k.category=?")
        args.append(category)
    if active_only:
        where.append("k.active=1")
    return [dict(r) for r in conn.execute(
        "SELECT k.*, (SELECT COUNT(*) FROM ppl_skills p WHERE p.operation=k.operation) AS n_people FROM hrm_skills k "
        "WHERE " + " AND ".join(where) + " ORDER BY k.category, k.code", args)]


def levels(conn):
    return [dict(r) for r in conn.execute("SELECT * FROM hrm_skill_levels ORDER BY level")]


def level_name(lvls, n, lang="en"):
    for lv in lvls:
        if lv["level"] == n:
            return lv.get(f"name_{lang}") or lv["name_en"]
    return str(n or "")


def name_of(k, lang="en"):
    return (k or {}).get(f"name_{lang}") or (k or {}).get("name_en")


def refresh(conn):
    """Pick up operations added on /people/skills since the last boot."""
    try:
        backfill_skills(conn, utcnow())
    except Exception:
        conn.rollback()


def skill_save(form, user, sid=None):
    if not L.can(user, L.LM):
        return False, "hrm.learn.err.forbidden"
    code, name = L._txt(form.get("code"), 30), L._txt(form.get("name_en"), 160)
    if not code or not name:
        return False, "hrm.learn.err.code_title"
    cat = form.get("category") if form.get("category") in CATEGORIES else "general"
    conn = get_db()
    try:
        dup = conn.execute("SELECT id FROM hrm_skills WHERE LOWER(code)=LOWER(?)", (code,)).fetchone()
        if dup and dup["id"] != sid:
            return False, "hrm.learn.err.duplicate"
        vals = (code, cat, name, L._txt(form.get("name_ar"), 160), L._txt(form.get("name_tr"), 160),
                1 if form.get("is_machine") else 0, L._txt(form.get("machine_type"), 80),
                0 if form.get("active") == "0" else 1)
        if sid:
            # the operation key is fixed at creation: it links every ppl_skills row of this skill
            conn.execute("UPDATE hrm_skills SET code=?, category=?, name_en=?, name_ar=?, name_tr=?, is_machine=?, "
                         "machine_type=?, active=? WHERE id=?", vals + (sid,))
        else:
            op = L._txt(form.get("operation"), 120) or name
            if conn.execute("SELECT id FROM hrm_skills WHERE operation=?", (op,)).fetchone():
                return False, "hrm.learn.err.duplicate"
            sid = conn.execute("INSERT INTO hrm_skills (code, category, name_en, name_ar, name_tr, is_machine, "
                               "machine_type, active, operation, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                               vals + (op, utcnow())).lastrowid
        S.audit(conn, user, "hrm_learn_skill_save", f"skill {sid}: {code}")
        conn.commit()
        return True, sid
    finally:
        conn.close()


def levels_save(form, user):
    if not L.can(user, L.LM):
        return False, "hrm.learn.err.forbidden"
    conn = get_db()
    try:
        for lv in levels(conn):
            n = lv["level"]
            en = L._txt(form.get(f"l{n}_en"), 60)
            if en:
                conn.execute("UPDATE hrm_skill_levels SET name_en=?, name_ar=?, name_tr=?, description=? WHERE level=?",
                             (en, L._txt(form.get(f"l{n}_ar"), 60), L._txt(form.get(f"l{n}_tr"), 60),
                              L._txt(form.get(f"l{n}_desc"), 300), n))
        S.audit(conn, user, "hrm_learn_skill_levels", "levels saved")
        conn.commit()
        return True, None
    finally:
        conn.close()


def record(conn, emp_id, skill_id, level, by, on, evidence=None, cert_expires=None, source="assessment",
           only_up=False):
    """One dated assessment + the People matrix cell (level). Inside the caller's transaction."""
    k = conn.execute("SELECT operation FROM hrm_skills WHERE id=?", (skill_id,)).fetchone()
    if not k:
        return False
    level = min(5, max(1, int(level)))
    cur = conn.execute("SELECT id, level FROM ppl_skills WHERE employee_id=? AND operation=?",
                       (emp_id, k["operation"])).fetchone()
    if only_up and cur and (cur["level"] or 0) >= level:
        return False
    now = utcnow()
    conn.execute("INSERT INTO hrm_skill_assessments (employee_id, skill_id, level, assessed_by, assessed_on, "
                 "evidence_note, certificate_expires, source, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                 (emp_id, skill_id, level, by, on, evidence, cert_expires, source, now))
    if cur:
        conn.execute("UPDATE ppl_skills SET level=?, updated_by=?, updated_at=? WHERE id=?", (level, by, now, cur["id"]))
    else:
        conn.execute("INSERT INTO ppl_skills (employee_id, operation, level, efficiency_pct, updated_by, updated_at) "
                     "VALUES (?,?,?,0,?,?)", (emp_id, k["operation"], level, by, now))
    return True


def assess(form, user):
    if not L.can(user, L.LM):
        return False, "hrm.learn.err.forbidden"
    emp, sid, lv = L._int(form.get("employee_id")), L._int(form.get("skill_id")), L._int(form.get("level"), 1, 5)
    on = L._iso(form.get("assessed_on")) or L.today().isoformat()
    exp = L._iso(form.get("certificate_expires"))
    if not emp or not sid or not lv:
        return False, "hrm.learn.err.assess"
    if exp is False:
        return False, "hrm.learn.err.date"
    conn = get_db()
    try:
        if not L._emp(conn, emp) or not L.hr_scope(conn, user, emp, L.LM):
            return False, "hrm.learn.err.not_found"
        if not conn.execute("SELECT id FROM hrm_skills WHERE id=? AND active=1", (sid,)).fetchone():
            return False, "hrm.learn.err.not_found"
        record(conn, emp, sid, lv, user["username"], on, L._txt(form.get("evidence_note"), 1000), exp or None)
        S.audit(conn, user, "hrm_learn_skill_assess", f"employee {emp} skill {sid} level {lv}")
        conn.commit()
        return True, emp
    finally:
        conn.close()


def passport(conn, emp_id, lang="en"):
    """{'skills': [...], 'expiring': [...], 'expired': [...]} — latest assessment per skill joined to the
    current matrix level; operations with no catalogue row still show (by their People name)."""
    on = L.today()
    soon = (on + timedelta(days=PASSPORT_SOON)).isoformat()
    lvls = levels(conn)
    out = []
    try:
        rows = conn.execute(
            "SELECT p.operation, p.level, p.efficiency_pct, p.updated_at, k.id AS skill_id, k.code, k.category, "
            "k.name_en, k.name_ar, k.name_tr, k.is_machine, k.machine_type FROM ppl_skills p LEFT JOIN hrm_skills k "
            "ON k.operation=p.operation WHERE p.employee_id=? ORDER BY k.category, p.operation", (emp_id,)).fetchall()
    except Exception:
        conn.rollback()
        rows = []
    for r in rows:
        d = dict(r)
        a = d["skill_id"] and conn.execute(
            "SELECT * FROM hrm_skill_assessments WHERE employee_id=? AND skill_id=? ORDER BY assessed_on DESC, id DESC "
            "LIMIT 1", (emp_id, d["skill_id"])).fetchone()
        a = dict(a) if a else {}
        exp = a.get("certificate_expires")
        d.update({"name": name_of(d, lang) or d["operation"], "level_name": level_name(lvls, d["level"], lang),
                  "assessed_on": a.get("assessed_on"), "assessed_by": a.get("assessed_by"),
                  "evidence": a.get("evidence_note"), "cert_expires": exp,
                  "state": ("expired" if exp and exp < on.isoformat() else "expiring" if exp and exp <= soon else "ok")})
        out.append(d)
    return {"skills": out, "expiring": [s for s in out if s["state"] == "expiring"],
            "expired": [s for s in out if s["state"] == "expired"],
            "history": [dict(h) for h in conn.execute(
                "SELECT a.*, k.code, k.name_en FROM hrm_skill_assessments a JOIN hrm_skills k ON k.id=a.skill_id WHERE "
                "a.employee_id=? ORDER BY a.assessed_on DESC, a.id DESC LIMIT 50", (emp_id,))]}


def qualified(conn, user, skill_id, min_level):
    """People in the viewer's scope at or above min_level on a skill, best efficiency first
    (a recommendation only: nobody is allocated from here)."""
    k = conn.execute("SELECT operation FROM hrm_skills WHERE id=?", (skill_id,)).fetchone()
    if not k:
        return []
    sql, params = S.dept_scope_sql(user, "e")
    return [dict(r) for r in conn.execute(
        "SELECT e.id, e.employee_code, e.employee_name, e.department, p.level, p.efficiency_pct FROM ppl_skills p "
        f"JOIN prob_employees e ON e.id=p.employee_id WHERE p.operation=? AND p.level>=? AND {sql} AND {S.ACTIVE_SQL} "
        "AND COALESCE(e.is_deleted,0)=0 ORDER BY p.efficiency_pct DESC, p.level DESC, e.employee_code LIMIT 200",
        [k["operation"], min_level] + params)]


def cert_expiring(conn, user, days_=PASSPORT_SOON):
    on = L.today()
    sql, params = S.dept_scope_sql(user, "e")
    return [dict(r) for r in conn.execute(
        "SELECT a.*, k.code, k.name_en, e.employee_code, e.employee_name FROM hrm_skill_assessments a JOIN hrm_skills k "
        "ON k.id=a.skill_id JOIN prob_employees e ON e.id=a.employee_id WHERE a.certificate_expires IS NOT NULL AND "
        f"a.certificate_expires<=? AND {sql} AND NOT EXISTS (SELECT 1 FROM hrm_skill_assessments b WHERE "
        "b.employee_id=a.employee_id AND b.skill_id=a.skill_id AND (b.assessed_on>a.assessed_on OR (b.assessed_on="
        "a.assessed_on AND b.id>a.id))) ORDER BY a.certificate_expires LIMIT 300",
        [(on + timedelta(days=days_)).isoformat()] + params)]


def cert_bells(conn, on, soon):
    """Skill certificates on the latest assessment: same 30-day / lapsed bells as course certificates."""
    n = 0
    for r in conn.execute(
            "SELECT a.id, a.employee_id, a.certificate_expires, k.code FROM hrm_skill_assessments a JOIN hrm_skills k "
            "ON k.id=a.skill_id WHERE a.certificate_expires IS NOT NULL AND a.certificate_expires<=? AND NOT EXISTS "
            "(SELECT 1 FROM hrm_skill_assessments b WHERE b.employee_id=a.employee_id AND b.skill_id=a.skill_id AND "
            "b.id>a.id)", (soon,)).fetchall():
        lapsed = r["certificate_expires"] < on.isoformat()
        L._bell_emp(conn, r["employee_id"], "Skill certificate expired" if lapsed else "Skill certificate expiring",
                    f"{r['code']} · {r['certificate_expires']}", "/hr/me/skills",
                    f"hrm:learn:skcert:{r['id']}:{'x' if lapsed else '30'}")
        n += 1
    return n
