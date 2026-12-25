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
                        "hrm_exit_view"],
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

# --- lane E: performance (appraisals, goals, PIPs, lifecycle) + learning (courses, sessions,
# requests, certificates, compliance, skills). Employees reach their own pages through hrm_self;
# a line manager reaches the team through the reporting line, never through a role. ---
_E_PERMS = [f"hrm_{s}_{a}" for s in ("perf", "learn") for a in ("view", "manage", "approve")]
HRM_PERMISSIONS += _E_PERMS + ["hrm_perf_appeal"]
for _r, _ps in {
    "hr_manager": _E_PERMS,
    "hr_od": ["hrm_perf_view", "hrm_perf_manage", "hrm_learn_view"],          # cycles, calibration
    "hr_training": ["hrm_learn_view", "hrm_learn_manage", "hrm_learn_approve"],
    "hr_personnel": ["hrm_perf_view", "hrm_learn_view"],                       # lifecycle, records
    "hr_personnel_manager": ["hrm_perf_view", "hrm_learn_view"],
    "hr_auditor": ["hrm_perf_view", "hrm_learn_view"],
    "hr_admin": ["hrm_learn_view"],               # ratings are not HR-settings data
    "factory_manager": ["hrm_perf_appeal"],       # only the appeals the HR manager may not decide themself
}.items():
    HRM_ROLE_PERMS[_r] = HRM_ROLE_PERMS[_r] + _ps
HRM_PERMISSION_LABELS.update({f"hrm_{s}_{a}": f"HR {lbl}: {a}" for s, lbl in
                              (("perf", "Performance"), ("learn", "Learning")) for a in ("view", "manage", "approve")})
HRM_PERMISSION_LABELS["hrm_perf_appeal"] = "HR Performance: decide appeals the HR manager is part of"
# --- end lane E ---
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

# ---- HR lane F: compensation (comp), benefits (ben), expenses (exp) ----
_F_SUBS = {"comp": "Compensation", "ben": "Benefits", "exp": "Expenses"}
_F_PERMS = [f"hrm_{s}_{a}" for s in _F_SUBS for a in ("view", "manage", "approve")]
HRM_PERMISSIONS[-4:-4] = _F_PERMS          # before the four cross-cutting perms
HUB_PERMS = tuple(HRM_PERMISSIONS) + ("ppl_view", "prob_view")
for _role, _add in {
    # cycles, bands, salary of record; HR review of merit cycles; benefits + expense set-up
    "hr_manager": ["hrm_comp_view", "hrm_comp_manage", "hrm_comp_approve", "hrm_ben_view", "hrm_ben_manage",
                   "hrm_exp_view", "hrm_exp_manage"],
    "hr_personnel": ["hrm_ben_view", "hrm_ben_manage", "hrm_exp_view"],
    # comp maker (cycle set-up, population, send) so the HR manager review is a second person
    "hr_personnel_manager": ["hrm_comp_view", "hrm_comp_manage", "hrm_ben_view", "hrm_ben_manage", "hrm_exp_view"],
    "payroll_manager": ["hrm_comp_view", "hrm_exp_view", "hrm_ben_view"],
    "payroll_maker": ["hrm_exp_view"],
    # finance approves claims (2nd step), settles them (payroll hand-off or direct payment list)
    "finance_payroll": ["hrm_exp_view", "hrm_exp_approve", "hrm_exp_manage"],
    # owner rule: a raise above the P2.4 threshold goes to the factory manager
    "factory_manager": ["hrm_comp_view", "hrm_comp_approve"],
    "ceo": ["hrm_comp_view", "hrm_comp_approve"],
    "hr_auditor": ["hrm_comp_view", "hrm_ben_view", "hrm_exp_view"],
    "hr_admin": ["hrm_comp_view", "hrm_ben_view", "hrm_exp_view"],      # never amounts
}.items():
    HRM_ROLE_PERMS[_role] = HRM_ROLE_PERMS[_role] + _add
HRM_PERMISSION_LABELS.update({f"hrm_{s}_{a}": f"HR {lbl}: {a}" for s, lbl in _F_SUBS.items()
                              for a in ("view", "manage", "approve")})
# ---- end lane F ----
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
# ---- probation (app/probation): HR decides and Personnel follows the cases ----
HRM_ROLE_PERMS["hr_manager"] = HRM_ROLE_PERMS["hr_manager"] + ["prob_view", "prob_hr_review"]
# prob_reports is that module's read-only pass: prob_view alone opens the pages but lists no case
HRM_ROLE_PERMS["hr_personnel_manager"] = HRM_ROLE_PERMS["hr_personnel_manager"] + ["prob_view", "prob_reports"]
# ---- end probation ----
