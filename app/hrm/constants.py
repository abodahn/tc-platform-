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

# Anyone holding one of these may open the /hr hub and the approvals inbox.
HUB_PERMS = tuple(HRM_PERMISSIONS) + ("ppl_view", "prob_view")

# hrm_settings defaults (INSERT OR IGNORE, so an edited value is never overwritten).
DEFAULT_SETTINGS = {
    # P2.4: promotion / salary change above this % goes on to the Factory Manager.
    # Placeholder until HR confirms it (plan section 7, decision 3).
    "p24_fm_threshold_pct": "10",
}

ORG_KINDS = ("departments", "sections", "jobs", "grades", "cost_centers", "locations")

# ---- HR lane H: communication & engagement (news / campaigns, policies, surveys, emergency) ----
ENG_PERMISSIONS = [
    "hrm_engage_view",           # admin pages: campaigns, policies, surveys, emergency tracking
    "hrm_engage_manage",         # create / edit / submit campaigns and policy versions, build and run surveys
    "hrm_engage_approve",        # send / close an emergency broadcast, check people in on the roll-call
    "hrm_engage_results_view",   # survey results (always aggregated; small groups withheld)
    "hrm_engage_privacy",        # change the survey privacy floor (HR Manager only)
]
HRM_PERMISSIONS += ENG_PERMISSIONS
_ENG_ALL = list(ENG_PERMISSIONS)
for _r, _ps in {"hr_manager": _ENG_ALL,
                "hr_er_specialist": ["hrm_engage_view", "hrm_engage_manage", "hrm_engage_results_view"],
                "hr_training": ["hrm_engage_view", "hrm_engage_manage"],
                "hr_personnel": ["hrm_engage_view", "hrm_engage_manage"],
                "hr_admin": ["hrm_engage_view", "hrm_engage_manage"],
                "hr_auditor": ["hrm_engage_view"],
                "factory_manager": ["hrm_engage_view", "hrm_engage_approve"]}.items():
    HRM_ROLE_PERMS[_r] = HRM_ROLE_PERMS.get(_r, []) + _ps
HRM_PERMISSION_LABELS.update({
    "hrm_engage_view": "HR Communication: view",
    "hrm_engage_manage": "HR Communication: manage",
    "hrm_engage_approve": "HR Communication: emergency broadcast",
    "hrm_engage_results_view": "HR Communication: survey results",
    "hrm_engage_privacy": "HR Communication: survey privacy floor",
})
HUB_PERMS = HUB_PERMS + tuple(ENG_PERMISSIONS)
DEFAULT_SETTINGS["eng.min_group_size"] = "5"    # survey privacy floor (task default); HR may raise it
# ---- end lane H ----
