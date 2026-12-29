"""
HR module (hrm) — phase 0 pages under /hr:
  GET  /hr/                     home: the day as a story, the lifecycle ring, waiting for you, me, desks
  GET  /hr/flow                 the nine USoft processes as one compact map
  GET  /hr/flow/<code>          one USoft process walked step by step (p1-1 .. p2-5)
  GET  /hr/d/<desk>             a sidebar desk -> its first page this user may open
  GET  /hr/approvals            unified HR approvals inbox (workflow.pending_for)
  POST /hr/approvals/<task_id>  approve / reject one task
  GET  /hr/settings/org         org structure lists + add / edit (hrm_core_manage)
  POST /hr/settings/org
/hr/probation keeps its own blueprint; /people is untouched.
"""
from flask import Blueprint, render_template, request, redirect, url_for, flash, abort

from app.auth import login_required, permission_required, current_user
from app.hrm import services as svc, workflow as wf
from app.hrm.constants import HUB_PERMS, ORG_KINDS
from app.security import user_has_permission

bp = Blueprint("hrm", __name__, url_prefix="/hr")

# (key, icon, phase it fully arrives in (0 = now), [(label i18n key, endpoint, perm)])
HUB_SECTIONS = [
    ("approvals", "check", 0, [("hrm.hub.open_inbox", "hrm.approvals", HUB_PERMS)]),
    ("self", "user", 1, [("hrm.pay.nav.my_payslips", "hrm_pay.my_payslips", "hrm_self"),   # lane C
                         ("hrm.pay.myadv.title", "hrm_pay.my_advances", "hrm_self")]),
    ("team", "users", 1, []),
    ("people", "users", 1, [("nav.people", "people.index", "ppl_view")]),
    # lane B: time & leave
    ("time", "clock", 0, [("hrm.time.nav.my_attendance", "hrm_time.me_attendance", "hrm_self"),
                          ("hrm.time.nav.my_leave", "hrm_time.me_leave", "hrm_self"),
                          ("hrm.time.nav.catalogue", "hrm_time.catalogue", "hrm_self"),
                          ("hrm.time.nav.team", "hrm_time.team", "hrm_self"),
                          ("hrm.time.nav.console", "hrm_time.console", "hrm_time_view"),
                          ("hrm.time.nav.roster", "hrm_time.roster", "hrm_time_view"),
                          ("hrm.time.nav.overtime", "hrm_time.overtime", "hrm_time_view"),
                          ("hrm.time.nav.periods", "hrm_time.periods", "hrm_time_view"),
                          ("hrm.time.nav.devices", "hrm_time.devices", "hrm_time_view"),
                          ("hrm.time.nav.leave_admin", "hrm_time.leave_admin", "hrm_time_view"),
                          ("nav.ppl_attendance", "people.attendance", "ppl_view"),
                          ("nav.ppl_leave", "people.leave", "ppl_view")]),
    ("payroll", "wallet", 0, [("hrm.pay.nav.payroll", "hrm_pay.payroll_index",   # lane C
                              ("hrm_payroll_view", "hrm_payroll_manage", "hrm_payroll_approve")),
                             ("hrm.pay.tab.advances", "hrm_pay.advances", "hrm_payroll_view"),
                             ("hrm.pay.tab.rules", "hrm_pay.rules", "hrm_payroll_view")]),
    ("recruit", "target", 5, []),
    ("onboard", "rocket", 6, [("nav.prob_dashboard", "probation.dashboard", "prob_view")]),
    ("perf", "trend", 7, [("nav.ppl_skills", "people.skills", "ppl_view")]),
    ("relations", "shield", 8, []),
    ("engage", "bell", 9, []),
    ("settings", "settings", 0, [("hrm.hub.org", "hrm.settings_org", "hrm_core_manage")]),
    ("reports", "report", 10, []),
]

