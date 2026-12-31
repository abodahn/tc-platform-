"""HR desks — how the ~110 HR sidebar entries are presented.

The sidebar shows at most ten HR links (HR_SIDEBAR): Home, Inbox, My HR and one
link per desk. Every other HR entry stays in NAV and in the page (quiet, hidden by
CSS) so the command palette, favourites, the menu filter and the Back button keep
working; on the page itself the desk strip (templates/hrm/_desk.html) shows where
you are and the sibling pages.

DESKS: (desk_key, label_key, areas); an area is (area_key, tabs_source, [nav keys]).
  tabs_source "lane" = the lane's own pages already carry a tab bar, so the strip
  adds none; "nav" = the strip shows the area's visible items as tabs.
Pure data + three functions; no DB access.
"""
from app.hrm import constants as HC

_PERF = ("hrm_perf_view", "hrm_perf_manage", "hrm_perf_approve")
_LEARN = ("hrm_learn_view", "hrm_learn_manage", "hrm_learn_approve")
_COMP = ("hrm_comp_view", "hrm_comp_manage", "hrm_comp_approve")
_BEN = ("hrm_ben_view", "hrm_ben_manage")
_EXP = ("hrm_exp_view", "hrm_exp_manage", "hrm_exp_approve")
_PAY = ("hrm_payroll_view", "hrm_payroll_manage", "hrm_payroll_approve")

# The sidebar link of a desk is shown to anyone holding one of its head perms (the
# nav builder also drops a desk link whose desk has nothing visible, so it never 403s).
DESK_PEOPLE = ("hrm_core_view", "hrm_core_manage", "hrm_changes_view", "hrm_changes_manage",
               "hrm_changes_approve", "hrm_exit_view", "hrm_exit_manage", "ppl_view")
DESK_TIME = ("hrm_time_view",)
DESK_PAY = _PAY
DESK_HIRING = ("hrm_recruit_view", "hrm_onboard_view", "prob_evaluate", "prob_hr_review", "prob_reports", "prob_admin")
DESK_GROWTH = _PERF + _LEARN + _COMP + _BEN + _EXP
DESK_REL = tuple(HC.G_PERMISSIONS) + ("hrm_engage_view", "hrm_travel_view", "hrm_travel_manage")
DESK_SETUP = ("hrm_analytics_view", "hrm_exec_view", "hrm_admin_manage", "hrm_core_manage")

DESKS = [
    ("hrm_inbox", "nav.hrm_inbox", [
        ("inbox", "nav", ["hrm_inbox"]),
        ("tasks", "nav", ["hrm_adm_tasks"])]),
    ("hrm_me", "hrm.core.nav.me", [
        ("me_home", "nav", ["hrm_me", "hrm_directory", "hrm_org"]),
        ("me_time", "nav", ["hrm_me_attendance", "hrm_me_leave", "hrm_me_requests"]),
        ("me_pay", "nav", ["hrm_my_payslips", "hrm_me_salary", "hrm_me_benefits", "hrm_me_expenses"]),
        ("me_growth", "nav", ["hrm_me_reviews", "hrm_me_learning", "hrm_me_training", "hrm_me_skills",
                              "hrm_onb_mine"]),
        ("me_voice", "nav", ["hrm_me_cases", "hrm_me_safety", "hrm_ethics", "hrm_labour"]),
        ("me_news", "nav", ["hrm_eng_news", "hrm_eng_policies", "hrm_eng_surveys", "hrm_eng_emergency",
                            "hrm_eng_recognition"]),
        ("me_careers", "nav", ["hrm_careers", "hrm_referral"]),
        ("travel", "nav", ["hrm_trv"]),          # the employee's own trips (DESK_OF keeps it on Relations)
        ("team", "nav", ["hrm_team", "hrm_team_appraisals", "hrm_comp_team", "hrm_exp_team", "hrm_rec_mine",
                         "hrm_team_iv", "hrm_team_req", "hrm_onb_hires", "prob_mine"])]),
    ("hrd_people", "hrm.desk.people", [
        ("employees", "nav", ["hrm_employees", "hrm_contracts", "hrm_positions", "hrm_doc_expiry"]),
        ("changes", "nav", ["hrm_changes", "hrm_exits"]),
        ("data", "nav", ["hrm_import", "hrm_links", "hrm_bulk", "hrm_confirm"]),
        ("legacy", "nav", ["people", "ppl_attendance", "ppl_leave", "ppl_skills"])]),
    ("hrd_time", "hrm.desk.time", [
        ("time", "nav", ["hrm_time_console", "hrm_time_roster", "hrm_time_overtime", "hrm_time_periods",
                         "hrm_time_devices", "hrm_time_leave_admin", "hrm_time_options"])]),
    ("hrd_payroll", "hrm.desk.payroll", [
        ("payroll", "lane", ["hrm_payroll"]),
        ("scopes", "nav", ["hrm_pay_scopes"])]),
    ("hrd_hiring", "hrm.desk.hiring", [
        # requisitions first: the Hiring desk opens on the work queue, not on the analytics overview
        ("recruit", "lane", ["hrm_rec_req", "hrm_rec", "hrm_rec_cand", "hrm_rec_pools", "hrm_rec_board",
                             "hrm_rec_iv", "hrm_rec_off"]),
        ("onboard", "lane", ["hrm_onb", "hrm_onb_plans", "hrm_onb_ind", "hrm_onb_surveys", "hrm_onb_it"]),
        ("probation", "nav", ["prob_dashboard", "prob_cases", "prob_initiate", "prob_review", "prob_reminders",
                              "prob_reports", "prob_import", "prob_settings"])]),
    ("hrd_growth", "hrm.desk.growth", [
        ("perf", "lane", ["hrm_perf"]),
        ("perf_rep", "lane", ["hrm_perf_reports"]),
        ("learn", "lane", ["hrm_learn", "hrm_skills"]),
        ("comp", "lane", ["hrm_comp", "hrm_comp_plans", "hrm_comp_bands"]),
        ("benefits", "lane", ["hrm_ben_admin"]),
        ("expenses", "lane", ["hrm_exp_queue", "hrm_exp_cats"])]),
    ("hrd_relations", "hrm.desk.relations", [
        ("cases", "nav", ["hrm_er_queue", "hrm_er_cases"]),
        ("safety", "nav", ["hrm_safety"]),
        ("compliance", "nav", ["hrm_cmpl_audits", "hrm_ethics_inbox"]),
        ("comms", "nav", ["hrm_eng_campaigns", "hrm_eng_policies_admin", "hrm_eng_surveys_admin",
                          "hrm_eng_emergency_admin"]),
        ("travel", "nav", ["hrm_trv"])]),
    ("hrd_setup", "hrm.desk.setup", [
        ("reports", "nav", ["hrm_an_reports", "hrm_an_analytics", "hrm_an_exec"]),
        ("settings", "nav", ["hrm_readiness", "hrm_settings_org", "hrm_rules", "hrm_doc_types", "hrm_letters", "hrm_er_settings", "hrm_adm_matrix",
                             "hrm_adm_config", "hrm_adm_roles"])]),
]
DESK_KEYS = [d[0] for d in DESKS]
SIDEBAR_DESKS = [k for k in DESK_KEYS if k.startswith("hrd_")]
# a key listed on two desks belongs to the LATER one (travel: Relations); the earlier just links it
DESK_OF = {key: (dk, ak) for dk, _, areas in DESKS for ak, _, keys in areas for key in keys}


