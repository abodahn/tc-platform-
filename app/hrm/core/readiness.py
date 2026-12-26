"""One page that says what still stops the HR system (/hr/readiness): every rule that is blocked or
empty until somebody confirms it, the roles nobody holds, and the gaps in the employee data. Each line
names who decides and links to the page that does it. Read-only; nothing here is stored."""
from app.db import get_db
from app.security import user_has_permission

from . import services as S

# (role, English name): a workflow step waits for ever when nobody holds one of these
ROLES = ("hr_manager", "hr_personnel_manager", "hr_personnel", "payroll_maker", "payroll_manager", "finance_payroll",
         "factory_manager", "ceo", "it_onboarding", "hr_recruiter")
# data gaps that stop pay, registration or an approval (the rest stays on the data-quality page)
DATA = ("under_age", "no_contract", "no_salary", "no_bank", "no_hire_date", "no_birth_date", "no_manager", "manager_exited",
        "no_national_id", "duplicate_national_id", "nid_birth", "no_probation")


def items(user, data=True, lang="en"):
    """[{group, key, n, who, endpoint, args, names}] — only what is still open."""
    out = []
    nm = f"COALESCE(NULLIF(name_{lang},''), name_en)" if lang in ("ar", "tr") else "name_en"

    def add(group, key, n, who, endpoint, names=(), **args):
        if n:
            out.append({"group": group, "key": key, "n": n, "who": who, "endpoint": endpoint, "args": args,
                        "names": [x for x in names if x][:12]})
    conn = get_db()
    try:
        st = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM hrm_settings").fetchall()}
        found = {}
        for r in conn.execute(
                "SELECT 'type' AS k, " + nm + " AS n FROM hrm_leave_types WHERE active=1 AND status='blocked' "
                "UNION ALL SELECT 'rule', COALESCE((SELECT " + nm + " FROM hrm_leave_types t WHERE t.code=leave_type), leave_type) "
                "FROM hrm_leave_rules WHERE status='blocked' "
                "UNION ALL SELECT 'day', holiday_date FROM hrm_holidays WHERE status='blocked' AND holiday_date>=? "
                "UNION ALL SELECT 'cal', name_en FROM hrm_calendars WHERE active=1 AND status='blocked' "
                "UNION ALL SELECT 'cat', " + nm + " FROM hrm_exp_categories WHERE active=1 AND limit_status='blocked' ORDER BY 1, 2",
                (f"{S.today().isoformat()[:4]}-01-01",)).fetchall():
            found.setdefault(r["k"], []).append(r["n"])
        from app.hrm.payroll import rules as PR
        pay = sorted(key for key, r in PR.in_force(conn, S.today().isoformat()).items() if r["status"] != "active")
        add("rules", "pay_rules", len(pay), "finance", "hrm_pay.rules", pay)
        types = found.get("type", [])
        add("rules", "leave_types", len(types), "legal", "hrm_time.leave_admin", types)
        lr = found.get("rule", [])
        add("rules", "leave_rules", len(lr), "legal", "hrm_time.leave_admin", sorted(set(lr)))
        hol = found.get("day", [])
        add("rules", "holidays", len(hol), "hr", "hrm_time.leave_admin", hol)
        cal = found.get("cal", [])
        add("rules", "calendar", len(cal), "hr", "hrm_time.leave_admin", cal)
        add("rules", "overtime", st.get("time.settings_status") != "confirmed", "legal", "hrm_time.overtime")
        add("rules", "exit", st.get("p25_rules_status") != "confirmed", "legal", "hrm_core.rules")
        add("rules", "discipline", st.get("er.rules_status") != "confirmed", "legal", "hrm_er.settings")
        add("rules", "min_age", st.get("rec_min_age_confirmed") != "1", "legal", "hrm_recruit.settings")
        add("rules", "raise_limit", not st.get("p24_fm_threshold_pct"), "fm", "hrm_core.rules")
        cats = found.get("cat", [])
        add("rules", "expense_limits", len(cats), "finance", "hrm_expenses.categories", cats)
        add("rules", "salary_letter", st.get("letter_salary_amounts") != "yes", "hr", "hrm_core.rules")
        add("rules", "disability_quota", not st.get("disability_quota_pct"), "legal", "hrm_core.rules")
        held = {r["role"] for r in conn.execute("SELECT DISTINCT role FROM users WHERE is_active=1").fetchall()}
        empty = [r for r in ROLES if r not in held]
        from app.approvals.i18n_text import ROLE_LABEL
        from app.hrm.constants import HRM_ROLE_LABELS
        add("people", "roles", len(empty), "admin", "hrm_adm.users_roles",
            [ROLE_LABEL.get(lang, {}).get(r) or HRM_ROLE_LABELS.get(r, r.replace("_", " ").title()) for r in empty])
    finally:
        conn.close()
    links = S.unlinked_suggestions()
    add("people", "links", len(links), "hr", "hrm_core.links")
    if data:
        rows = S.data_quality(user)
        for issue in DATA:
            add("data", "dq_" + issue, sum(1 for r in rows if r["issue"] == issue), "hr", "hrm_core.quality", issue=issue)
    return out


def open_count(user):
    """The number on the HR home card: rules, roles and links (the data gaps need the whole master)."""
    if not user_has_permission(user, "hrm_core_manage"):
        return None
    return len(items(user, data=False))