# --- HR lane A: the hub cards its pages make live (label i18n key, endpoint, perm) ---
_HRA_LINKS = {
    "self": [("hrm.core.nav.me", "hrm_core.me", HUB_PERMS), ("hrm.core.nav.directory", "hrm_core.directory", ("hrm_self", "hrm_core_view")),
             ("hrm.core.nav.org", "hrm_core.org", ("hrm_self", "hrm_core_view"))],
    "team": [("hrm.core.me.t_team", "hrm_core.team", "hrm_self")],
    "people": [("hrm.core.nav.employees", "hrm_core.employees", ("hrm_core_view", "hrm_core_manage", "hrm_changes_manage")),
               ("hrm.core.nav.contracts", "hrm_core.contracts", "hrm_core_view"),
               ("hrm.core.nav.changes", "hrm_changes.changes", ("hrm_changes_view", "hrm_changes_manage", "hrm_changes_approve")),
               ("hrm.core.nav.exits", "hrm_exit.exits", ("hrm_exit_view", "hrm_exit_manage")),
               ("hrm.core.nav.import", "hrm_core.import_page", ("hrm_core_manage", "hrm_changes_manage"))],
    "settings": [("hrm.core.nav.rules", "hrm_core.rules", "hrm_core_manage"),
                 ("hrm.core.nav.links", "hrm_core.links", ("hrm_core_manage",))],
}
HUB_SECTIONS = [(k, i, (0 if k in ("self", "team", "people") else ph), _HRA_LINKS.get(k, []) + links)
                for k, i, ph, links in HUB_SECTIONS]
# --- end HR lane A ---
# ---- HR lane D: recruitment (phase 5) + onboarding (phase 6) links on the hub ----
for _row in HUB_SECTIONS:
    if _row[0] == "recruit":
        _row[3][:0] = [("hrm.rec.nav.home", "hrm_recruit.analytics", "hrm_recruit_view"),
                       ("hrm.rec.nav.requisitions", "hrm_recruit.requisitions", "hrm_recruit_view"),
                       ("hrm.rec.nav.board", "hrm_recruit.board", "hrm_recruit_view"),
                       ("hrm.rec.nav.my_interviews", "hrm_recruit.interviews", "hrm_self")]
    elif _row[0] == "onboard":
        _row[3][:0] = [("hrm.onb.nav.home", "hrm_onboard.console", "hrm_onboard_view"),
                       ("hrm.onb.nav.plans", "hrm_onboard.plans", "hrm_onboard_view"),
                       ("hrm.onb.nav.mine", "hrm_onboard.mine", "hrm_self")]
# ---- end lane D ----
# ---- HR lane J: the gap-closure pages on their hub cards ----
_HRJ_HUB = {
    "self": [("hrm.rec.nav.careers", "hrm_onboard.careers", "hrm_self"),
             ("hrm.rec.nav.referral", "hrm_onboard.me_referral", "hrm_self")],
    "people": [("hrm.core.nav.positions", "hrm_core.positions", ("hrm_core_view", "hrm_core_manage")),
               ("hrm.core.nav.expiring", "hrm_core.documents_expiring", "hrm_core_view")],
    "time": [("hrm.time.opt.nav", "hrm_time.time_options", "hrm_time_view")],
    "payroll": [("hrm.pay.nav.scopes", "hrm_pay.pay_scopes", "hrm_core_manage")],
    "onboard": [("hrm.onb.nav.surveys", "hrm_onboard.survey_analytics", "hrm_onboard_view"),
                ("hrm.onb.nav.it", "hrm_onboard.it_handoffs", "hrm_onboard_view")],
    "settings": [("hrm.core.nav.letters", "hrm_core.letter_templates", "hrm_core_manage"),
                 ("hrm.core.nav.bulk", "hrm_core.employees_bulk", "hrm_core_manage")],
}
for _row in HUB_SECTIONS:
    _row[3].extend(_HRJ_HUB.get(_row[0], []))
# ---- end lane J ----
# ---- HR lane E: performance + learning links on the hub's 'perf' card (phase 7 -> live) ----
HUB_SECTIONS = [(k, i, (0 if k == "perf" else ph), links) for k, i, ph, links in HUB_SECTIONS]
for _row in HUB_SECTIONS:
    if _row[0] == "perf":
        _row[3][:0] = [("hrm.perf.nav.perf", "hrm_perf.overview", ("hrm_perf_view", "hrm_perf_manage", "hrm_perf_approve")),
                       ("hrm.learn.nav.learn", "hrm_learn.admin", ("hrm_learn_view", "hrm_learn_manage", "hrm_learn_approve")),
                       ("hrm.learn.nav.skills", "hrm_learn.skills", ("hrm_learn_view", "hrm_learn_manage")),
                       ("hrm.perf.me.t_reviews", "hrm_perf.my_reviews", "hrm_self"),
                       ("hrm.learn.me.t_learning", "hrm_learn.my_learning", "hrm_self"),
                       ("hrm.learn.me.t_skills", "hrm_learn.my_skills", "hrm_self")]
