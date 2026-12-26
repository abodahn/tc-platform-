"""
HR lane E — performance: appraisal cycles, reviews (p7a_appraisal), goals / KPIs, PIPs,
and the employee lifecycle timeline.

Ported from the HR package's lifecycle service (appraisal depth): weighted goals and
competencies, self then manager assessment, calibration with a note, sign-off, then the
employee's acknowledgement (or a refusal recorded with a named witness), appeal and decision.
Here the four review steps run on the HR workflow engine; the gates live in PRE_HOOKS.

Visibility: the employee sees their own review (the manager's ratings only once it is
signed off and shared), the line manager sees the team (reporting line), HR with
hrm_perf_view sees its department scope. The calibration note never reaches the employee.
Every function returns (ok, value-or-i18n-error-key) for writes.
"""
import csv
import io
import json
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from app.db import get_db, utcnow
from app.hrm import workflow as wf
from app.hrm import contracts as C_
from app.hrm.core import services as S
from app.hrm.recruit import common as RC
from app.security import user_has_permission
from app.services.reports import _cell

PV, PM, PA = "hrm_perf_view", "hrm_perf_manage", "hrm_perf_approve"
PX = "hrm_perf_appeal"          # factory manager: the appeals the HR manager may not decide themself
PROCESS = "p7a_appraisal"
STEPS = ("self_review", "manager_review", "calibration", "hr_signoff")
STEP_STATUS = {"self_review": "self_review", "manager_review": "manager_review",
               "calibration": "calibration", "hr_signoff": "pending_signoff"}
STATUSES = ("self_review", "manager_review", "calibration", "pending_signoff", "shared", "appealed",
            "completed", "cancelled")
IN_ENGINE = ("self_review", "manager_review", "calibration", "pending_signoff")
CYCLE_STATUSES = ("draft", "open", "closed", "cancelled")
GOAL_LEVELS = ("company", "department", "team", "individual")
ACK_KINDS = ("acknowledged", "refused_to_sign")
MIN_REFUSAL_CHARS = 20          # a data-quality floor for the account of a refusal (HR package), not a legal rule
PIP_STATUSES = ("draft", "active", "closed", "cancelled")
PIP_OUTCOMES = ("passed", "extended", "failed")
PIP_PROGRESS = ("on_track", "at_risk", "off_track")
PIP_CHECKIN_DAYS = 14
HUNDRED = Decimal("100")
Q2 = Decimal("0.01")
# Default 5-point scale offered on a new cycle; HR edits the labels per cycle before launch.
DEFAULT_SCALE = [
    {"v": 1, "en": "Unsatisfactory", "ar": "غير مُرضٍ", "tr": "Yetersiz"},
    {"v": 2, "en": "Needs improvement", "ar": "يحتاج إلى تحسين", "tr": "Geliştirilmeli"},
    {"v": 3, "en": "Meets expectations", "ar": "يلبي التوقعات", "tr": "Beklentileri karşılıyor"},
    {"v": 4, "en": "Exceeds expectations", "ar": "يفوق التوقعات", "tr": "Beklentilerin üzerinde"},
    {"v": 5, "en": "Outstanding", "ar": "متميز", "tr": "Üstün"},
]


def can(user, perm):
    return bool(user) and user_has_permission(user, perm)


def _lang(user):
    return (user or {}).get("lang_pref") or "en"


def _dec(v):
    s = C_.western(v).strip().replace(",", ".")
    if not s:
        return None
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def _int(v, lo=None, hi=None):
    try:
        n = int(str(v).strip())
    except (TypeError, ValueError):
        return None
    if (lo is not None and n < lo) or (hi is not None and n > hi):
        return None
    return n


def _txt(v, n=2000):
    return (str(v or "").strip()[:n]) or None


def _iso(v):
    try:
        return S.iso(v)
    except S.Err:
        return False


def _ref(conn, table, prefix):
    n = conn.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()["c"] + 1
    return f"{prefix}-{S.today().year}-{n:04d}"


def _user(conn, uid):
    r = uid and conn.execute("SELECT id, username, full_name, role FROM users WHERE id=?", (uid,)).fetchone()
    return dict(r) if r else None


def _emp(conn, emp_id):
    r = conn.execute("SELECT id, employee_code, employee_name, department, dept_id, section_id, job_id, "
                     "manager_employee_id, user_id, joining_date, hire_date FROM prob_employees "
                     "WHERE id=? AND COALESCE(is_deleted,0)=0", (emp_id,)).fetchone()
    return dict(r) if r else None


def _bell_user(conn, uid, title, msg, link, key):
    u = _user(conn, uid)
    if u:
        S.bell(conn, title, msg, link, ext_key=f"{key}:{u['username']}", target_user=u["username"])


def _employee_user(conn, emp_id):
    return wf._user_of_employee(conn, emp_id)


def my_emp(conn, user):
    return wf._employee_of_user(conn, user["id"]) if user else None


def is_manager_of(conn, user, emp_id):
    me = my_emp(conn, user)
    if not me or not emp_id:
        return False
    r = conn.execute("SELECT manager_employee_id FROM prob_employees WHERE id=?", (emp_id,)).fetchone()
    return bool(r and r["manager_employee_id"] == me)


def hr_scope(conn, user, emp_id):
    """True when HR `user` (hrm_perf_view) may see this employee (department scope)."""
    if not can(user, PV):
        return False
    sql, params = S.dept_scope_sql(user, "e")
    return bool(conn.execute(f"SELECT 1 FROM prob_employees e WHERE e.id=? AND {sql}", [emp_id] + params).fetchone())


def has_team(conn, user):
    me = my_emp(conn, user)
    return bool(me and conn.execute("SELECT 1 FROM prob_employees WHERE manager_employee_id=? "
                                    "AND COALESCE(is_deleted,0)=0 LIMIT 1", (me,)).fetchone())


# ---- scale and scores --------------------------------------------------------------
def scale_of(cycle):
    try:
        sc = json.loads((cycle or {}).get("scale_json") or "[]")
    except ValueError:
        sc = []
    return sc or DEFAULT_SCALE


def scale_max(cycle):
    return max(int(s["v"]) for s in scale_of(cycle))


def rating_label(cycle, v, lang="en"):
    for s in scale_of(cycle):
        if v is not None and int(s["v"]) == int(v):
            return s.get(lang) or s.get("en")
    return None


def last_shared_rating(conn, employee_ids):
    """{employee_id: {review_id, cycle, on, rating, label, max}}: the newest result the employee has seen
    (shared, appealed or completed). Read-only facts for the raise and job-change pages: the caller shows a
    row only to somebody who may open that review, and no pay is worked out from it."""
    ids, out = sorted({int(x) for x in employee_ids if x}), {}
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        for r in conn.execute(
                "SELECT r.id, r.employee_id, r.final_rating, r.shared_at, c.name, c.scale_json FROM hrm_appr_reviews r "
                "JOIN hrm_appr_cycles c ON c.id=r.cycle_id WHERE r.status IN ('shared','appealed','completed') AND "
                f"r.final_rating IS NOT NULL AND r.employee_id IN ({','.join('?' * len(part))}) "
                "ORDER BY COALESCE(r.shared_at, ''), r.id", part).fetchall():
            cy = {"scale_json": r["scale_json"]}
            out[r["employee_id"]] = {"review_id": r["id"], "cycle": r["name"], "on": r["shared_at"],
                                     "rating": r["final_rating"], "max": scale_max(cy),
                                     "label": {x: rating_label(cy, r["final_rating"], x) for x in ("en", "ar", "tr")}}
    return out


def _weighted(rows, rating_key):
    """Weighted mean of rows' ratings (Decimal, 0.01) over the rated rows, None when nothing is rated."""
    num = den = Decimal("0")
    for r in rows:
        w, v = _dec(r.get("weight")) or Decimal("0"), r.get(rating_key)
        if v is None or w <= 0:
            continue
        num += w * Decimal(int(v))
        den += w
    return (num / den).quantize(Q2, rounding=ROUND_HALF_UP) if den else None


def compute(goals, scores, goals_weight, who="manager"):
    """(goal_score, criteria_score, overall). The overall blends the two by the template's
    goals weight %; when only one part is rated it is that part."""
    key = who + "_rating"
    g = _weighted(goals, key)
    c = _weighted(scores, key)
    gw = _dec(goals_weight)
    gw = Decimal("60") if gw is None else min(HUNDRED, max(Decimal("0"), gw))
    if g is not None and c is not None:
        overall = ((g * gw + c * (HUNDRED - gw)) / HUNDRED).quantize(Q2, rounding=ROUND_HALF_UP)
    else:
        overall = g if g is not None else c
    return g, c, overall


def round_rating(score):
    return int(Decimal(score).quantize(Decimal("1"), rounding=ROUND_HALF_UP)) if score is not None else None


# ---- templates ------------------------------------------------------------------------
def templates(conn, active_only=False):
    rows = [dict(r) for r in conn.execute("SELECT * FROM hrm_appr_templates "
                                          + ("WHERE active=1 " if active_only else "") + "ORDER BY name_en")]
    for t in rows:
        t["criteria"] = criteria(conn, t["id"])
        t["weight_total"] = sum((_dec(c["weight"]) or Decimal("0")) for c in t["criteria"])
        t["in_use"] = template_in_use(conn, t["id"])
    return rows


def template_in_use(conn, tid):
    """A launched cycle's reviews read the template's criteria and goals weight, so once one is
    launched the scoring parts are frozen (HR copies the template to change them)."""
    return bool(conn.execute("SELECT 1 FROM hrm_appr_cycles WHERE template_id=? AND status IN ('open','closed') "
                             "LIMIT 1", (tid,)).fetchone())


def criteria(conn, tid):
    return [dict(r) for r in conn.execute("SELECT * FROM hrm_appr_criteria WHERE template_id=? ORDER BY sort, id",
                                          (tid,))]


