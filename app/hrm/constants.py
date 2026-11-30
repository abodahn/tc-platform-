"""
HR module (hrm) — RBAC and settings defaults. Pure data: app.security imports
this at module-import time.

factory_manager and ceo are NOT new roles: the procurement ladder already
defines them (app/approvals/constants.py), so the merge below only adds the HR
approvals to those same accounts.
"""

SUBS = ("core", "time", "payroll", "recruit", "onboard", "changes", "exit")

HRM_PERMISSIONS = [f"hrm_{s}_{a}" for s in SUBS for a in ("view", "manage", "approve")] + [
    "hrm_sensitive_view",     # national ID, bank account
    "hrm_pay_amounts_view",   # salary / payroll amounts
    "hrm_data_export",        # any HR export (audited)
    "hrm_self",               # self-service; granted automatically to a user linked to an employee
]

_VIEWS = [f"hrm_{s}_view" for s in SUBS]
_APPROVES = [f"hrm_{s}_approve" for s in SUBS]

HRM_ROLE_PERMS = {
    "hr_manager": _VIEWS + _APPROVES + ["hrm_core_manage", "hrm_sensitive_view",
                                        "hrm_pay_amounts_view", "hrm_data_export"],
    "hr_personnel": ["hrm_core_view", "hrm_time_view", "hrm_onboard_view", "hrm_onboard_manage",
                     "hrm_changes_view", "hrm_changes_manage", "hrm_exit_view", "hrm_exit_manage",
                     "hrm_sensitive_view"],
    "hr_personnel_manager": ["hrm_core_view", "hrm_core_approve", "hrm_time_view", "hrm_onboard_view",
                             "hrm_changes_view", "hrm_changes_manage", "hrm_exit_view",
                             "hrm_exit_manage", "hrm_sensitive_view"],
    "hr_ta_officer": ["hrm_core_view", "hrm_time_view", "hrm_time_manage"],
    "hr_recruiter": ["hrm_core_view", "hrm_recruit_view", "hrm_recruit_manage",
                     "hrm_onboard_view", "hrm_onboard_manage"],
    "hr_od": ["hrm_recruit_view", "hrm_onboard_view", "hrm_onboard_manage"],
    "hr_training": ["hrm_onboard_view", "hrm_onboard_manage"],
    "hr_er_specialist": ["hrm_core_view", "hrm_exit_view", "hrm_sensitive_view"],
    "payroll_maker": ["hrm_time_view", "hrm_payroll_view", "hrm_payroll_manage", "hrm_pay_amounts_view"],
    "payroll_manager": ["hrm_time_view", "hrm_payroll_view", "hrm_payroll_approve", "hrm_pay_amounts_view"],
    "finance_payroll": ["hrm_payroll_view", "hrm_payroll_approve", "hrm_pay_amounts_view",
                        "hrm_exit_view", "hrm_exit_manage"],
    # existing procurement-ladder roles: HR approvals only
    "factory_manager": ["hrm_recruit_view", "hrm_recruit_approve", "hrm_payroll_view",
                        "hrm_payroll_approve", "hrm_changes_view", "hrm_changes_approve",
                        "hrm_pay_amounts_view"],
    "ceo": ["hrm_recruit_view", "hrm_recruit_approve", "hrm_payroll_view",
            "hrm_payroll_approve", "hrm_changes_view", "hrm_changes_approve",
            "hrm_pay_amounts_view"],
    "it_onboarding": ["hrm_core_view", "hrm_onboard_view", "hrm_onboard_manage"],
    "hr_auditor": list(_VIEWS),
    "hr_admin": _VIEWS + ["hrm_core_manage"],      # HR settings, never amounts or sensitive data
}

# --- lane C (payroll): finance files the bank / statutory exports (sensitive, audited);
# the payroll manager exports the register and GL. ---
HRM_ROLE_PERMS["finance_payroll"] = HRM_ROLE_PERMS["finance_payroll"] + ["hrm_data_export", "hrm_sensitive_view"]
HRM_ROLE_PERMS["payroll_manager"] = HRM_ROLE_PERMS["payroll_manager"] + ["hrm_data_export"]
# --- end lane C ---