_HRE_TITLES = {"p7a_appraisal": "hrm.perf.proc.p7a_appraisal", "p7a_training": "hrm.learn.proc.p7a_training"}
# ---- end lane E ----
# ---- HR lane F: compensation / benefits / expenses links on the hub ----
for _row in HUB_SECTIONS:
    if _row[0] == "self":
        _row[3].extend([("hrm.exp.nav.mine", "hrm_expenses.mine", "hrm_self"),
                        ("hrm.ben.nav.mine", "hrm_benefits.me", "hrm_self")])
    elif _row[0] == "payroll":
        _row[3].extend([("hrm.comp.nav.cycles", "hrm_comp.cycles", ("hrm_comp_view", "hrm_comp_manage", "hrm_comp_approve")),
                        ("hrm.comp.nav.plans", "hrm_comp.plans", ("hrm_comp_view", "hrm_comp_manage", "hrm_comp_approve")),
                        ("hrm.comp.nav.bands", "hrm_comp.bands", ("hrm_comp_view", "hrm_comp_manage", "hrm_comp_approve")),
                        ("hrm.ben.nav.admin", "hrm_benefits.admin", ("hrm_ben_view", "hrm_ben_manage")),
                        ("hrm.exp.nav.queue", "hrm_expenses.queue", ("hrm_exp_view", "hrm_exp_manage", "hrm_exp_approve"))])
# ---- end lane F ----
# ---- HR lane G: employee relations, safety, compliance + ethics (phase 8) live on the hub ----
_G_ER = ("hrm_er_view", "hrm_er_manage", "hrm_er_approve")
HUB_SECTIONS = [(k, ic, (0 if k == "relations" else ph), links + ([
    ("hrm.er.nav.queue", "hrm_er.queue", _G_ER), ("hrm.er.nav.cases", "hrm_er.cases", _G_ER),
    ("hrm.er.nav.my_cases", "hrm_er.my_cases", "hrm_self"), ("hrm.er.nav.labour", "hrm_er.labour", ("hrm_self",) + _G_ER),
    ("hrm.safe.nav.report", "hrm_safety.report", "hrm_self"),
    ("hrm.safe.nav.register", "hrm_safety.register", ("hrm_safety_view", "hrm_safety_manage")),
    ("hrm.cmpl.nav.audits", "hrm_cmpl.audits", ("hrm_cmpl_view", "hrm_cmpl_manage", "cmp_view")),
    ("hrm.cmpl.nav.ethics", "hrm_cmpl.ethics", "hrm_self"),
    ("hrm.cmpl.nav.inbox", "hrm_cmpl.ethics_inbox", ("hrm_ethics_view", "hrm_ethics_manage"))] if k == "relations" else []))
    for k, ic, ph, links in HUB_SECTIONS]
# ---- end lane G ----
# ---- HR lane H: the communication card goes live (phase 9) ----
_ENG_LINKS = [("hrm.eng.nav.news", "hrm_engage.news", "hrm_self"),
              ("hrm.eng.nav.policies", "hrm_engage.policies", "hrm_self"),
              ("hrm.eng.nav.surveys", "hrm_engage.surveys", "hrm_self"),
              ("hrm.eng.nav.emergency", "hrm_engage.emergency", "hrm_self"),
              ("hrm.eng.nav.recognition", "hrm_engage.recognition", "hrm_self"),
              ("hrm.eng.nav.campaigns", "hrm_engage.campaigns", "hrm_engage_view"),
              ("hrm.eng.nav.policies_admin", "hrm_engage.policies_admin", "hrm_engage_view"),
              ("hrm.eng.nav.surveys_admin", "hrm_engage.surveys_admin", "hrm_engage_view"),
              ("hrm.eng.nav.emergency_admin", "hrm_engage.emergency_admin", "hrm_engage_view")]
HUB_SECTIONS = [(k, i, 0 if k == "engage" else ph, (_ENG_LINKS + links) if k == "engage" else links)
                for k, i, ph, links in HUB_SECTIONS]