def template_save(form, user, tid=None):
    if not can(user, PM):
        return False, "hrm.perf.err.forbidden"
    name = _txt(form.get("name_en"), 120)
    if not name:
        return False, "hrm.perf.err.name"
    gw = _dec(form.get("goals_weight"))
    if gw is None or gw < 0 or gw > HUNDRED:
        return False, "hrm.perf.err.weight"
    conn = get_db()
    try:
        now = utcnow()
        vals = (name, _txt(form.get("name_ar"), 120), _txt(form.get("name_tr"), 120), str(gw),
                0 if form.get("active") == "0" else 1)
        if tid:
            old = conn.execute("SELECT goals_weight FROM hrm_appr_templates WHERE id=?", (tid,)).fetchone()
            if not old:
                return False, "hrm.perf.err.not_found"
            if _dec(old["goals_weight"]) != gw and template_in_use(conn, tid):
                return False, "hrm.perf.err.template_in_use"
            conn.execute("UPDATE hrm_appr_templates SET name_en=?, name_ar=?, name_tr=?, goals_weight=?, active=?, "
                         "updated_at=? WHERE id=?", vals + (now, tid))
        else:
            tid = conn.execute("INSERT INTO hrm_appr_templates (name_en, name_ar, name_tr, goals_weight, active, "
                               "created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                               vals + (user["username"], now, now)).lastrowid
        S.audit(conn, user, "hrm_perf_template_save", f"template {tid}: {name}")
        conn.commit()
        return True, tid
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def criterion_save(tid, form, user):
    """Add (no id) / update / delete (delete=1) one criterion of a template."""
    if not can(user, PM):
        return False, "hrm.perf.err.forbidden"
    conn = get_db()
    try:
        if not conn.execute("SELECT id FROM hrm_appr_templates WHERE id=?", (tid,)).fetchone():
            return False, "hrm.perf.err.not_found"
        if template_in_use(conn, tid):
            return False, "hrm.perf.err.template_in_use"
        cid = _int(form.get("id"))
        if cid and form.get("delete") == "1":
            conn.execute("DELETE FROM hrm_appr_criteria WHERE id=? AND template_id=?", (cid, tid))
            conn.commit()
            return True, tid
        comp_id = _int(form.get("competency_id"))
        name = _txt(form.get("name_en"), 160)
        if comp_id and not name:
            c = conn.execute("SELECT name_en, name_ar, name_tr FROM hrm_competencies WHERE id=?", (comp_id,)).fetchone()
            if c:
                name = c["name_en"]
                form = dict(form, name_ar=form.get("name_ar") or c["name_ar"], name_tr=form.get("name_tr") or c["name_tr"])
        if not name:
            return False, "hrm.perf.err.name"
        w = _dec(form.get("weight"))
        if w is None or w < 0 or w > HUNDRED:
            return False, "hrm.perf.err.weight"
        vals = (comp_id, name, _txt(form.get("name_ar"), 160), _txt(form.get("name_tr"), 160),
                _txt(form.get("description"), 500), str(w), _int(form.get("sort")) or 0)
        if cid:
            conn.execute("UPDATE hrm_appr_criteria SET competency_id=?, name_en=?, name_ar=?, name_tr=?, description=?, "
                         "weight=?, sort=? WHERE id=? AND template_id=?", vals + (cid, tid))
        else:
            conn.execute("INSERT INTO hrm_appr_criteria (competency_id, name_en, name_ar, name_tr, description, weight, "
                         "sort, template_id) VALUES (?,?,?,?,?,?,?,?)", vals + (tid,))
        conn.commit()
        return True, tid
    finally:
        conn.close()


def template_copy(tid, user):
    """A new editable template with the same criteria (the way to change a template in use)."""
    if not can(user, PM):
        return False, "hrm.perf.err.forbidden"
    conn = get_db()
    try:
        t = conn.execute("SELECT * FROM hrm_appr_templates WHERE id=?", (tid,)).fetchone()
        if not t:
            return False, "hrm.perf.err.not_found"
        now = utcnow()
        nid = conn.execute("INSERT INTO hrm_appr_templates (name_en, name_ar, name_tr, goals_weight, active, "
                           "created_by, created_at, updated_at) VALUES (?,?,?,?,1,?,?,?)",
                           ((t["name_en"] + " (2)")[:120], t["name_ar"] and (t["name_ar"] + " (2)")[:120],
                            t["name_tr"] and (t["name_tr"] + " (2)")[:120], t["goals_weight"], user["username"], now,
                            now)).lastrowid
        for c in criteria(conn, tid):
            conn.execute("INSERT INTO hrm_appr_criteria (template_id, competency_id, name_en, name_ar, name_tr, "
                         "description, weight, sort) VALUES (?,?,?,?,?,?,?,?)",
                         (nid, c["competency_id"], c["name_en"], c["name_ar"], c["name_tr"], c["description"],
                          c["weight"], c["sort"]))
        S.audit(conn, user, "hrm_perf_template_copy", f"template {tid} -> {nid}")
        conn.commit()
        return True, nid
    finally:
        conn.close()


def competencies(conn):
    try:
        return [dict(r) for r in conn.execute("SELECT id, code, name_en, name_ar, name_tr FROM hrm_competencies "
                                              "WHERE COALESCE(active,1)=1 ORDER BY name_en")]
    except Exception:
        conn.rollback()
        return []


# ---- cycles -------------------------------------------------------------------------
def cycles(conn):
    rows = [dict(r) for r in conn.execute(
        "SELECT c.*, t.name_en AS template_name, (SELECT COUNT(*) FROM hrm_appr_reviews r WHERE r.cycle_id=c.id) AS n, "
        "(SELECT COUNT(*) FROM hrm_appr_reviews r WHERE r.cycle_id=c.id AND r.status='completed') AS n_done "
        "FROM hrm_appr_cycles c LEFT JOIN hrm_appr_templates t ON t.id=c.template_id ORDER BY c.id DESC")]
    return rows


def get_cycle(conn, cid):
    r = conn.execute("SELECT c.*, t.name_en AS template_name, t.goals_weight FROM hrm_appr_cycles c "
                     "LEFT JOIN hrm_appr_templates t ON t.id=c.template_id WHERE c.id=?", (cid,)).fetchone()
    if not r:
        return None
    c = dict(r)
    c["scale"] = scale_of(c)
    try:
        c["population"] = json.loads(c.get("population_json") or "{}")
    except ValueError:
        c["population"] = {}
    c["counts"] = {r["status"]: r["n"] for r in conn.execute(
        "SELECT status, COUNT(*) AS n FROM hrm_appr_reviews WHERE cycle_id=? GROUP BY status", (cid,))}
    c["unstarted"] = unstarted(conn, cid)
    return c


def _scale_from_form(form):
    n = _int(form.get("scale_max"), 3, 7) or 5
    out = []
    for v in range(1, n + 1):
        d = next((s for s in DEFAULT_SCALE if s["v"] == v), {"en": str(v), "ar": str(v), "tr": str(v)})
        out.append({"v": v, **{lg: _txt(form.get(f"scale_{v}_{lg}"), 60) or d.get(lg) or str(v)
                               for lg in ("en", "ar", "tr")}})
    return out


def _ids(form, key):
    vals = form.getlist(key) if hasattr(form, "getlist") else (form.get(key) or [])
    return sorted({n for n in (_int(v) for v in vals) if n})


def cycle_save(form, user, cid=None):
    if not can(user, PM):
        return False, "hrm.perf.err.forbidden"
    name = _txt(form.get("name"), 160)
    if not name:
        return False, "hrm.perf.err.name"
    dates = {k: _iso(form.get(k)) for k in ("period_from", "period_to", "self_due", "manager_due")}
    if False in dates.values():
        return False, "hrm.perf.err.date"
    if dates["period_from"] and dates["period_to"] and dates["period_to"] < dates["period_from"]:
        return False, "hrm.perf.err.period"
    tid = _int(form.get("template_id"))
    pop = {k: _ids(form, k) for k in ("dept_id", "section_id", "job_id")}
    conn = get_db()
    try:
        if not tid or not conn.execute("SELECT id FROM hrm_appr_templates WHERE id=? AND active=1", (tid,)).fetchone():
            return False, "hrm.perf.err.template"
        now = utcnow()
        vals = (name, dates["period_from"], dates["period_to"], dates["self_due"], dates["manager_due"], tid,
                json.dumps(_scale_from_form(form), ensure_ascii=False), 0 if form.get("self_review") in (None, "", "0")
                else 1, json.dumps({k: v for k, v in pop.items() if v}))
        if cid:
            c = conn.execute("SELECT status FROM hrm_appr_cycles WHERE id=?", (cid,)).fetchone()
            if not c:
                return False, "hrm.perf.err.not_found"
            if c["status"] != "draft":
                return False, "hrm.perf.err.not_draft"
            conn.execute("UPDATE hrm_appr_cycles SET name=?, period_from=?, period_to=?, self_due=?, manager_due=?, "
                         "template_id=?, scale_json=?, self_review=?, population_json=?, updated_at=? WHERE id=?",
                         vals + (now, cid))
        else:
            cid = conn.execute("INSERT INTO hrm_appr_cycles (name, period_from, period_to, self_due, manager_due, "
                               "template_id, scale_json, self_review, population_json, ref, status, created_by, "
                               "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,'draft',?,?,?)",
                               vals + (_ref(conn, "hrm_appr_cycles", "APR"), user["username"], now, now)).lastrowid
        S.audit(conn, user, "hrm_perf_cycle_save", f"cycle {cid}: {name}")
        conn.commit()
        return True, cid
    finally:
        conn.close()


def population(conn, cycle):
    """Active employees the cycle reaches (all when no filter is set)."""
    pop = cycle.get("population") or {}
    where, args = [S.ACTIVE_SQL, "COALESCE(e.is_deleted,0)=0"], []
    for col in ("dept_id", "section_id", "job_id"):
        ids = [int(i) for i in pop.get(col) or []]
        if ids:
            where.append(f"e.{col} IN ({','.join('?' * len(ids))})")
            args += ids
    return [dict(r) for r in conn.execute(
        "SELECT e.id, e.employee_code, e.employee_name, e.manager_employee_id FROM prob_employees e WHERE "
        + " AND ".join(where) + " ORDER BY e.employee_code", args)]


def _onboarding_goals(conn, emp_id, cycle=None):
    """The 3-month KPI plan from the employee's latest onboarding plan (lane D), one goal per line.
    Only for the cycle that covers the plan (its day 90 / start in the period or the 90 days before
    it) and only once: a later cycle never re-imports probation KPIs."""
    try:
        p = conn.execute("SELECT id, kpis, COALESCE(day90_date, start_date, SUBSTR(created_at, 1, 10)) AS d "
                         "FROM hrm_onb_plans WHERE employee_id=? AND status!='cancelled' "
                         "ORDER BY id DESC LIMIT 1", (emp_id,)).fetchone()
    except Exception:
        conn.rollback()
        return None, []
    if not p:
        return None, []
    cy = cycle or {}
    d, lo, hi = p["d"] or "", cy.get("period_from"), cy.get("period_to")
    lo = lo and (date.fromisoformat(lo) - timedelta(days=90)).isoformat()
    used = conn.execute("SELECT 1 FROM hrm_appr_reviews WHERE onb_plan_id=? LIMIT 1", (p["id"],)).fetchone()
    if used or (d and lo and d < lo) or (d and hi and d > hi):
        return None, []
    if not (p["kpis"] or "").strip():
        return p["id"], []
    lines = [ln.strip(" -•\t") for ln in p["kpis"].splitlines() if ln.strip(" -•\t")][:20]
    return p["id"], lines


def _even_weights(n):
    """n weights (Decimal text) summing to exactly 100.00; the remainder goes to the last one."""
    if not n:
        return []
    w = (HUNDRED / n).quantize(Q2, rounding=ROUND_HALF_UP)
    out = [w] * (n - 1)
    return [str(x) for x in out + [HUNDRED - sum(out, Decimal("0"))]]


START_BATCH = 150      # engine starts per request: a factory-wide launch finishes over a few clicks, never times out
SYSTEM_REQUESTER = {"id": 0, "username": "system"}   # never a real approver, so it blocks nobody


def _add_reviews(conn, cy, crit, people, now):
    """One review per person not yet in the cycle (goals from the onboarding KPIs, a score row per
    criterion). The engine instance is started later by start_missing. Returns the count added."""
    n = 0
    for e in people:
        if conn.execute("SELECT id FROM hrm_appr_reviews WHERE cycle_id=? AND employee_id=?",
                        (cy["id"], e["id"])).fetchone():
            continue
        plan_id, kpis = _onboarding_goals(conn, e["id"], cy)
        rid = conn.execute("INSERT INTO hrm_appr_reviews (cycle_id, employee_id, manager_employee_id, onb_plan_id, "
                           "status, created_at, updated_at) VALUES (?,?,?,?,'self_review',?,?)",
                           (cy["id"], e["id"], e["manager_employee_id"], plan_id, now, now)).lastrowid
        for title, w in zip(kpis, _even_weights(len(kpis))):
            conn.execute("INSERT INTO hrm_appr_goals (review_id, level, title, weight, source, created_by, "
                         "created_at) VALUES (?, 'individual', ?, ?, 'onboarding', 'system', ?)",
                         (rid, title[:300], w, now))
        for c in crit:
            conn.execute("INSERT INTO hrm_appr_scores (review_id, criterion_id) VALUES (?,?)", (rid, c["id"]))
        n += 1
    return n


def launch(cid, user):
    """Draft -> open: one review per employee in the population, goals from onboarding KPIs,
    criterion rows from the template, then one p7a_appraisal instance per review (in batches:
    start_missing resumes whatever a timed-out request left unstarted)."""
    if not can(user, PM):
        return False, "hrm.perf.err.forbidden"
    conn = get_db()
    try:
        cy = get_cycle(conn, cid)
        if not cy:
            return False, "hrm.perf.err.not_found"
        if cy["status"] != "draft":
            return False, "hrm.perf.err.not_draft"
        crit = criteria(conn, cy["template_id"])
        if not crit and not cy.get("goals_weight"):
            return False, "hrm.perf.err.template"
        if crit and sum((_dec(c["weight"]) or Decimal("0")) for c in crit) != HUNDRED:
            return False, "hrm.perf.err.criteria_weights"
        people = population(conn, cy)
        if not people:
            return False, "hrm.perf.err.no_population"
        now = utcnow()
        made = _add_reviews(conn, cy, crit, people, now)
        conn.execute("UPDATE hrm_appr_cycles SET status='open', launched_by=?, launched_at=?, updated_at=? WHERE id=?",
                     (user["username"], now, now, cid))
        S.audit(conn, user, "hrm_perf_cycle_launch", f"cycle {cid}: {made} reviews")
        conn.commit()
    finally:
        conn.close()
    start_missing(cid, user)
    return True, made


def add_missing(cid, user):
    """Open cycle: add the population's people who have no review yet (new joiners), then start them."""
    if not can(user, PM):
        return False, "hrm.perf.err.forbidden"
    conn = get_db()
    try:
        cy = get_cycle(conn, cid)
        if not cy:
            return False, "hrm.perf.err.not_found"
        if cy["status"] != "open":
            return False, "hrm.perf.err.not_open"
        n = _add_reviews(conn, cy, criteria(conn, cy["template_id"]), population(conn, cy), utcnow())
        S.audit(conn, user, "hrm_perf_cycle_add", f"cycle {cid}: {n} reviews added")
        conn.commit()
    finally:
        conn.close()
    start_missing(cid, user)
    return True, n


def unstarted(conn, cid):
    return conn.execute("SELECT COUNT(*) AS n FROM hrm_appr_reviews WHERE cycle_id=? AND wf_instance_id IS NULL "
                        "AND status='self_review'", (cid,)).fetchone()["n"]


def start_missing(cid, user, limit=None):
    """Start the p7a_appraisal instance of up to `limit` reviews of an open cycle that have none
    (each start commits on its own). Returns (True, how many are still unstarted)."""
    if not can(user, PM):
        return False, "hrm.perf.err.forbidden"
    conn = get_db()
    try:
        cy = get_cycle(conn, cid)
        if not cy or cy["status"] != "open":
            return False, "hrm.perf.err.not_open"
        todo = [dict(r) for r in conn.execute(
            "SELECT id, employee_id FROM hrm_appr_reviews WHERE cycle_id=? AND wf_instance_id IS NULL AND "
            "status='self_review' ORDER BY id LIMIT ?", (cid, limit or START_BATCH))]
    finally:
        conn.close()
    for r in todo:
        conn = get_db()
        try:
            # shortcut: a re-check, not a lock; two HR users clicking at the same instant could still double-start
            cur = conn.execute("SELECT wf_instance_id FROM hrm_appr_reviews WHERE id=?", (r["id"],)).fetchone()
            if cur["wf_instance_id"]:
                continue
            emp_uid = _employee_user(conn, r["employee_id"])
            requester = _user(conn, emp_uid or wf._manager_of(conn, r["employee_id"])) or SYSTEM_REQUESTER
        finally:
            conn.close()
        st = wf.start(PROCESS, "employee", r["employee_id"], requester,
                      {"employee_id": r["employee_id"], "review_id": r["id"], "cycle_id": cid,
                       "self_review": bool(cy["self_review"] and emp_uid)})
        conn = get_db()
        try:
            conn.execute("UPDATE hrm_appr_reviews SET wf_instance_id=?, status=?, updated_at=? WHERE id=?",
                         (st["id"], STEP_STATUS.get(st["current_step"], "self_review"), utcnow(), r["id"]))
            _apply_due(conn, st["id"], cy)
            conn.commit()
        finally:
            conn.close()
    conn = get_db()
    try:
        return True, unstarted(conn, cid)
    finally:
        conn.close()


def _due_utc(d):
    """A cycle deadline (Cairo calendar date) as the end of that day in naive UTC."""
    return RC.local_to_utc(f"{d} 23:59") if d else None


def _apply_due(conn, inst_id, cy):
    """The cycle's self / manager deadlines drive the open task's due date (overdue, reminders)."""
    for step, col in (("self_review", "self_due"), ("manager_review", "manager_due")):
        due = _due_utc(cy.get(col))
        if due:
            conn.execute("UPDATE hrm_wf_tasks SET due_at=? WHERE instance_id=? AND step_key=? AND status='open'",
                         (due, inst_id, step))


def cycle_close(cid, user, cancel=False):
    if not can(user, PM):
        return False, "hrm.perf.err.forbidden"
    conn = get_db()
    try:
        cy = conn.execute("SELECT status FROM hrm_appr_cycles WHERE id=?", (cid,)).fetchone()
        if not cy:
            return False, "hrm.perf.err.not_found"
        now = utcnow()
        if cancel:
            if cy["status"] != "draft":
                return False, "hrm.perf.err.not_draft"
            conn.execute("UPDATE hrm_appr_cycles SET status='cancelled', closed_by=?, closed_at=?, updated_at=? "
                         "WHERE id=?", (user["username"], now, now, cid))
        else:
            if cy["status"] != "open":
                return False, "hrm.perf.err.not_open"
            busy = conn.execute("SELECT COUNT(*) AS n FROM hrm_appr_reviews WHERE cycle_id=? AND status IN "
                                "('self_review','manager_review','calibration','pending_signoff','appealed')",
                                (cid,)).fetchone()["n"]
            if busy:
                return False, "hrm.perf.err.reviews_open"
            if conn.execute("SELECT id FROM hrm_appr_reviews WHERE cycle_id=? AND status='shared' LIMIT 1",
                            (cid,)).fetchone():       # closing now would take the right to appeal away
                return False, "hrm.perf.err.reviews_unread"
            conn.execute("UPDATE hrm_appr_cycles SET status='closed', closed_by=?, closed_at=?, updated_at=? "
                         "WHERE id=?", (user["username"], now, now, cid))
        S.audit(conn, user, "hrm_perf_cycle_" + ("cancel" if cancel else "close"), f"cycle {cid}")
        conn.commit()
        return True, cid
    finally:
        conn.close()


# ---- reviews: read ------------------------------------------------------------------
_RV_SQL = ("SELECT r.*, e.employee_code, e.employee_name, e.department, e.dept_id, e.user_id AS emp_user_id, "
           "c.name AS cycle_name, c.ref AS cycle_ref, c.status AS cycle_status, c.scale_json, c.self_due, "
           "c.manager_due, c.period_from, c.period_to, c.template_id, c.self_review AS cycle_self_review, "
           "t.goals_weight, m.employee_name AS manager_name "
           "FROM hrm_appr_reviews r JOIN prob_employees e ON e.id=r.employee_id "
           "JOIN hrm_appr_cycles c ON c.id=r.cycle_id LEFT JOIN hrm_appr_templates t ON t.id=c.template_id "
           "LEFT JOIN prob_employees m ON m.id=r.manager_employee_id ")


def _hr_conflict(conn, rv):
    """True when an appeal decider (hrm_perf_approve) signed or managed this review, so cannot judge its appeal."""
    for uid in {rv.get("manager_user_id"), rv.get("signed_by")} - {None}:
        r = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        if r and can(dict(r), PA):
            return True
    return False


def hears_appeal(conn, user, rv):
    """The factory manager's way in: only an appealed review the HR manager is part of (or one he decided)."""
    if not can(user, PX) or rv["status"] != "appealed" and rv.get("appeal_decided_by") != user["id"]:
        return False
    sql, params = S.dept_scope_sql(user, "e")
    return user["id"] not in (rv.get("manager_user_id"), rv.get("signed_by")) and _hr_conflict(conn, rv) and bool(
        conn.execute(f"SELECT 1 FROM prob_employees e WHERE e.id=? AND {sql}", [rv["employee_id"]] + params).fetchone())


def review_access(conn, user, rv):
    """'self' / 'manager' / 'hr' / 'appeal' / None. Self first: an HR officer reads their own review as an employee."""
    if not rv or not user:
        return None
    me = my_emp(conn, user)
    if me and me == rv["employee_id"]:
        return "self"
    if me and (me == rv.get("manager_employee_id") or is_manager_of(conn, user, rv["employee_id"])):
        return "manager"
    if hr_scope(conn, user, rv["employee_id"]) or any(     # or a stand-in on the open step (engine backup / moved)
            t["assignee_user_id"] == user["id"] or not can(user, PV) for t in my_tasks_on(user, rv.get("wf_instance_id"))):
        return "hr"
    return "appeal" if hears_appeal(conn, user, rv) else None


def get_review(conn, rid, lang="en"):
    r = conn.execute(_RV_SQL + "WHERE r.id=?", (rid,)).fetchone()
    if not r:
        return None
    rv = dict(r)
    rv["scale"] = scale_of(rv)
    rv["scale_max"] = scale_max(rv)
    rv["goals"] = [dict(g) for g in conn.execute("SELECT * FROM hrm_appr_goals WHERE review_id=? ORDER BY id", (rid,))]
    rv["scores"] = [dict(s) for s in conn.execute(
        "SELECT s.*, k.name_en, k.name_ar, k.name_tr, k.weight, k.description FROM hrm_appr_scores s "
        "JOIN hrm_appr_criteria k ON k.id=s.criterion_id WHERE s.review_id=? ORDER BY k.sort, k.id", (rid,))]
    for s in rv["scores"]:
        s["name"] = s.get(f"name_{lang}") or s["name_en"]
    rv["goal_weight_total"] = sum((_dec(g["weight"]) or Decimal("0")) for g in rv["goals"])
    rv["self_calc"] = compute(rv["goals"], rv["scores"], rv["goals_weight"], "self")
    rv["final_label"] = rating_label(rv, rv["final_rating"], lang)
    rv["needs_course_list"] = [int(x) for x in (rv.get("needs_course_ids") or "").split(",") if x.strip().isdigit()]
    rv["onb"] = None
    if rv.get("onb_plan_id"):
        try:
            p = conn.execute("SELECT id, ref, three_month_plan, kpis FROM hrm_onb_plans WHERE id=?",
                             (rv["onb_plan_id"],)).fetchone()
            rv["onb"] = dict(p) if p else None
        except Exception:
            conn.rollback()
    if rv.get("ack_witness_employee_id"):
        w = _emp(conn, rv["ack_witness_employee_id"])
        rv["witness_name"] = w and f"{w['employee_code']} · {w['employee_name']}"
    return rv


def view_for(rv, level):
    """What a viewer at `level` may read: the employee sees the manager's assessment only
    once the review is shared, and never the calibration note."""
    shared = rv["status"] in ("shared", "appealed", "completed")
    out = dict(rv)
    if level == "self":
        out["calibration_note"] = None
        if not shared:
            for k in ("manager_comment", "score", "goal_score", "criteria_score", "final_rating", "final_label",
                      "training_needs"):
                out[k] = None
            out["goals"] = [dict(g, manager_rating=None, manager_note=None) for g in rv["goals"]]
            out["scores"] = [dict(s, manager_rating=None) for s in rv["scores"]]
    out["shared"] = shared
    return out


def my_tasks_on(user, inst_id):
    """Open engine tasks on this instance the user may act on now (same rules as act())."""
    if not inst_id:
        return []
    return [t for t in wf.pending_for(user) if t["instance_id"] == inst_id]


def _task(user, rv, step):
    return next((t for t in my_tasks_on(user, rv.get("wf_instance_id")) if t["step_key"] == step), None)


def open_steps(conn, rv):
    if not rv.get("wf_instance_id"):
        return []
    return [r["step_key"] for r in conn.execute("SELECT step_key FROM hrm_wf_tasks WHERE instance_id=? AND "
                                                "status='open'", (rv["wf_instance_id"],))]


def reviews_list(user, f, limit=500):
    conn = get_db()
    try:
        sql, params = S.dept_scope_sql(user, "e")
        where, args = [sql], list(params)
        if _int(f.get("cycle")):
            where.append("r.cycle_id=?")
            args.append(_int(f["cycle"]))
        if f.get("status") in STATUSES:
            where.append("r.status=?")
            args.append(f["status"])
        if _int(f.get("dept")):
            where.append("e.dept_id=?")
            args.append(_int(f["dept"]))
        q = (f.get("q") or "").strip().lower()
        if q:
            where.append("(LOWER(e.employee_name) LIKE ? OR LOWER(e.employee_code) LIKE ?)")
            args += [f"%{q}%", f"%{q}%"]
        rows = [dict(r) for r in conn.execute(_RV_SQL + "WHERE " + " AND ".join(where)
                                              + " ORDER BY r.id DESC LIMIT ?", args + [limit])]
        for r in rows:
            r["final_label"] = rating_label(r, r["final_rating"], _lang(user))
        return rows
    finally:
        conn.close()


def my_reviews(user):
    conn = get_db()
    try:
        me = my_emp(conn, user)
        if not me:
            return []
        rows = [view_for(dict(r, scale=scale_of(dict(r)), goals=[], scores=[],
                              final_label=rating_label(dict(r), r["final_rating"], _lang(user))), "self")
                for r in conn.execute(_RV_SQL + "WHERE r.employee_id=? AND r.status!='cancelled' ORDER BY r.id DESC",
                                      (me,))]
        return rows
    finally:
        conn.close()


def team_reviews(user, status=None):
    conn = get_db()
    try:
        me = my_emp(conn, user)
        if not me:
            return []
        sql = _RV_SQL + ("WHERE (r.manager_employee_id=? OR e.manager_employee_id=?) AND r.status!='cancelled' "
                         "AND c.status IN ('open','closed')")
        args = [me, me]
        if status in STATUSES:
            sql, args = sql + " AND r.status=?", args + [status]
        rows = [dict(r) for r in conn.execute(sql + " ORDER BY r.id DESC LIMIT 500", args)]
    finally:
        conn.close()
    mine = {t["instance_id"]: t["step_key"] for t in wf.pending_for(user) if t["process_key"] == PROCESS}
    for r in rows:
        r["my_step"] = mine.get(r["wf_instance_id"])
        r["final_label"] = rating_label(r, r["final_rating"], _lang(user))
    return rows


def goals_list(user, f, limit=500):
    conn = get_db()
    try:
        sql, params = S.dept_scope_sql(user, "e")
        where, args = [sql, "r.status!='cancelled'"], list(params)
        if _int(f.get("cycle")):
            where.append("r.cycle_id=?")
            args.append(_int(f["cycle"]))
        if f.get("source") in ("manual", "onboarding"):
            where.append("g.source=?")
            args.append(f["source"])
        return [dict(r) for r in conn.execute(
            "SELECT g.*, r.cycle_id, r.status AS review_status, c.name AS cycle_name, e.employee_code, e.employee_name "
            "FROM hrm_appr_goals g JOIN hrm_appr_reviews r ON r.id=g.review_id JOIN hrm_appr_cycles c ON "
            "c.id=r.cycle_id JOIN prob_employees e ON e.id=r.employee_id WHERE " + " AND ".join(where)
            + " ORDER BY g.id DESC LIMIT ?", args + [limit])]
    finally:
        conn.close()


# ---- reviews: write -----------------------------------------------------------------
def _load_for(conn, rid, user):
    rv = get_review(conn, rid, _lang(user))
    return rv, review_access(conn, user, rv)


def goal_save(rid, form, user):
    """Manager (or HR with hrm_perf_manage) adds / deletes a goal while the review is still open for rating."""
    conn = get_db()
    try:
        rv, level = _load_for(conn, rid, user)
        if not rv:
            return False, "hrm.perf.err.not_found"
        if not (level == "manager" or (level == "hr" and can(user, PM))):
            return False, "hrm.perf.err.forbidden"
        if rv["status"] not in ("self_review", "manager_review"):
            return False, "hrm.perf.err.locked"
        gid = _int(form.get("goal_id"))
        if gid and form.get("delete") == "1":
            conn.execute("DELETE FROM hrm_appr_goals WHERE id=? AND review_id=?", (gid, rid))
        else:
            title = _txt(form.get("title"), 300)
            if not title:
                return False, "hrm.perf.err.goal_title"
            lv = form.get("level") if form.get("level") in GOAL_LEVELS else "individual"
            w = _dec(form.get("weight"))
            if w is None or w < 0 or w > HUNDRED:
                return False, "hrm.perf.err.weight"
            vals = (lv, title, _txt(form.get("measure"), 300), _txt(form.get("target"), 200), str(w.quantize(Q2)))
            if gid:
                conn.execute("UPDATE hrm_appr_goals SET level=?, title=?, measure=?, target=?, weight=? "
                             "WHERE id=? AND review_id=?", vals + (gid, rid))
            else:
                conn.execute("INSERT INTO hrm_appr_goals (level, title, measure, target, weight, review_id, source, "
                             "created_by, created_at) VALUES (?,?,?,?,?,?,'manual',?,?)",
                             vals + (rid, user["username"], utcnow()))
        conn.execute("UPDATE hrm_appr_reviews SET updated_at=? WHERE id=?", (utcnow(), rid))
        conn.commit()
        return True, rid
    finally:
        conn.close()


def _save_ratings(conn, rv, form, who):
    mx = rv["scale_max"]
    for g in rv["goals"]:
        v = _int(form.get(f"g_{g['id']}"), 1, mx)
        conn.execute(f"UPDATE hrm_appr_goals SET {who}_rating=? WHERE id=?", (v, g["id"]))
        if who == "manager":
            conn.execute("UPDATE hrm_appr_goals SET manager_note=? WHERE id=?",
                         (_txt(form.get(f"gn_{g['id']}"), 500), g["id"]))
    for s in rv["scores"]:
        v = _int(form.get(f"c_{s['criterion_id']}"), 1, mx)
        conn.execute(f"UPDATE hrm_appr_scores SET {who}_rating=? WHERE id=?", (v, s["id"]))


def _act(user, rv, step, decision, reason=None):
    t = _task(user, rv, step)
    if not t:
        return False, "hrm.perf.err.not_your_step"
    res = wf.act(t["id"], user, decision, reason)
    if not res["ok"]:
        e = res["error"]
        return False, e if e.startswith("hrm.") else "hrm.perf.err.wf_" + e
    return True, rv["id"]


def self_submit(rid, form, user, submit=True):
    conn = get_db()
    try:
        rv, level = _load_for(conn, rid, user)
        if not rv:
            return False, "hrm.perf.err.not_found"
        if level != "self":
            return False, "hrm.perf.err.forbidden"
        if rv["status"] != "self_review":
            return False, "hrm.perf.err.locked"
        _save_ratings(conn, rv, form, "self")
        conn.execute("UPDATE hrm_appr_reviews SET self_comment=?, updated_at=? WHERE id=?",
                     (_txt(form.get("self_comment"), 4000), utcnow(), rid))
        conn.commit()
    finally:
        conn.close()
    return _act(user, rv, "self_review", "approve") if submit else (True, rid)


def manager_submit(rid, form, user, submit=True):
    """The manager's assessment (or HR on the fallback task): ratings, comment, training needs."""
    conn = get_db()
    try:
        rv, level = _load_for(conn, rid, user)
        if not rv:
            return False, "hrm.perf.err.not_found"
        if level == "self":
            return False, "hrm.perf.err.sod_self"
        if rv["status"] != "manager_review" or not _task(user, rv, "manager_review"):
            return False, "hrm.perf.err.not_your_step"
        _save_ratings(conn, rv, form, "manager")
        rv = get_review(conn, rid)
        g, c, overall = compute(rv["goals"], rv["scores"], rv["goals_weight"], "manager")
        course_ids = ",".join(str(i) for i in _ids(form, "needs_course_ids"))
        conn.execute("UPDATE hrm_appr_reviews SET manager_comment=?, training_needs=?, needs_course_ids=?, "
                     "goal_score=?, criteria_score=?, score=?, manager_user_id=?, updated_at=? WHERE id=?",
                     (_txt(form.get("manager_comment"), 4000), _txt(form.get("training_needs"), 2000), course_ids,
                      g and str(g), c and str(c), overall and str(overall), user["id"], utcnow(), rid))
        conn.commit()
    finally:
        conn.close()
    return _act(user, rv, "manager_review", "approve") if submit else (True, rid)


def calibrate(rid, form, user, decision):
    conn = get_db()
    try:
        rv, level = _load_for(conn, rid, user)
        if not rv:
            return False, "hrm.perf.err.not_found"
        if level != "hr":          # role tasks are not department-scoped by the engine
            return False, "hrm.perf.err.forbidden"
        if rv["status"] != "calibration" or not _task(user, rv, "calibration"):
            return False, "hrm.perf.err.not_your_step"
        reason = _txt(form.get("calibration_note"), 2000)
        if decision == "approve":
            fr = _int(form.get("final_rating"), 1, rv["scale_max"])
            if fr is None:
                return False, "hrm.perf.err.final_rating"
            if not reason:
                return False, "hrm.perf.err.calibration_note"
            conn.execute("UPDATE hrm_appr_reviews SET final_rating=?, calibration_note=?, calibrated_by=?, "
                         "calibrated_at=?, updated_at=? WHERE id=?", (fr, reason, user["id"], utcnow(), utcnow(), rid))
            S.audit(conn, user, "hrm_perf_calibrate", f"review {rid}: score {rv['score']} -> {fr}")
            conn.commit()
    finally:
        conn.close()
    return _act(user, rv, "calibration", decision, reason)


def signoff(rid, user, decision, reason=None):
    conn = get_db()
    try:
        rv, level = _load_for(conn, rid, user)
        if not rv:
            return False, "hrm.perf.err.not_found"
        if level != "hr":
            return False, "hrm.perf.err.forbidden"
    finally:
        conn.close()
    if rv["status"] != "pending_signoff":
        return False, "hrm.perf.err.not_your_step"
    return _act(user, rv, "hr_signoff", decision, reason)


def _hr_manage(conn, rid, user):
    """(review, error) for an HR action on one review: hrm_perf_manage and the review in scope."""
    rv, level = _load_for(conn, rid, user)
    if not rv:
        return None, "hrm.perf.err.not_found"
    if level != "hr" or not can(user, PM):
        return None, "hrm.perf.err.forbidden"
    return rv, None


def review_cancel(rid, form, user):
    """HR withdraws one review that has not been shared (a leaver, long leave): its engine
    instance closes as cancelled, so the cycle can still close. A reason is required."""
    reason = _txt(form.get("reason"), 1000)
    conn = get_db()
    try:
        rv, err = _hr_manage(conn, rid, user)
        if err:
            return False, err
        if rv["status"] not in IN_ENGINE:
            return False, "hrm.perf.err.locked"
        if not reason:
            return False, "hrm.perf.err.reason"
        _withdraw(conn, rv, user, reason)
        S.audit(conn, user, "hrm_perf_review_cancel", f"review {rid}: {reason[:200]}")
        conn.commit()
        return True, rid
    finally:
        conn.close()


def _withdraw(conn, rv, user, reason):
    """Close the review's engine instance as cancelled and mark the review withdrawn (user may be None: system)."""
    by, now = (user or {}).get("username") or "system", utcnow()
    inst = rv["wf_instance_id"] and wf._load(conn, rv["wf_instance_id"])
    if inst and inst["status"] == "open":
        conn.execute("UPDATE hrm_wf_tasks SET status='cancelled' WHERE instance_id=? AND status='open'", (inst["id"],))
        wf._close(conn, inst, "cancelled", "cancelled", by, inst["current_step"])
        wf._log(conn, inst["id"], "cancel_reason", by, None, None, reason)
    conn.execute("UPDATE hrm_appr_reviews SET status='cancelled', cancel_reason=?, cancelled_by=?, cancelled_at=?, "
                 "updated_at=? WHERE id=?", (reason, (user or {}).get("id"), now, now, rv["id"]))


def exit_reviews(conn, emp_id, lwd, user, reason):
    """A leaver's reviews (called by exit/people_close, the caller commits): one still being written is
    withdrawn; one already shared keeps its result and stops waiting for a signature; an appeal stays for HR
    to decide. -> what was closed."""
    out, now = [], utcnow()
    for r in conn.execute("SELECT id, status, wf_instance_id FROM hrm_appr_reviews WHERE employee_id=? AND status IN "
                          "('self_review','manager_review','calibration','pending_signoff','shared') ORDER BY id",
                          (emp_id,)).fetchall():
        if r["status"] == "shared":
            conn.execute("UPDATE hrm_appr_reviews SET status='completed', completed_at=?, updated_at=? WHERE id=?",
                         (now, now, r["id"]))
        else:
            _withdraw(conn, dict(r), user, reason)
        out.append(f"review {r['id']}: {r['status']} -> {'completed' if r['status'] == 'shared' else 'cancelled'}")
    return out


def exit_pips(conn, emp_id, lwd, user, reason):
    """A leaver's open improvement plans end as cancelled. -> what was closed."""
    out, now = [], utcnow()
    for p in conn.execute("SELECT id, status FROM hrm_pips WHERE employee_id=? AND status IN ('draft','active') "
                          "ORDER BY id", (emp_id,)).fetchall():
        conn.execute("UPDATE hrm_pips SET status='cancelled', outcome_note=COALESCE(outcome_note, ?), closed_by=?, "
                     "closed_at=?, updated_at=? WHERE id=?", (reason, (user or {}).get("id"), now, now, p["id"]))
        out.append(f"improvement plan {p['id']}: {p['status']} -> cancelled")
    return out


def skip_self(rid, form, user):
    """HR closes the self-review step for the employee (absent, no access) and sends the review
    to the manager; recorded in the engine log with HR's note."""
    note = _txt(form.get("reason"), 1000)
    conn = get_db()
    outbox, title = [], None
    try:
        rv, err = _hr_manage(conn, rid, user)
        if err:
            return False, err
        if rv["status"] != "self_review" or not rv.get("wf_instance_id"):
            return False, "hrm.perf.err.locked"
        if not note:
            return False, "hrm.perf.err.reason"
        t = conn.execute("SELECT id FROM hrm_wf_tasks WHERE instance_id=? AND step_key='self_review' AND status='open'",
                         (rv["wf_instance_id"],)).fetchone()
        inst = wf._load(conn, rv["wf_instance_id"])
        now = utcnow()
        if not t or inst["status"] != "open" or not (conn.execute(
                "UPDATE hrm_wf_tasks SET status='done', decision='approve', reason=?, acted_by=?, acted_at=? "
                "WHERE id=? AND status='open'", (note, user["id"], now, t["id"])).rowcount or 0):
            conn.rollback()
            return False, "hrm.perf.err.locked"
        defn, ctx = json.loads(inst["definition_json"]), json.loads(inst["context_json"] or "{}")
        title = defn["title"]
        wf._log(conn, inst["id"], "skip_self (hr)", user["username"], "self_review", None, note, t["id"])
        wf._enter(conn, inst, defn, ctx, "manager_review", user["username"], "self_review", outbox, wf._settings())
        conn.execute("UPDATE hrm_appr_reviews SET status='manager_review', updated_at=? WHERE id=?", (now, rid))
        cy = conn.execute("SELECT self_due, manager_due FROM hrm_appr_cycles WHERE id=?", (rv["cycle_id"],)).fetchone()
        _apply_due(conn, inst["id"], dict(cy))
        S.audit(conn, user, "hrm_perf_skip_self", f"review {rid}: {note[:200]}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    wf._flush(outbox, rv["wf_instance_id"], title)
    return True, rid


def inbox_visible(user, tasks):
    """Drop role-assigned appraisal tasks on reviews outside the user's department scope (the engine
    routes calibration / sign-off by role only)."""
    if not any(t.get("process_key") == PROCESS and not t.get("assignee_user_id") for t in tasks):
        return tasks
    conn = get_db()
    try:
        return [t for t in tasks if t.get("process_key") != PROCESS or t.get("assignee_user_id")
                or hr_scope(conn, user, t.get("subject_id"))]
    finally:
        conn.close()


def acknowledge(rid, form, user):
    """The employee acknowledges (not agrees: the appeal stays open), or HR / the manager records a
    refusal to sign with a named witness who is neither the worker nor the recorder."""
    kind = form.get("kind") if form.get("kind") in ACK_KINDS else "acknowledged"
    comment = _txt(form.get("comment"), 2000)
    conn = get_db()
    try:
        rv, level = _load_for(conn, rid, user)
        if not rv:
            return False, "hrm.perf.err.not_found"
        if rv["status"] != "shared" or rv.get("ack_kind"):
            return False, "hrm.perf.err.not_shared"
        witness = None
        if kind == "acknowledged":
            if level != "self":
                return False, "hrm.perf.err.forbidden"
        else:
            if not (level == "manager" or (level == "hr" and can(user, PM))):
                return False, "hrm.perf.err.forbidden"
            if len(comment or "") < MIN_REFUSAL_CHARS:
                return False, "hrm.perf.err.refusal_account"
            witness = _int(form.get("witness_employee_id"))
            if not witness or not _emp(conn, witness):
                return False, "hrm.perf.err.witness"
            if witness in (rv["employee_id"], my_emp(conn, user)):
                return False, "hrm.perf.err.witness_self"
        now = utcnow()
        conn.execute("UPDATE hrm_appr_reviews SET ack_kind=?, ack_comment=?, ack_witness_employee_id=?, "
                     "ack_recorded_by=?, ack_at=?, status='completed', completed_at=?, updated_at=? WHERE id=?",
                     (kind, comment, witness, user["id"], now, now, now, rid))
        S.audit(conn, user, "hrm_perf_ack", f"review {rid}: {kind}")
        conn.commit()
        return True, rid
    finally:
        conn.close()


def appeal_days():
    """hrm_settings perf.appeal_days: days after the acknowledgement an appeal may be raised; None = not set."""
    return _int(S.setting("perf.appeal_days"), 1, 365)


def appeal_window(rv):
    """None when the employee may appeal now, else the reason key. With no number of days set by HR the old rule
    stays: only while the cycle is open."""
    if rv["status"] != "completed" or not rv.get("ack_kind") or rv.get("appeal_status"):
        return "hrm.perf.err.no_appeal"
    n = appeal_days()
    if n is None:
        return None if rv["cycle_status"] == "open" else "hrm.perf.err.cycle_closed"
    from app.timefmt import local
    last = date.fromisoformat(local(rv["ack_at"], 10, clt=False)) + timedelta(days=n)
    return None if S.today() <= last else "hrm.perf.err.appeal_late"


def appeal(rid, form, user):
    grounds = _txt(form.get("grounds"), 4000)
    conn = get_db()
    try:
        rv, level = _load_for(conn, rid, user)
        if not rv:
            return False, "hrm.perf.err.not_found"
        if level != "self":
            return False, "hrm.perf.err.forbidden"
        # HR package order: acknowledged (or refusal recorded) -> appealed -> completed
        shut = appeal_window(rv)
        if shut:
            return False, shut
        if not grounds:
            return False, "hrm.perf.err.grounds"
        now = utcnow()
        conn.execute("UPDATE hrm_appr_reviews SET appeal_status='raised', appeal_grounds=?, appeal_at=?, "
                     "status='appealed', updated_at=? WHERE id=?", (grounds, now, now, rid))
        S.audit(conn, user, "hrm_perf_appeal", f"review {rid}")
        rv["status"] = "appealed"
        for u in _users_with(conn, (PA, PX)):
            if u["id"] != user["id"] and may_decide(conn, u, rv):      # ring only who can act on it
                S.bell(conn, "Appraisal appeal", f"{rv['employee_code']} appealed their review",
                       f"/hr/perf/appraisals/{rid}", ext_key=f"hrm:perf:appeal:{rid}:{u['username']}",
                       target_user=u["username"])
        conn.commit()
        return True, rid
    finally:
        conn.close()


def appeal_decide(rid, form, user):
    outcome = _txt(form.get("outcome"), 2000)
    conn = get_db()
    try:
        rv, level = _load_for(conn, rid, user)
        if not rv:
            return False, "hrm.perf.err.not_found"
        if level not in ("hr", "appeal") or not (can(user, PA) or hears_appeal(conn, user, rv)):
            return False, "hrm.perf.err.forbidden"
        if rv["status"] != "appealed":
            return False, "hrm.perf.err.no_appeal"
        if user["id"] in (rv.get("manager_user_id"), rv.get("signed_by")):
            return False, "hrm.perf.err.sod_appeal"
        if not outcome:
            return False, "hrm.perf.err.outcome"
        fr = rv["final_rating"]
        if str(form.get("final_rating") or "").strip():
            fr = _int(form.get("final_rating"), 1, rv["scale_max"])
            if fr is None:
                return False, "hrm.perf.err.final_rating"
        now = utcnow()
        conn.execute("UPDATE hrm_appr_reviews SET appeal_status='decided', appeal_outcome=?, appeal_decided_by=?, "
                     "appeal_decided_at=?, final_rating=?, status='completed', completed_at=COALESCE(completed_at, ?), "
                     "updated_at=? WHERE id=?", (outcome, user["id"], now, fr, now, now, rid))
        S.audit(conn, user, "hrm_perf_appeal_decide", f"review {rid}: rating {rv['final_rating']} -> {fr}")
        _bell_user(conn, rv["emp_user_id"], "Appeal decided", "Your appraisal appeal was decided",
                   f"/hr/me/appraisal/{rid}", f"hrm:perf:appeal_done:{rid}")
        conn.commit()
        return True, rid
    finally:
        conn.close()


def may_decide(conn, user, rv):
    """Who may decide this open appeal (the same rules as appeal_decide)."""
    return (rv["status"] == "appealed" and user["id"] not in (rv.get("manager_user_id"), rv.get("signed_by"))
            and review_access(conn, user, rv) in ("hr", "appeal") and (can(user, PA) or hears_appeal(conn, user, rv)))


def _users_with(conn, perm):
    out = []
    for r in conn.execute("SELECT * FROM users WHERE is_active=1"):
        u = dict(r)
        try:
            if user_has_permission(u, perm):
                out.append(u)
        except Exception:
            continue
    return out


# ---- engine hooks ----------------------------------------------------------------------
def _pre_hook(conn, inst, task, decision, user):
    """Evidence gates of each step (inside act(), before the transition)."""
    if decision != "approve":
        return None
    ctx = json.loads(inst["context_json"] or "{}")
    rid = ctx.get("review_id")
    r = conn.execute("SELECT r.*, t.goals_weight FROM hrm_appr_reviews r JOIN hrm_appr_cycles c ON c.id=r.cycle_id "
                     "LEFT JOIN hrm_appr_templates t ON t.id=c.template_id WHERE r.id=?", (rid,)).fetchone()
    if not r:
        return "hrm.perf.err.not_found"
    goals = [dict(g) for g in conn.execute("SELECT * FROM hrm_appr_goals WHERE review_id=?", (rid,))]
    scores = [dict(s) for s in conn.execute("SELECT * FROM hrm_appr_scores WHERE review_id=?", (rid,))]
    step = task["step_key"]
    mgr_uid = wf._manager_of(conn, r["employee_id"])
    if step == "manager_review" and user["id"] == _employee_user(conn, r["employee_id"]):
        return "hrm.perf.err.sod_self"       # a task step: the engine's requester/subject block does not apply
    if step in ("self_review", "manager_review"):
        key = "self_rating" if step == "self_review" else "manager_rating"
        if any(x[key] is None for x in goals + scores) or not (goals or scores):
            return "hrm.perf.err.incomplete"
        if step == "manager_review" and goals and \
                sum((_dec(g["weight"]) or Decimal("0")) for g in goals) != HUNDRED:
            return "hrm.perf.err.goal_weights"
    elif step == "calibration":
        if r["final_rating"] is None or not (r["calibration_note"] or "").strip():
            return "hrm.perf.err.calibration_note"
        if user["id"] in (mgr_uid, r["manager_user_id"]):
            return "hrm.perf.err.sod_manager"
    elif step == "hr_signoff":
        if user["id"] == r["calibrated_by"]:
            return "hrm.perf.err.sod_calibrator"
        if user["id"] in (mgr_uid, r["manager_user_id"]):
            return "hrm.perf.err.sod_manager"
        from app.hrm.payroll.signing import sign_task
        if sign_task(conn, task, decision, user, f"appraisal:{rid}:{r['final_rating']}:{r['score']}"):
            return "hrm.perf.err.signature_required"
    return None


def _post_hook(conn, inst, ctx, step_key, decision, user, data):
    """Keep the review's status in step with the instance; on sign-off share it and file the training needs."""
    rid = ctx.get("review_id")
    now = utcnow()
    if inst["status"] == "completed":
        r = conn.execute("SELECT * FROM hrm_appr_reviews WHERE id=?", (rid,)).fetchone()
        conn.execute("UPDATE hrm_appr_reviews SET status='shared', signed_by=?, signed_at=?, shared_at=?, updated_at=? "
                     "WHERE id=?", (user["id"], now, now, now, rid))
        if r:
            _file_needs(conn, dict(r), user)
            _bell_user(conn, _employee_user(conn, r["employee_id"]), "Your appraisal is ready",
                       "Read your appraisal and acknowledge it", f"/hr/me/appraisal/{rid}", f"hrm:perf:shared:{rid}")
        return None
    status = STEP_STATUS.get(inst["current_step"])
    if status:
        extra = ""
        if decision == "reject" and inst["current_step"] == "manager_review":
            extra = ", final_rating=NULL, calibrated_by=NULL, calibrated_at=NULL"    # recalibrate after the rework
        conn.execute(f"UPDATE hrm_appr_reviews SET status=?{extra}, updated_at=? WHERE id=?", (status, now, rid))
        if step_key == "self_review":
            conn.execute("UPDATE hrm_appr_reviews SET self_submitted_at=? WHERE id=?", (now, rid))
        if step_key == "manager_review" and decision == "approve":
            conn.execute("UPDATE hrm_appr_reviews SET manager_submitted_at=? WHERE id=?", (now, rid))
        cy = conn.execute("SELECT c.self_due, c.manager_due FROM hrm_appr_cycles c JOIN hrm_appr_reviews r "
                          "ON r.cycle_id=c.id WHERE r.id=?", (rid,)).fetchone()
        if cy:
            _apply_due(conn, inst["id"], dict(cy))
    return None


def _file_needs(conn, r, user):
    """Training needs named in the manager's assessment become open needs for the training team."""
    # errors must propagate: on PostgreSQL a swallowed one has already rolled back the whole sign-off
    # (shared connection), so it must propagate. init_db always creates hrm_training_needs.
    now = utcnow()
    for cid in [int(x) for x in (r.get("needs_course_ids") or "").split(",") if x.strip().isdigit()]:
        if not conn.execute("SELECT id FROM hrm_training_needs WHERE review_id=? AND course_id=?",
                            (r["id"], cid)).fetchone():
            conn.execute("INSERT INTO hrm_training_needs (employee_id, course_id, source, review_id, status, "
                         "created_by, created_at) VALUES (?,?,'appraisal',?,'open',?,?)",
                         (r["employee_id"], cid, r["id"], user["username"], now))
    if (r.get("training_needs") or "").strip() and not conn.execute(
            "SELECT id FROM hrm_training_needs WHERE review_id=? AND course_id IS NULL", (r["id"],)).fetchone():
        conn.execute("INSERT INTO hrm_training_needs (employee_id, title, source, review_id, status, created_by, "
                     "created_at) VALUES (?,?,'appraisal',?,'open',?,?)",
                     (r["employee_id"], r["training_needs"][:500], r["id"], user["username"], now))


wf.PRE_HOOKS[PROCESS] = _pre_hook
wf.HOOKS[PROCESS] = _post_hook


# ---- PIPs -------------------------------------------------------------------------------
def pip_access(conn, user, p):
    if not p:
        return None
    me = my_emp(conn, user)
    if me and me == p["employee_id"]:
        return "self" if p["status"] in ("active", "closed") else None    # a draft / cancelled plan is not theirs yet
    if is_manager_of(conn, user, p["employee_id"]):
        return "manager"
    if hr_scope(conn, user, p["employee_id"]):
        return "hr"
    return None


def get_pip(conn, pid):
    r = conn.execute("SELECT p.*, e.employee_code, e.employee_name, e.user_id AS emp_user_id FROM hrm_pips p "
                     "JOIN prob_employees e ON e.id=p.employee_id WHERE p.id=?", (pid,)).fetchone()
    if not r:
        return None
    p = dict(r)
    p["checkins"] = [dict(c) for c in conn.execute(
        "SELECT c.*, u.full_name, u.username FROM hrm_pip_checkins c LEFT JOIN users u ON u.id=c.by_user "
        "WHERE c.pip_id=? ORDER BY c.on_date DESC, c.id DESC", (pid,))]
    return p


def pips_list(user, f):
    conn = get_db()
    try:
        me = my_emp(conn, user)
        where, args = ["1=1"], []
        if can(user, PV):
            sql, params = S.dept_scope_sql(user, "e")
            where.append(f"({sql} OR e.manager_employee_id=? OR e.id=?)")
            args += params + [me or -1, me or -1]
        else:
            where.append("(e.manager_employee_id=? OR e.id=?)")
            args += [me or -1, me or -1]
        if f.get("status") in PIP_STATUSES:
            where.append("p.status=?")
            args.append(f["status"])
        return [dict(r) for r in conn.execute(
            "SELECT p.*, e.employee_code, e.employee_name, (SELECT MAX(on_date) FROM hrm_pip_checkins c "
            "WHERE c.pip_id=p.id) AS last_checkin FROM hrm_pips p JOIN prob_employees e ON e.id=p.employee_id WHERE "
            + " AND ".join(where) + " ORDER BY p.id DESC LIMIT 500", args)]
    finally:
        conn.close()


def pip_create(form, user):
    emp_id = _int(form.get("employee_id"))
    sd, ed = _iso(form.get("start_date")), _iso(form.get("end_date"))
    if not sd or not ed:
        return False, "hrm.perf.err.date"
    if ed <= sd:
        return False, "hrm.perf.err.period"
    reason, obj = _txt(form.get("reason"), 2000), _txt(form.get("objectives"), 4000)
    if not reason or not obj:
        return False, "hrm.perf.err.pip_fields"
    conn = get_db()
    try:
        e = emp_id and _emp(conn, emp_id)
        if not e:
            return False, "hrm.perf.err.not_found"
        if my_emp(conn, user) == emp_id:
            return False, "hrm.perf.err.forbidden"
        if not conn.execute(f"SELECT 1 FROM prob_employees e WHERE e.id=? AND {S.ACTIVE_SQL}", (emp_id,)).fetchone():
            return False, "hrm.perf.err.not_active"
        if not (is_manager_of(conn, user, emp_id) or (can(user, PM) and hr_scope(conn, user, emp_id))):
            return False, "hrm.perf.err.forbidden"
        if conn.execute("SELECT id FROM hrm_pips WHERE employee_id=? AND status IN ('draft','active')",
                        (emp_id,)).fetchone():
            return False, "hrm.perf.err.pip_open"
        rid = _int(form.get("review_id"))
        if rid and not conn.execute("SELECT id FROM hrm_appr_reviews WHERE id=? AND employee_id=?",
                                    (rid, emp_id)).fetchone():
            rid = None
        now = utcnow()
        pid = conn.execute("INSERT INTO hrm_pips (ref, employee_id, review_id, start_date, end_date, reason, objectives, "
                           "support, status, created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,'draft',?,?,?)",
                           (_ref(conn, "hrm_pips", "PIP"), emp_id, rid, sd, ed, reason, obj,
                            _txt(form.get("support"), 2000), user["id"], now, now)).lastrowid
        S.audit(conn, user, "hrm_perf_pip_create", f"pip {pid} for employee {emp_id}")
        for u in _users_with(conn, PM):
            if u["id"] != user["id"] and hr_scope(conn, u, emp_id):
                S.bell(conn, "PIP to activate", f"A performance improvement plan for {e['employee_code']} needs HR",
                       f"/hr/perf/pips/{pid}", ext_key=f"hrm:perf:pip:{pid}:{u['username']}",
                       target_user=u["username"])
        conn.commit()
        return True, pid
    finally:
        conn.close()


def pip_action(pid, action, form, user):
    """activate (HR, not the author, not the employee) / checkin / ack (employee) / close / cancel."""
    conn = get_db()
    try:
        p = get_pip(conn, pid)
        level = pip_access(conn, user, p)
        if not p or not level:
            return False, "hrm.perf.err.not_found"
        hr = level == "hr" and can(user, PM)
        now = utcnow()
        if action == "activate":
            if p["status"] != "draft" or not hr:
                return False, "hrm.perf.err.forbidden"
            if user["id"] == p["created_by"]:
                return False, "hrm.perf.err.sod_pip"
            conn.execute("UPDATE hrm_pips SET status='active', activated_by=?, activated_at=?, updated_at=? WHERE id=?",
                         (user["id"], now, now, pid))
            _bell_user(conn, p["emp_user_id"], "Performance improvement plan",
                       "A performance improvement plan was opened for you", "/hr/me/reviews", f"hrm:perf:pipon:{pid}")
        elif action == "checkin":
            if p["status"] != "active" or level not in ("manager", "hr") or (level == "hr" and not hr):
                return False, "hrm.perf.err.forbidden"
            prog, note, d = form.get("progress"), _txt(form.get("note"), 2000), _iso(form.get("on_date")) or \
                S.today().isoformat()
            if prog not in PIP_PROGRESS or not note:
                return False, "hrm.perf.err.checkin"
            conn.execute("INSERT INTO hrm_pip_checkins (pip_id, on_date, progress, note, by_user, created_at) "
                         "VALUES (?,?,?,?,?,?)", (pid, d, prog, note, user["id"], now))
        elif action == "ack":
            if level != "self" or p["status"] != "active" or p["employee_ack_at"]:
                return False, "hrm.perf.err.forbidden"
            conn.execute("UPDATE hrm_pips SET employee_ack_at=?, updated_at=? WHERE id=?", (now, now, pid))
        elif action == "close":
            if p["status"] != "active" or level not in ("manager", "hr") or (level == "hr" and not hr):
                return False, "hrm.perf.err.forbidden"
            out, note = form.get("outcome"), _txt(form.get("outcome_note"), 2000)
            if out not in PIP_OUTCOMES or not note:
                return False, "hrm.perf.err.outcome"
            if out == "extended":
                ne = _iso(form.get("new_end_date"))
                if not ne or ne <= p["end_date"]:
                    return False, "hrm.perf.err.period"
                conn.execute("UPDATE hrm_pips SET end_date=?, updated_at=? WHERE id=?", (ne, now, pid))
                conn.execute("INSERT INTO hrm_pip_checkins (pip_id, on_date, progress, note, by_user, created_at) "
                             "VALUES (?,?,'at_risk',?,?,?)", (pid, S.today().isoformat(), note, user["id"], now))
            else:
                conn.execute("UPDATE hrm_pips SET status='closed', outcome=?, outcome_note=?, closed_by=?, closed_at=?, "
                             "updated_at=? WHERE id=?", (out, note, user["id"], now, now, pid))
                _bell_user(conn, p["emp_user_id"], "Performance improvement plan closed",
                           "Your performance improvement plan was closed", "/hr/me/reviews", f"hrm:perf:pipoff:{pid}")
                if out == "failed":           # somebody in HR decides what follows; the closer already knows
                    for u in _users_with(conn, (PM, PA)):
                        if u["id"] not in (user["id"], p["emp_user_id"]) and hr_scope(conn, u, p["employee_id"]):
                            S.bell(conn, "Improvement plan failed", f"{p['ref']} closed as failed: decide the next step",
                                   f"/hr/perf/pips/{pid}", ext_key=f"hrm:perf:pipfail:{pid}:{u['username']}",
                                   target_user=u["username"])
        elif action == "cancel":
            if p["status"] not in ("draft", "active") or not hr:
                return False, "hrm.perf.err.forbidden"
            conn.execute("UPDATE hrm_pips SET status='cancelled', closed_by=?, closed_at=?, updated_at=? WHERE id=?",
                         (user["id"], now, now, pid))
        else:
            return False, "hrm.perf.err.forbidden"
        S.audit(conn, user, "hrm_perf_pip_" + action, f"pip {pid}")
        conn.commit()
        return True, pid
    finally:
        conn.close()


def my_pips(user):
    conn = get_db()
    try:
        me = my_emp(conn, user)
        if not me:
            return []
        return [dict(r) for r in conn.execute("SELECT * FROM hrm_pips WHERE employee_id=? AND status IN "
                                              "('active','closed') ORDER BY id DESC", (me,))]
    finally:
        conn.close()


# ---- lifecycle -------------------------------------------------------------------------
LC_DUE = {"probation": 30, "contract": 60, "appraisal": 14}     # HR package lifecycle rule lead days


def lifecycle_list(user, f, limit=300):
    """HR (hrm_perf_view, department scope): each employee's milestones, filterable by what is due."""
    today = S.today()
    conn = get_db()
    try:
        sql, params = S.dept_scope_sql(user, "e")
        where, args = [sql, "COALESCE(e.is_deleted,0)=0", S.ACTIVE_SQL], list(params)
        q = (f.get("q") or "").strip().lower()
        if q:
            where.append("(LOWER(e.employee_name) LIKE ? OR LOWER(e.employee_code) LIKE ?)")
            args += [f"%{q}%", f"%{q}%"]
        if _int(f.get("dept")):
            where.append("e.dept_id=?")
            args.append(_int(f["dept"]))
        due = f.get("due")
        if due == "probation":
            where.append("e.probation_end_date IS NOT NULL AND e.probation_end_date BETWEEN ? AND ?")
            args += [today.isoformat(), (today + timedelta(days=LC_DUE["probation"])).isoformat()]
        elif due == "contract":
            where.append("EXISTS (SELECT 1 FROM hrm_contracts k WHERE k.employee_id=e.id AND k.status='active' "
                         "AND k.end_date BETWEEN ? AND ?)")
            args += [today.isoformat(), (today + timedelta(days=LC_DUE["contract"])).isoformat()]
        elif due == "appraisal":
            where.append("EXISTS (SELECT 1 FROM hrm_appr_reviews r JOIN hrm_appr_cycles c ON c.id=r.cycle_id "
                         "WHERE r.employee_id=e.id AND r.status IN ('self_review','manager_review') AND "
                         "c.manager_due BETWEEN ? AND ?)")
            args += [today.isoformat(), (today + timedelta(days=LC_DUE["appraisal"])).isoformat()]
        rows = [dict(r) for r in conn.execute(
            "SELECT e.id, e.employee_code, e.employee_name, e.department, COALESCE(e.hire_date, e.joining_date) AS hired, "
            "e.probation_end_date, e.employment_status, "
            "(SELECT k.end_date FROM hrm_contracts k WHERE k.employee_id=e.id AND k.status='active' ORDER BY k.seq DESC "
            " LIMIT 1) AS contract_end, "
            "(SELECT r.final_rating FROM hrm_appr_reviews r WHERE r.employee_id=e.id AND r.status IN "
            " ('shared','appealed','completed') ORDER BY r.id DESC LIMIT 1) AS last_rating, "
            "(SELECT COUNT(*) FROM hrm_pips p WHERE p.employee_id=e.id AND p.status='active') AS open_pips "
            "FROM prob_employees e WHERE " + " AND ".join(where) + " ORDER BY e.employee_code LIMIT ?",
            args + [limit])]
        return rows
    finally:
        conn.close()


# Lifecycle milestone cases (HR package lifecycle scan): one case per employee, type and milestone
# date inside the lead window, the owners belled once, escalated once past the date, decision recorded.
LC_DECISIONS = {"contract": ("renew", "not_renew", "extend")}


def lc_sweep():
    """Daily (platform scheduler). Returns {"opened": n, "escalated": n}. Idempotent."""
    today = S.today()
    out = {"opened": 0, "escalated": 0}
    conn = get_db()
    try:
        found = [("probation", r["id"], r["d"], None) for r in conn.execute(
            f"SELECT e.id, e.probation_end_date AS d FROM prob_employees e WHERE {S.ACTIVE_SQL} AND "
            "COALESCE(e.is_deleted,0)=0 AND e.probation_end_date BETWEEN ? AND ? AND NOT EXISTS (SELECT 1 FROM "
            "prob_cases pc WHERE pc.employee_id=e.id AND pc.status IN ('approved','rejected') AND "
            "pc.probation_end_date=e.probation_end_date)",        # decided early: nothing is due
            (today.isoformat(), (today + timedelta(days=LC_DUE["probation"])).isoformat()))]
        try:
            found += [("contract", r["employee_id"], r["end_date"], r["id"]) for r in conn.execute(
                "SELECT id, employee_id, end_date FROM hrm_contracts WHERE status='active' AND end_date BETWEEN ? AND ?",
                (today.isoformat(), (today + timedelta(days=LC_DUE["contract"])).isoformat()))]
        except Exception:
            conn.rollback()
        now = utcnow()
        for kind, emp_id, d, k_id in found:
            if conn.execute("SELECT id FROM hrm_lc_cases WHERE employee_id=? AND case_type=? AND milestone_date=?",
                            (emp_id, kind, d)).fetchone():
                continue
            cid = conn.execute("INSERT INTO hrm_lc_cases (ref, case_type, employee_id, milestone_date, contract_id, "
                               "status, created_at, updated_at) VALUES (?,?,?,?,?,'open',?,?)",
                               (_ref(conn, "hrm_lc_cases", "LC"), kind, emp_id, d, k_id, now, now)).lastrowid
            out["opened"] += 1
            e = _emp(conn, emp_id) or {}
            msg = f"{e.get('employee_code', '')} · {kind} · {d}"
            mgr_uid = wf._manager_of(conn, emp_id)
            _bell_user(conn, mgr_uid, "Lifecycle decision due", msg,       # the manager's own pages: the console is HR's
                       "/hr/probation/mine" if kind == "probation" else "/hr/team", f"hrm:perf:lc:{cid}")
            for u in _users_with(conn, PM):
                if u["id"] != mgr_uid and hr_scope(conn, u, emp_id):
                    _bell_user(conn, u["id"], "Lifecycle decision due", msg, "/hr/perf/lifecycle", f"hrm:perf:lc:{cid}")
        for r in conn.execute("SELECT c.id, c.employee_id, c.case_type, c.milestone_date, e.employee_code FROM "
                              "hrm_lc_cases c JOIN prob_employees e ON e.id=c.employee_id WHERE c.status='open' AND "
                              "c.milestone_date<?", (today.isoformat(),)).fetchall():
            conn.execute("UPDATE hrm_lc_cases SET status='escalated', escalated_at=?, updated_at=? WHERE id=?",
                         (now, now, r["id"]))
            out["escalated"] += 1
            for u in _users_with(conn, PA):
                if hr_scope(conn, u, r["employee_id"]):
                    _bell_user(conn, u["id"], "Lifecycle decision overdue",
                               f"{r['employee_code']} · {r['case_type']} · {r['milestone_date']}", "/hr/perf/lifecycle",
                               f"hrm:perf:lcx:{r['id']}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return out


def lc_cases(user, open_only=True):
    conn = get_db()
    try:
        sql, params = S.dept_scope_sql(user, "e")
        return [dict(r) for r in conn.execute(
            "SELECT c.*, e.employee_code, e.employee_name, e.department, u.full_name AS decided_name, (SELECT MAX(pc.id) "
            "FROM prob_cases pc WHERE pc.employee_id=c.employee_id AND COALESCE(pc.is_deleted,0)=0 AND "
            "pc.status<>'cancelled') AS prob_case_id FROM hrm_lc_cases c "
            "JOIN prob_employees e ON e.id=c.employee_id LEFT JOIN users u ON u.id=c.decided_by WHERE " + sql
            + (" AND c.status IN ('open','escalated')" if open_only else "")
            + " ORDER BY c.milestone_date, c.id LIMIT 300", params)]
    finally:
        conn.close()


def lc_decide(case_id, form, user):
    """HR (hrm_perf_manage, in scope, never about themself) records the milestone decision. The
    contract itself is renewed or ended on the employee's contracts tab (lane A). A probation milestone
    is only shown here: the probation case decides it (app/probation/services._follow)."""
    conn = get_db()
    try:
        c = conn.execute("SELECT * FROM hrm_lc_cases WHERE id=?", (case_id,)).fetchone()
        if not c or not can(user, PM) or not hr_scope(conn, user, c["employee_id"]):
            return False, "hrm.perf.err.not_found"
        if my_emp(conn, user) == c["employee_id"]:
            return False, "hrm.perf.err.forbidden"
        if c["status"] not in ("open", "escalated"):
            return False, "hrm.perf.err.locked"
        if c["case_type"] == "probation":       # decided once, on the /hr/probation case; that closes this one
            return False, "hrm.perf.err.probation_case"
        dec = form.get("decision")
        if dec not in LC_DECISIONS.get(c["case_type"], ()):
            return False, "hrm.perf.err.decision"
        note = _txt(form.get("note"), 1000)
        if dec in ("terminate", "not_renew") and not note:
            return False, "hrm.perf.err.reason"
        now = utcnow()
        conn.execute("UPDATE hrm_lc_cases SET status='decided', decision=?, note=?, decided_by=?, decided_at=?, "
                     "updated_at=? WHERE id=?", (dec, note, user["id"], now, now, case_id))
        S.audit(conn, user, "hrm_perf_lc_decide", f"case {case_id}: {c['case_type']} {dec}")
        conn.commit()
        return True, case_id
    finally:
        conn.close()


def lifecycle_access(conn, user, emp_id):
    return "hr" if hr_scope(conn, user, emp_id) else ("manager" if is_manager_of(conn, user, emp_id) else None)


def timeline(user, emp_id):
    """(employee, events) — every dated milestone of one employee, oldest first. Pay amounts
    of job changes appear only with hrm_pay_amounts_view."""
    lang = _lang(user)
    conn = get_db()
    try:
        e = _emp(conn, emp_id)
        lvl = e and lifecycle_access(conn, user, emp_id)
        if not lvl:
            return None, []
        from app.probation.services import can_view_case

        def sees(*perms):                    # a link only where its page opens for this reader
            return lvl == "manager" or can(user, perms)
        amounts = can(user, "hrm_pay_amounts_view")
        ev = []

        def add(d, kind, detail="", url=None, status=None):
            if d:
                ev.append({"date": str(d)[:10], "kind": kind, "detail": detail or "", "url": url, "status": status})

        add(e.get("hire_date") or e.get("joining_date"), "joined")

        def rows(sql, *a):
            try:
                return [dict(r) for r in conn.execute(sql, a)]
            except Exception:
                conn.rollback()
                return []

        for r in rows("SELECT kind, effective_date, ref FROM hrm_employee_events WHERE employee_id=? ORDER BY id", emp_id):
            add(r["effective_date"], "event_" + r["kind"], r["ref"] or "")
        for r in rows("SELECT id, employee_id, case_no, probation_start_date, probation_end_date, status, final_outcome, department, "
                      "section, direct_manager, section_head FROM prob_cases WHERE employee_id=? AND COALESCE(is_deleted,0)=0",
                      emp_id):
            url = f"/hr/probation/cases/{r['id']}" if can_view_case(user, dict(r, employee=e)) else None
            add(r["probation_start_date"], "probation_start", r["case_no"], url)
            add(r["probation_end_date"], "probation_end", r["case_no"], url, r["final_outcome"] or r["status"])
        for r in rows("SELECT id, ref, start_date, day90_date, outcome, status FROM hrm_onb_plans WHERE employee_id=?",
                      emp_id):
            add(r["start_date"], "onboarding", r["ref"], f"/hr/onboarding/plans/{r['id']}" if sees("hrm_onboard_view") else None,
                r["outcome"] or r["status"])
        for r in rows("SELECT contract_no, contract_type, start_date, end_date, status FROM hrm_contracts WHERE "
                      "employee_id=? ORDER BY seq", emp_id):
            add(r["start_date"], "contract_start", f"{r['contract_no'] or ''} {r['contract_type']}".strip(), None,
                r["status"])
            add(r["end_date"], "contract_end", r["contract_no"] or "", None, r["status"])
        for r in rows("SELECT id, kind, effective_date, status, change_pct FROM hrm_changes WHERE employee_id=?", emp_id):
            add(r["effective_date"], "change_" + r["kind"], (f"{r['change_pct']}%" if amounts and r["change_pct"] else ""),
                f"/hr/changes/{r['id']}" if sees("hrm_changes_view", "hrm_changes_manage", "hrm_changes_approve") else None,
                r["status"])
        for r in rows("SELECT r.id, r.status, r.final_rating, r.shared_at, r.created_at, c.name, c.scale_json, "
                      "c.period_to FROM hrm_appr_reviews r JOIN hrm_appr_cycles c ON c.id=r.cycle_id "
                      "WHERE r.employee_id=? AND r.status!='cancelled'", emp_id):
            lbl = rating_label(r, r["final_rating"], lang) if r["status"] in ("shared", "appealed", "completed") else None
            add(r["period_to"] or (r["created_at"] or "")[:10], "appraisal",
                f"{r['name']}" + (f" · {r['final_rating']} {lbl}" if lbl else ""), f"/hr/perf/appraisals/{r['id']}",
                r["status"])
        for r in rows("SELECT id, ref, start_date, status, outcome FROM hrm_pips WHERE employee_id=?", emp_id):
            add(r["start_date"], "pip", r["ref"], f"/hr/perf/pips/{r['id']}", r["outcome"] or r["status"])
        for r in rows("SELECT n.completed_at, c.title_en, c.code FROM hrm_enrolments n JOIN hrm_courses c ON "
                      "c.id=n.course_id WHERE n.employee_id=? AND n.status='completed'", emp_id):
            add((r["completed_at"] or "")[:10], "training", f"{r['code']} {r['title_en']}")
        for r in rows("SELECT id, kind, notice_date, lwd, status FROM hrm_exits WHERE employee_id=?", emp_id):
            add(r["lwd"] or r["notice_date"], "exit", r["kind"],
                f"/hr/exits/{r['id']}" if sees("hrm_exit_view", "hrm_exit_manage") else None, r["status"])
        ev.sort(key=lambda x: (x["date"], x["kind"]))
        return e, ev
    finally:
        conn.close()


# ---- overview, cross-surface ----------------------------------------------------------
def overview(user):
    conn = get_db()
    try:
        sql, params = S.dept_scope_sql(user, "e")
        by = {r["status"]: r["n"] for r in conn.execute(
            "SELECT r.status, COUNT(*) AS n FROM hrm_appr_reviews r JOIN prob_employees e ON e.id=r.employee_id "
            f"JOIN hrm_appr_cycles c ON c.id=r.cycle_id WHERE c.status='open' AND {sql} GROUP BY r.status", params)}
        overdue = conn.execute(
            "SELECT COUNT(*) AS n FROM hrm_wf_tasks t JOIN hrm_wf_instances i ON i.id=t.instance_id JOIN "
            f"prob_employees e ON e.id=i.subject_id WHERE i.process_key=? AND t.status='open' AND t.due_at < ? AND {sql}",
            [PROCESS, utcnow()] + params).fetchone()["n"]
        pips = conn.execute(f"SELECT COUNT(*) AS n FROM hrm_pips p JOIN prob_employees e ON e.id=p.employee_id "
                            f"WHERE p.status IN ('draft','active') AND {sql}", params).fetchone()["n"]
        open_cycles = [c for c in cycles(conn) if c["status"] in ("draft", "open")]
        return {"by": by, "overdue": overdue, "pips": pips, "cycles": open_cycles,
                "total": sum(by.values()), "done": by.get("completed", 0)}
    finally:
        conn.close()


def work_items(user):
    """/my-work rows (lane E perf): a review to acknowledge, a PIP to acknowledge or check in on,
    appeals to decide. Engine steps are already in the HR approvals list. Never raises."""
    out = []
    conn = get_db()
    try:
        me = my_emp(conn, user)
        if me:
            for r in conn.execute("SELECT r.id, c.name FROM hrm_appr_reviews r JOIN hrm_appr_cycles c ON c.id=r.cycle_id "
                                  "WHERE r.employee_id=? AND r.status='shared'", (me,)):
                out.append({"kind": "review_ack", "title": r["name"], "url": f"/hr/me/appraisal/{r['id']}"})
            for r in conn.execute("SELECT id, ref FROM hrm_pips WHERE employee_id=? AND status='active' AND "
                                  "employee_ack_at IS NULL", (me,)):
                out.append({"kind": "pip_ack", "title": r["ref"], "url": f"/hr/perf/pips/{r['id']}"})
            cut = (S.today() - timedelta(days=PIP_CHECKIN_DAYS)).isoformat()
            for r in conn.execute("SELECT p.id, p.ref, e.employee_name FROM hrm_pips p JOIN prob_employees e ON "
                                  "e.id=p.employee_id WHERE e.manager_employee_id=? AND p.status='active' AND "
                                  "COALESCE((SELECT MAX(on_date) FROM hrm_pip_checkins c WHERE c.pip_id=p.id), "
                                  "p.start_date) < ?", (me, cut)):
                out.append({"kind": "pip_checkin", "title": f"{r['ref']} · {r['employee_name']}",
                            "url": f"/hr/perf/pips/{r['id']}"})
        if can(user, (PA, PX)):
            sql, params = S.dept_scope_sql(user, "e")
            rows = [dict(r) for r in conn.execute("SELECT r.*, e.employee_name FROM hrm_appr_reviews r JOIN "
                                                  f"prob_employees e ON e.id=r.employee_id WHERE r.status='appealed' "
                                                  f"AND {sql} ORDER BY r.appeal_at LIMIT 50", params)]
            for r in [r for r in rows if may_decide(conn, user, r)][:10]:
                out.append({"kind": "appeal", "title": r["employee_name"], "url": f"/hr/perf/appraisals/{r['id']}"})
        if can(user, PM):
            sql, params = S.dept_scope_sql(user, "e")
            for r in conn.execute("SELECT c.ref, c.milestone_date, e.employee_name FROM hrm_lc_cases c JOIN "
                                  "prob_employees e ON e.id=c.employee_id WHERE c.status IN ('open','escalated') "
                                  f"AND {sql} ORDER BY c.milestone_date LIMIT 10", params):
                out.append({"kind": "lc_case", "title": f"{r['ref']} · {r['employee_name']}", "due": r["milestone_date"],
                            "url": "/hr/perf/lifecycle"})
            for r in conn.execute("SELECT p.id, p.ref, e.employee_name FROM hrm_pips p JOIN prob_employees e ON "
                                  f"e.id=p.employee_id WHERE p.status='draft' AND p.created_by!=? AND {sql} LIMIT 10",
                                  [user["id"]] + params):
                out.append({"kind": "pip_activate", "title": f"{r['ref']} · {r['employee_name']}",
                            "url": f"/hr/perf/pips/{r['id']}"})
    except Exception:
        conn.rollback()
    finally:
        conn.close()
    return out


def search_entities(user, q):
    out = []
    q = (q or "").strip().lower()
    if not q or not can(user, PV):
        return out
    conn = get_db()
    try:
        for r in conn.execute("SELECT id, ref, name, status FROM hrm_appr_cycles ORDER BY id DESC LIMIT 200"):
            if q in f"{r['ref']} {r['name']}".lower():
                out.append({"type": "appraisal cycle", "name": f"{r['ref']} · {r['name']}", "sub": r["status"],
                            "url": f"/hr/perf/cycles/{r['id']}"})
        sql, params = S.dept_scope_sql(user, "e")
        for r in conn.execute("SELECT p.id, p.ref, p.status, e.employee_code, e.employee_name FROM hrm_pips p JOIN "
                              f"prob_employees e ON e.id=p.employee_id WHERE {sql} ORDER BY p.id DESC LIMIT 300", params):
            if q in f"{r['ref']} {r['employee_code']} {r['employee_name']}".lower():
                out.append({"type": "PIP", "name": f"{r['ref']} · {r['employee_name']}", "sub": r["status"],
                            "url": f"/hr/perf/pips/{r['id']}"})
        like = f"%{q}%"
        for r in conn.execute("SELECT r.id, r.status, c.name, e.employee_code, e.employee_name FROM hrm_appr_reviews r "
                              "JOIN prob_employees e ON e.id=r.employee_id JOIN hrm_appr_cycles c ON c.id=r.cycle_id "
                              f"WHERE {sql} AND r.status!='cancelled' AND (LOWER(e.employee_code) LIKE ? OR "
                              "LOWER(e.employee_name) LIKE ? OR LOWER(c.name) LIKE ?) ORDER BY r.id DESC LIMIT 10",
                              params + [like, like, like]):
            out.append({"type": "appraisal", "name": f"{r['employee_code']} · {r['employee_name']} · {r['name']}",
                        "sub": r["status"], "url": f"/hr/perf/appraisals/{r['id']}"})
    except Exception:
        conn.rollback()
    finally:
        conn.close()
    return out[:20]


def export_csv(user, f):
    """Appraisal register (hrm_perf_view + hrm_data_export), audited. No pay data in it."""
    rows = reviews_list(user, f, limit=5000)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["cycle", "employee_code", "employee_name", "department", "status", "score", "final_rating",
                "final_label", "ack", "appeal"])
    for r in rows:
        w.writerow([_cell(v) for v in (r["cycle_name"], r["employee_code"], r["employee_name"], r["department"] or "",
                                       r["status"], r["score"] or "", r["final_rating"] or "", r["final_label"] or "",
                                       r["ack_kind"] or "", r["appeal_status"] or "")])
    conn = get_db()
    try:
        S.audit(conn, user, "hrm_data_export", f"perf appraisals csv: {len(rows)} rows")
        conn.commit()
    finally:
        conn.close()
    return buf.getvalue()


def nav_hidden(user):
    """'Team appraisals' is for a reporting-line manager (or HR performance); hide it otherwise."""
    if not can(user, "hrm_self") or can(user, PV):
        return ()
    conn = get_db()
    try:
        return () if wf.nav_facts(conn, user)["live_reports"] else ("hrm_team_appraisals",)
    except Exception:
        conn.rollback()
        return ("hrm_team_appraisals",)
    finally:
        conn.close()


def record_url(task):
    """The review page that owns a p7a_appraisal engine task (ratings, weights and the calibration
    note are entered there; the inbox cannot), else None. Engine tasks expose context_json."""
    if (task or {}).get("process_key") != PROCESS:
        return None
    try:
        rid = int(json.loads(task.get("context_json") or "{}").get("review_id") or 0)
    except (TypeError, ValueError):
        rid = 0
    return f"/hr/perf/appraisals/{rid}" if rid else "/hr/perf/appraisals"


def task_record_url(task_id):
    conn = get_db()
    try:
        r = conn.execute("SELECT i.process_key, i.context_json FROM hrm_wf_tasks t JOIN hrm_wf_instances i ON "
                         "i.id=t.instance_id WHERE t.id=?", (task_id,)).fetchone()
    finally:
        conn.close()
    return record_url(dict(r)) if r else None
