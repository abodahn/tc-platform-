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

# ---- HR lane G: employee relations (cases, labour), safety (HSE), compliance audits, ethics ----
G_PERMISSIONS = ["hrm_er_view", "hrm_er_manage", "hrm_er_approve",       # cases; approve = decide / appeal
                 "hrm_safety_view", "hrm_safety_manage",                  # HSE incident register
                 "hrm_cmpl_view", "hrm_cmpl_manage",                      # compliance audits (on app/compliance)
                 "hrm_ethics_view", "hrm_ethics_manage"]                  # anonymous ethics inbox
HRM_PERMISSIONS += G_PERMISSIONS
for _r, _p in {
    # the anonymous ethics inbox is the ethics officer's only (and admins'): a report may be about HR staff
    "hr_er_specialist": ["hrm_er_view", "hrm_er_manage", "hrm_safety_view", "hrm_cmpl_view"],
    "hr_manager": ["hrm_er_view", "hrm_er_approve", "hrm_safety_view", "hrm_cmpl_view"],
    "factory_manager": ["hrm_er_view", "hrm_er_approve", "hrm_safety_view"],     # hears appeals
    "ceo": ["hrm_safety_view"],
    "hr_personnel": ["hrm_safety_view", "hrm_safety_manage"],
    "hse_officer": ["hrm_safety_view", "hrm_safety_manage", "hrm_cmpl_view"],
    "ethics_officer": ["hrm_ethics_view", "hrm_ethics_manage"],
    # compliance_officer (existing role) is NOT granted hrm_*: its cmp_view / cmp_manage already open /hr/compliance
    "hr_auditor": ["hrm_er_view", "hrm_safety_view", "hrm_cmpl_view"],          # never the ethics inbox
    "hr_admin": ["hrm_safety_view", "hrm_cmpl_view"],
}.items():
    HRM_ROLE_PERMS[_r] = HRM_ROLE_PERMS.get(_r, []) + _p
HRM_ROLE_LABELS.update({"hse_officer": "HSE Officer", "ethics_officer": "Ethics Officer"})
HRM_PERMISSION_LABELS.update({
    "hrm_er_view": "HR Employee relations: view cases", "hrm_er_manage": "HR Employee relations: manage cases",
    "hrm_er_approve": "HR Employee relations: decide cases & appeals",
    "hrm_safety_view": "HR Safety: view incidents", "hrm_safety_manage": "HR Safety: investigate & close incidents",
    "hrm_cmpl_view": "HR Compliance: view audits", "hrm_cmpl_manage": "HR Compliance: manage audits",
    "hrm_ethics_view": "HR Ethics: read anonymous reports", "hrm_ethics_manage": "HR Ethics: handle anonymous reports",
})
# ---- end lane G ----

# Anyone holding one of these may open the /hr hub and the approvals inbox.
HUB_PERMS = tuple(HRM_PERMISSIONS) + ("ppl_view", "prob_view")

# hrm_settings defaults (INSERT OR IGNORE, so an edited value is never overwritten).
DEFAULT_SETTINGS = {
    # P2.4: promotion / salary change above this % goes on to the Factory Manager.
    # Placeholder until HR confirms it (plan section 7, decision 3).
    "p24_fm_threshold_pct": "10",
}

ORG_KINDS = ("departments", "sections", "jobs", "grades", "cost_centers", "locations")