# ---- end lane H ----
# ---- HR lane I: reports card goes live; travel, my tasks and HR admin links ----
_HRI_LINKS = {
    "reports": [("hrm.an.nav.reports", "hrm_an.reports", "hrm_analytics_view"),
                ("hrm.an.nav.analytics", "hrm_an.analytics", "hrm_analytics_view"),
                ("hrm.an.nav.exec", "hrm_an.executive", "hrm_exec_view")],
    "approvals": [("hrm.adm.nav.tasks", "hrm_adm.tasks", HUB_PERMS)],
    "self": [("hrm.trv.nav.travel", "hrm_trv.travel", "hrm_self")],
    "people": [("hrm.trv.nav.desk", "hrm_trv.travel", ("hrm_travel_view", "hrm_travel_manage"))],
    "settings": [("hrm.adm.nav.matrix", "hrm_adm.matrix", ("hrm_admin_manage", "hrm_core_manage")),
                 ("hrm.adm.nav.config", "hrm_adm.config", "hrm_admin_manage"),
                 ("hrm.adm.nav.roles", "hrm_adm.users_roles", "hrm_admin_manage")],
}
HUB_SECTIONS = [(k, i, (0 if k == "reports" else ph), links + _HRI_LINKS.get(k, []))
                for k, i, ph, links in HUB_SECTIONS]
# ---- end lane I ----

_ERR = {"not_found": "hrm.msg.not_found", "closed": "hrm.msg.closed",
        "not_assignee": "hrm.msg.not_assignee", "self_approval": "hrm.msg.self_approval",
        "reject_not_allowed": "hrm.msg.reject_not_allowed", "reason_required": "hrm.msg.reason_required",
        "bad_decision": "hrm.msg.bad_decision", "name_required": "hrm.msg.name_required",
        "duplicate": "hrm.msg.duplicate", "bad_kind": "hrm.msg.bad_kind",
        "save_failed": "hrm.msg.save_failed"}


def _decorate(user, tasks):
    """The inbox rows a user may see, each with where it is acted on (shared by /hr and /hr/approvals).
    Who / what (core.inbox.describe) is added by the caller, only for the rows it shows."""
    # ---- HR lane D: recruitment / onboarding steps open on their own page ----
    from app.hrm.recruit.common import record_url
    for t in tasks:
        t["open_url"] = record_url(t)
    # ---- end lane D ----
    # ---- HR lane E: appraisal steps open on the review page; p7a titles in the lane's i18n keys ----
    from app.hrm.perf.services import record_url as _hre_url, inbox_visible as _hre_visible
    tasks = _hre_visible(user, tasks)
    for t in tasks:
        t["open_url"] = t["open_url"] or _hre_url(t)
        t["title_key"] = _HRE_TITLES.get(t["process_key"])
    # ---- end lane E ----
    # ---- HR lane F: merit cycles / expense claims open on their own page ----
    from app.hrm.comp.common import decorate_tasks
    decorate_tasks(tasks)
    # ---- end lane F ----
    # ---- HR lane G: an ER case step is listed to its handlers only (never its subject) ----
    from app.hrm.er.services import visible_tasks
    tasks = visible_tasks(user, tasks)
    # ---- end lane G ----
    # ---- HR lane H: a campaign / policy is approved on its page, where its content is shown ----
    for t in tasks:
        t["open_url"] = t["open_url"] or {"p9_campaign": "/hr/campaigns/%d",
                                          "p9_policy": "/hr/policies-admin/versions/%d",
                                          "p23_payroll": "/hr/payroll/runs/%d"}.get(t["process_key"], "")             .replace("%d", str(t["subject_id"])) or None
    # ---- end lane H ----
    return tasks


def _lang(user):
    return user.get("lang_pref") or "en"