def _href(item):
    from flask import url_for
    return url_for(item[3])


def _hr_items(nav):
    return {it[0]: it for sec in nav if sec["section"] == "nav.hr" for it in sec["items"]}


def _desk(desk_key):
    return next((d for d in DESKS if d[0] == desk_key), None)


def desk_landing(nav, desk_key):
    """The first visible page of a desk (its nav item), or None."""
    d = _desk(desk_key)
    if not d:
        return None
    items = _hr_items(nav)
    return next((items[k] for _, _, keys in d[2] for k in keys if k in items), None)


def desk_context(active, nav):
    """What the desk strip shows on a page whose sidebar key is `active`; None off-desk.
    `nav` is the already-filtered sidebar, so permissions and the lanes' hides apply."""
    if not isinstance(active, str) or active not in DESK_OF:
        return None
    desk_key, area_key = DESK_OF[active]
    _, label, areas = _desk(desk_key)
    items = _hr_items(nav)
    out_areas, tabs = [], None
    for ak, src, keys in areas:
        vis = [items[k] for k in keys if k in items]
        if not vis:
            continue
        out_areas.append(("hrm.desk.a." + ak, _href(vis[0]), ak == area_key))
        if ak == area_key and src == "nav" and len(vis) >= 2:
            tabs = [(it[1], _href(it), it[0] == active) for it in vis]
    return {"desk_key": desk_key, "desk_label": label,
            "crumb_root": "hrm.core.nav.me" if desk_key == "hrm_me" else "nav.hrm_hub",
            "areas": out_areas, "tabs": tabs}


def index(nav):
    """The /hr 'Work areas' list: each sidebar desk the user has, with its visible areas."""
    items = _hr_items(nav)
    out = []
    for dk, label, areas in DESKS:
        if dk not in SIDEBAR_DESKS or dk not in items:
            continue
        vis = [("hrm.desk.a." + ak, _href(next(items[k] for k in keys if k in items)))
               for ak, _, keys in areas if any(k in items for k in keys)]
        if vis:
            out.append({"key": dk[4:], "label": label, "icon": items[dk][2], "areas": vis})
    return out


def _self_check():
    from app.navigation import NAV
    keys = {it[0] for sec in NAV for it in sec["items"]}
    missing = [k for k in DESK_OF if k not in keys]
    assert not missing, f"desks.py names nav keys that do not exist: {missing}"
    for head in (DESK_PEOPLE, DESK_TIME, DESK_PAY, DESK_HIRING, DESK_GROWTH, DESK_REL, DESK_SETUP):
        assert "hrm_self" not in head and "prob_view" not in head and head != HC.HUB_PERMS
