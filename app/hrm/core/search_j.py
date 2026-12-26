"""HR lane J — global-search entities for the lane J pages (/search). Each block has the same
gate as its page; a module whose tables are missing is skipped, never an error."""
from flask import url_for

from app.security import user_has_permission

from . import services as S


def _rows(conn, sql, args=()):
    try:
        return conn.execute(sql, args).fetchall()
    except Exception:
        conn.rollback()
        return []


def entities(conn, user, fuzzy):
    out = []
    if user_has_permission(user, ("hrm_core_view", "hrm_core_manage")):
        for r in _rows(conn, "SELECT p.id, d.name_en AS d, j.name_en AS j, d.name_ar AS d_ar, j.name_ar AS j_ar "
                             "FROM hrm_positions p LEFT JOIN hrm_departments d ON d.id=p.dept_id "
                             "LEFT JOIN hrm_jobs j ON j.id=p.job_id WHERE p.active=1 LIMIT 500"):
            if fuzzy(f"position {r['d'] or ''} {r['j'] or ''} {r['d_ar'] or ''} {r['j_ar'] or ''}"):
                out.append({"type": "position", "name": f"{r['j'] or '-'} · {r['d'] or '-'}", "sub": "HR position",
                            "url": url_for("hrm_core.positions", edit=r["id"]) if user_has_permission(user, "hrm_core_manage")
                            else url_for("hrm_core.positions")})
    if user_has_permission(user, "hrm_core_view"):
        sql, args = S.dept_scope_sql(user, "e")
        for r in _rows(conn, "SELECT l.ref, l.template_code, e.id AS emp_id, e.employee_code FROM hrm_letter_log l "
                             f"JOIN prob_employees e ON e.id=l.employee_id WHERE l.ref IS NOT NULL AND {sql} "
                             "ORDER BY l.id DESC LIMIT 500", args):
            if fuzzy(f"{r['ref']} {r['employee_code']} letter {r['template_code']}"):
                out.append({"type": "letter", "name": f"{r['ref']} · {r['employee_code']}", "sub": "HR letter",
                            "url": url_for("hrm_core.employee", emp_id=r["emp_id"])})
    if user_has_permission(user, "hrm_onboard_view"):
        sql, args = S.dept_scope_sql(user, "e")
        for r in _rows(conn, "SELECT h.id, h.items, h.status, e.employee_code, e.employee_name FROM hrm_it_handoffs h "
                             f"JOIN prob_employees e ON e.id=h.employee_id WHERE {sql} ORDER BY h.id DESC LIMIT 300", args):
            if fuzzy(f"it hand-off handoff {r['employee_code']} {r['employee_name']} {r['items']}"):
                out.append({"type": "it_handoff", "name": f"{r['employee_code']} · {r['employee_name']}",
                            "sub": f"IT hand-off ({r['status']})", "url": url_for("hrm_onboard.it_handoffs")})
    if user_has_permission(user, "hrm_recruit_manage"):
        for r in _rows(conn, "SELECT id, filename, status FROM hrm_cand_imports ORDER BY id DESC LIMIT 100"):
            if fuzzy(f"import {r['filename'] or ''}"):
                out.append({"type": "candidate_import", "name": r["filename"] or f"#{r['id']}",
                            "sub": f"Candidate import ({r['status']})",
                            "url": url_for("hrm_recruit.candidate_import_view", imp_id=r["id"])})
    if user_has_permission(user, ("hrm_self", "hrm_core_view")):
        for r in _rows(conn, "SELECT id, ref, title_en, title_ar FROM hrm_vacancies WHERE is_internal=1 "
                             "AND status IN ('open','published') ORDER BY id DESC LIMIT 100"):
            if fuzzy(f"careers internal vacancy {r['ref'] or ''} {r['title_en'] or ''} {r['title_ar'] or ''}"):
                out.append({"type": "vacancy", "name": r["title_en"] or r["ref"], "sub": "Internal vacancy",
                            "url": url_for("hrm_onboard.careers")})
    if user_has_permission(user, "hrm_recruit_view"):          # talent pools by name / code / category
        for r in _rows(conn, "SELECT id, code, name, category FROM hrm_pools WHERE active=1 ORDER BY name LIMIT 200"):
            if fuzzy(f"talent pool {r['name']} {r['code'] or ''} {r['category'] or ''}"):
                out.append({"type": "talent_pool", "name": r["name"], "sub": "Talent pool",
                            "url": url_for("hrm_recruit.pools", pool=r["id"])})
    from app.hrm.recruit.common import is_line_manager
    mgr = is_line_manager(conn, user)
    for words, ok, label, ep in (
            ("talent pools candidates call back مجموعات المواهب yetenek havuzu", user_has_permission(user, "hrm_recruit_view"),
             "Talent pools", "hrm_recruit.pools"),
            ("my team interviews technical مقابلات فريقي ekip mülakat", mgr, "My team's interviews",
             "hrm_recruit_team.team_interviews"),
            ("new team request hire job change طلب جديد للفريق توظيف ekip talebi", mgr, "New team request",
             "hrm_recruit_team.team_request_new")):
        if ok and fuzzy(words):
            out.append({"type": "module", "name": label, "sub": "HR", "url": url_for(ep)})
    # the pages themselves, by their name (English / Arabic / Turkish words people type)
    for words, perm, label, ep in (
            ("careers jobs internal vacancies وظائف داخلية kariyer", ("hrm_self", "hrm_core_view"), "Internal careers", "hrm_onboard.careers"),
            ("positions headcount establishment الوظائف المعتمدة kadro", ("hrm_core_view", "hrm_core_manage"), "Positions & headcount", "hrm_core.positions"),
            ("documents expiring expiry مستندات تنتهي belge", "hrm_core_view", "Documents expiring", "hrm_core.documents_expiring"),
            ("letters templates certificate خطابات شهادة mektup", "hrm_core_manage", "HR letters", "hrm_core.letter_templates"),
            ("it hand-offs handoff equipment تسليم ekipman", "hrm_onboard_view", "IT hand-offs", "hrm_onboard.it_handoffs")):
        if user_has_permission(user, perm) and fuzzy(words):
            out.append({"type": "module", "name": label, "sub": "HR", "url": url_for(ep)})
    # the nine USoft processes on /hr (only for someone who can open at least one of them)
    from app.hrm.flowmap import visible
    if visible(user) and fuzzy("process map processes workflow usoft flowchart خريطة العمليات süreç haritası"):
        out.append({"type": "module", "name": "HR process map", "sub": "HR", "url": url_for("hrm.hub") + "#map"})
    return out