@bp.route("/")
@login_required
@permission_required(*HUB_PERMS)
def hub():
    """HR home: the day as a short story, the employee lifecycle ring (the nine USoft processes in seven
    stages), what waits for me, my own corner and the desks. Works without JS (?stage= picks a stage)."""
    from flask import current_app
    from app.db import get_db, utcnow
    from app.hrm import flowmap, desks, home
    from app.hrm.core.inbox import describe
    from app.routes.main import visible_nav_for
    user = current_user()
    lang = _lang(user)
    now = utcnow()
    tasks = _decorate(user, wf.pending_for(user))
    tasks.sort(key=lambda t: (not (t.get("due_at") and t["due_at"] < now), t.get("due_at") or "9999"))
    waiting = describe(user, tasks[:4], lang)
    code_of = {f["keys"][0]: f["code"] for f in flowmap.FLOW}
    for t in waiting:
        t["code"] = code_of.get(t["process_key"])
        t["icon"] = home.ICON_OF.get(t["code"], "users")
        info = t.get("info") or {}       # the person, else the post / candidate the case is about
        t["head"] = ((info.get("emp") or {}).get("name") or next(
            (x for k, x in info.get("parts") or () if not k and x and not str(x).startswith("×")), None))
    en = flowmap._en()
    procs = flowmap.visible(user)
    unscoped = flowmap.unscoped(user)
    counts = None
    if procs and unscoped:
        try:
            counts = flowmap.step_counts([f["keys"][0] for f in procs] + home.other_keys(user))
        except Exception:       # the home page never 500s on the ring; it shows it without numbers
            current_app.logger.exception("hr map counts failed")
            counts = None
    others = []
    if counts is not None:
        try:
            others = home.other_open(user, counts)
        except Exception:
            current_app.logger.exception("hr other requests count failed")
    mine_steps = frozenset((t["process_key"], t["step_key"]) for t in tasks)
    lanes = flowmap.lanes(user, counts, mine_steps, en) if procs else []
    rtl = lang == "ar"
    stages, sel, thread = home.ring(user, lanes, tasks, counts is not None, rtl, request.args.get("stage"))
    home.beads(stages, counts is not None and user_has_permission(user, home.NAMES), rtl, user, lang, now,
               frozenset(t["id"] for t in tasks))
    me = home.me(user)
    mine = home.my_requests(user, en, lang)
    try:
        facts = home.story(user, lang, tasks, unscoped, me if not procs else None)
    except Exception:           # a story that cannot be told is left out, the page still renders
        current_app.logger.exception("hr home story failed")
        facts = []
    role = "mgr" if procs else "emp"
    try:
        cards = home.cards(user)
    except Exception:
        current_app.logger.exception("hr home cards failed")
        cards = []
    T = home.translator(lang)
    return render_template("hrm/hub.html", role=role, cards=cards, pending=len(tasks), late=sum(1 for t in tasks if t.get("due_at") and t["due_at"] < now),
                           waiting=waiting, now=now, facts=facts, hello=home.greeting(user, lang),
                           stages=stages, sel=sel, thread=thread, counted=counts is not None, me=me,
                           journey=home.journey(me) if role == "emp" else None, T=T, mine=mine,
                           plural=lambda n: home.plural(lang, n), fmt_days=home._num,
                           month=lambda p: home._month(T, p), desk_open=home.desk_open(lanes),
                           ago=lambda ts: home.ago(T, lang, ts, now),
                           areas=desks.index(visible_nav_for(user)) if procs else [], others=others, active="hrm_hub")


@bp.route("/approvals")
@login_required
@permission_required(*HUB_PERMS)
def approvals():
    from app.db import utcnow
    from app.hrm.core.inbox import describe      # lane J: who the request is about, what it is, can it be rejected
    from app.hrm.perf.services import CONFIRMS, PROCESS
    user = current_user()
    tasks = _decorate(user, wf.pending_for(user))
    on_list = lambda t: t["process_key"] == PROCESS and t["step_key"] in CONFIRMS         # noqa: E731
    lists = {s: sum(on_list(t) and t["step_key"] == s for t in tasks) for s in CONFIRMS}      # thousands: decided on their own page
    return render_template("hrm/approvals.html", tasks=describe(user, [t for t in tasks if not on_list(t)], _lang(user)), lists=lists,
                           n_tasks=len(tasks), now=utcnow(), active="hrm_inbox")


@bp.route("/d/<key>")
@login_required
@permission_required(*HUB_PERMS)
def desk(key):
    """A sidebar desk link: the first page of that desk this user may open."""
    from app.hrm.desks import SIDEBAR_DESKS, desk_landing
    from app.routes.main import visible_nav_for
    if "hrd_" + key not in SIDEBAR_DESKS:
        abort(404)
    item = desk_landing(visible_nav_for(current_user()), "hrd_" + key)
    if not item:
        abort(403)
    return redirect(url_for(item[3]))