# --- HR lane I (phase 10): reports & analytics, executive view, travel, HR admin ---
LANE_I_PERMISSIONS = [
    "hrm_analytics_view",   # /hr/reports + /hr/analytics (dept-scoped; payroll figures also need amounts)
    "hrm_exec_view",        # /hr/exec read-only KPI summary
    "hrm_travel_view", "hrm_travel_manage",
    "hrm_admin_manage",     # approval matrix, HR config, delegations for others
]
HRM_PERMISSIONS += LANE_I_PERMISSIONS
for _r, _p in {
    "hr_manager": ["hrm_analytics_view", "hrm_exec_view", "hrm_travel_view", "hrm_admin_manage"],
    "hr_personnel_manager": ["hrm_analytics_view", "hrm_travel_view"],
    "hr_personnel": ["hrm_travel_view", "hrm_travel_manage"],
    "hr_od": ["hrm_analytics_view"],
    "hr_auditor": ["hrm_analytics_view", "hrm_travel_view"],
    "hr_admin": ["hrm_analytics_view", "hrm_travel_view", "hrm_travel_manage", "hrm_admin_manage"],
    "factory_manager": ["hrm_analytics_view", "hrm_exec_view"],
    "ceo": ["hrm_analytics_view", "hrm_exec_view"],
    "hr_travel_coordinator": ["hrm_travel_view", "hrm_travel_manage"],
}.items():
    HRM_ROLE_PERMS[_r] = HRM_ROLE_PERMS.get(_r, []) + _p
# --- end lane I ---

HRM_ROLE_LABELS = {
    "hr_manager": "HR Manager",
    "hr_personnel": "HR Personnel Officer",
    "hr_personnel_manager": "Personnel Manager",
    "hr_ta_officer": "Time & Attendance Officer",
    "hr_recruiter": "Recruiter",
    "hr_od": "Organisational Development",
    "hr_training": "Training",
    "hr_er_specialist": "Employee Relations Specialist",
    "payroll_maker": "Payroll Officer",
    "payroll_manager": "Payroll Manager",
    "finance_payroll": "Finance (Payroll)",
    "it_onboarding": "IT Onboarding",
    "hr_auditor": "HR Auditor (read-only)",
    "hr_admin": "HR Administrator",
    "hr_travel_coordinator": "Travel Coordinator",     # lane I
}

_SUB_LABEL = {"core": "Employee records", "time": "Time & leave", "payroll": "Payroll",
              "recruit": "Recruitment", "onboard": "Onboarding", "changes": "Job changes",
              "exit": "End of service"}
_ACT_LABEL = {"view": "view", "manage": "manage", "approve": "approve"}
HRM_PERMISSION_LABELS = {f"hrm_{s}_{a}": f"HR {_SUB_LABEL[s]}: {_ACT_LABEL[a]}"
                         for s in SUBS for a in _ACT_LABEL}
HRM_PERMISSION_LABELS.update({
    "hrm_sensitive_view": "HR: see national ID & bank data",
    "hrm_pay_amounts_view": "HR: see salary & payroll amounts",
    "hrm_data_export": "HR: export data (audited)",
    "hrm_self": "HR: employee self-service",
})
# --- HR lane I ---
HRM_PERMISSION_LABELS.update({
    "hrm_analytics_view": "HR: reports & workforce analytics", "hrm_exec_view": "HR: executive dashboard",
    "hrm_travel_view": "HR Travel: view", "hrm_travel_manage": "HR Travel: manage bookings & profiles",
    "hrm_admin_manage": "HR: approval matrix, config & delegations",
})
# --- end lane I ---

# Anyone holding one of these may open the /hr hub and the approvals inbox.
HUB_PERMS = tuple(HRM_PERMISSIONS) + ("ppl_view", "prob_view")

# hrm_settings defaults (INSERT OR IGNORE, so an edited value is never overwritten).
DEFAULT_SETTINGS = {
    # P2.4: promotion / salary change above this % goes on to the Factory Manager.
    # Placeholder until HR confirms it (plan section 7, decision 3).
    "p24_fm_threshold_pct": "10",
}

ORG_KINDS = ("departments", "sections", "jobs", "grades", "cost_centers", "locations")