@bp.route("/flow")
@bp.route("/flow/<code>")
@login_required
@permission_required(*HUB_PERMS)
def flow(code=None):
    """One USoft process walked step by step: who acts, signatures, SLAs, reject paths, live counts."""
    from app.hrm import flowmap
    user = current_user()
    vis = flowmap.visible(user)
    if code is None:
        if not vis:
            abort(403)
        unscoped = flowmap.unscoped(user)
        counts = None
        if unscoped:
            try:
                counts = flowmap.step_counts([f["keys"][0] for f in vis])
            except Exception:
                from flask import current_app
                current_app.logger.exception("hr map counts failed")
        mine = frozenset((t["process_key"], t["step_key"]) for t in wf.pending_for(user))
        return render_template("hrm/flow_index.html", lanes=flowmap.lanes(user, counts, mine),
                               scoped=counts is None, active="hrm_hub")
    f = flowmap.BY_CODE.get(code)
    if not f:
        abort(404)
    if f not in vis:
        abort(403)
    pk = f["keys"][0]
    unscoped = flowmap.unscoped(user)
    counts = flowmap.step_counts([pk]) if unscoped else None
    i = vis.index(f)
    start = f.get("start_ep") if f.get("start_ep") and user_has_permission(user, f["start_perms"]) else None
    related = None
    if code in flowmap.RELATED:
        rk, rel_ep, rel_label = flowmap.RELATED[code]
        rc = flowmap.step_counts([rk]) if unscoped else None
        related = {"ep": rel_ep, "label": rel_label, "open": rc.get((rk, None), (0, 0))[0] if rc is not None else None}
    mine = frozenset((t["process_key"], t["step_key"]) for t in wf.pending_for(user) if t["process_key"] == pk)
    return render_template(
        "hrm/flow.html", f=f, cells=flowmap.cells(f, counts, mine), phase_of=flowmap.phase_of(code),
        totals=flowmap.totals(f, counts), done30=(flowmap.done_30([pk]).get(pk, 0) if unscoped else None),
        cases=(flowmap.case_groups(user, pk, _lang(user)) if unscoped else {}),
        prev=vis[i - 1] if i > 0 else None, nxt=vis[i + 1] if i + 1 < len(vis) else None,
        next_flow=flowmap.BY_CODE.get(f["next"]), next_ok=flowmap.BY_CODE.get(f["next"]) in vis,
        can_list=user_has_permission(user, f["list_perms"]), start_ep=start, related=related,
        diffs=flowmap.DIFF_COUNT.get(code, 0), page_steps=flowmap.PAGE_STEPS.get(code),
        can_route=user_has_permission(user, ("hrm_admin_manage", "hrm_core_manage")), active="hrm_hub")


@bp.route("/approvals/<int:task_id>", methods=["POST"])
@login_required
@permission_required(*HUB_PERMS)
def approvals_act(task_id):
    # a step whose evidence, signature, ratings or amounts live on its own page is acted there, never here
    from app.hrm.admin.services import record_guard
    url = record_guard(task_id)
    if url:
        flash("hrm.rec.wf.use_record", "error")
        return redirect(url)
    # the step's own yes/no flags (an unticked box posts nothing = no); act() takes only the step's `sets`
    data = {k: k in request.form for k in request.form.getlist("sets")}
    res = wf.act(task_id, current_user(), request.form.get("decision"), request.form.get("reason"), data)
    if res["ok"]:
        flash("hrm.msg.approved" if request.form.get("decision") == "approve" else "hrm.msg.rejected",
              "success")
    else:
        e = res["error"]          # lanes A/C: workflow hooks veto with their own i18n key (hrm.*)
        from app.routes.hrm_core import say
        flash(_ERR.get(e, say(e) if e.startswith("hrm.") else "hrm.msg.save_failed"), "error")
    return redirect(url_for("hrm.approvals"))


@bp.route("/settings/org", methods=["GET", "POST"])
@login_required
@permission_required("hrm_core_manage")
def settings_org():
    kind = request.values.get("kind") or "departments"
    if kind not in ORG_KINDS:
        abort(404)
    if request.method == "POST":
        row_id = request.form.get("id", type=int)
        ok, err = svc.save_org(kind, request.form, current_user(), row_id)
        flash("hrm.msg.saved" if ok else _ERR.get(err, "hrm.msg.save_failed"), "success" if ok else "error")
        return redirect(url_for("hrm.settings_org", kind=kind))
    org = svc.all_org()
    edit_id = request.args.get("edit", type=int)
    edit = next((r for r in org[kind] if r["id"] == edit_id), None)
    from app.hrm.core.org_ext import missing_names      # lane J: rows still missing a code / Arabic name
    return render_template("hrm/settings_org.html", kind=kind, kinds=ORG_KINDS, org=org,
                           rows=org[kind], edit=edit, missing=missing_names(kind), active="hrm_settings_org")


# ---- HR lane J: inline code / Arabic / Turkish names for rows backfilled from text ----
@bp.route("/settings/org/quick", methods=["POST"])
@login_required
@permission_required("hrm_core_manage")
def settings_org_quick():
    from app.hrm.core.org_ext import quick_names
    kind = request.form.get("kind") if request.form.get("kind") in ORG_KINDS else "departments"
    err = quick_names(kind, request.form.get("id", type=int), request.form, current_user())
    flash(err or "hrm.msg.saved", "error" if err else "success")
    return redirect(url_for("hrm.settings_org", kind=kind))
# ---- end lane J ----
