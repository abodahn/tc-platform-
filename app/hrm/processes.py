"""
The nine company processes from the two USoft workflow decks, as DATA.

Step order, actor and reject target follow HR_RESEARCH/read_pptx-hr.md and
read_pptx-payroll.md, with the plan's section-7 defaults applied:
  * P1.1 'match' (inside the approved MPP and budget) skips the approval chain.
  * P2.1 Personnel Manager approves BEFORE social-insurance registration.
  * P2.2 the 'no exception' path still runs the overtime calculation.
  * P2.3 chain: maker -> payroll manager -> HR manager -> finance budget -> FM/CEO.
  * P2.4 Factory Manager only when 'above_threshold' (hrm_settings).

Step fields (see workflow.py):
  key, assignee, kind ('task' | 'decision'), on_approve (step | 'end'),
  on_reject (None | 'end' | 'notify_end' | 'goto:<step>'), parallel_group,
  sla_hours, requires_signature, condition (workflow.CONDITIONS), end_status,
  sets (context flags this step's actor may set, e.g. ["match"]; nothing else is taken),
  optional (True = skipped when the person it names does not exist or may not take it),
  notify (who a notify_end reject rings: "requester" and/or "subject"; default requester).
A 'task' is work by the assignee (it may still report a negative outcome when it
has on_reject); a 'decision' is an approval gate: the requester can never act on it.
Later phases attach behaviour to these keys; P0 only defines and validates them.
"""


def S(key, assignee, on_approve, kind="task", on_reject=None, **kw):
    d = {"key": key, "assignee": assignee, "kind": kind, "on_approve": on_approve,
         "on_reject": on_reject, "parallel_group": None, "sla_hours": 48,
         "requires_signature": False, "condition": None, "end_status": None}
    d.update(kw)
    return d


HM = "manager_of:subject"   # the hiring / direct manager of the employee concerned

PROCESSES = {
    # 1.1 Employment requisition — requester = the hiring manager
    # v2: the budget check is the HR manager's own work after their decision, not a second decision by
    # the same person; the requester hears when the request is approved
    "p11_requisition": {"version": 2, "title": "Employment requisition", "start": "check", "notify_done": True, "steps": [
        S("check", "role:hr_recruiter", "justify", sla_hours=24, sets=["match"]),
        S("justify", "requester", "recruiter_review", condition="not_match"),
        S("recruiter_review", "role:hr_recruiter", "hr_manager", condition="not_match"),
        S("hr_manager", "role:hr_manager", "budget", "decision", "notify_end", condition="not_match"),
        S("budget", "role:hr_manager", "factory_manager", on_reject="notify_end", condition="not_match"),
        S("factory_manager", "role:factory_manager", "ceo", "decision", "notify_end",
          condition="not_match", requires_signature=True),
        S("ceo", "role:ceo", "end", "decision", "notify_end", condition="not_match",
          requires_signature=True),
    ]},
    # 1.2 Sourcing — requester = the hiring manager of the approved requisition
    "p12_sourcing": {"version": 1, "title": "Sourcing", "start": "plan", "steps": [
        S("plan", "role:hr_recruiter", "source_local", sets=["local_hiring"]),
        S("source_local", "role:hr_recruiter", "source_agency", condition="local_hiring"),
        S("source_agency", "role:hr_recruiter", "screening", condition="not_local_hiring"),
        S("screening", "role:hr_recruiter", "shortlist_review"),
        # rejection = justify and search again (the deck's implicit loop)
        S("shortlist_review", "requester", "schedule_interview", on_reject="goto:source_local"),
        S("schedule_interview", "requester", "end"),
    ]},
    # 1.3 Interviews & selection — fixed order; any 'no' -> apology + candidate DB
    "p13_selection": {"version": 2, "title": "Interviews & selection", "start": "application_form", "steps": [
        S("application_form", "role:hr_recruiter", "initial_interview", on_reject="goto:apology"),
        S("initial_interview", "role:hr_recruiter", "personality_test", on_reject="goto:apology"),
        S("personality_test", "role:hr_od", "technical_interview", on_reject="goto:apology"),
        S("technical_interview", "requester", "final_interview", on_reject="goto:apology"),
        S("final_interview", "role:hr_manager", "job_offer", "decision", "goto:apology"),
        S("job_offer", "role:hr_recruiter", "offer_answer"),
        S("offer_answer", "role:hr_recruiter", "end", on_reject="goto:apology", end_status="hired"),
        S("apology", "role:hr_recruiter", "end", end_status="not_selected"),
    ]},
    # 1.4 Onboarding to day 90 — subject = the new employee
    "p14_onboarding": {"version": 1, "title": "Onboarding to day 90", "start": "welcome_email", "steps": [
        S("welcome_email", "role:hr_recruiter", "doc_review", parallel_group="before_day1"),
        S("email_hiring_manager", "role:hr_recruiter", "doc_review", parallel_group="before_day1"),
        S("email_transport", "role:hr_recruiter", "doc_review", parallel_group="before_day1"),
        S("doc_review", "role:hr_recruiter", "equipment"),             # + facility tour
        S("equipment", "role:it_onboarding", "buddy_plan", parallel_group="day1"),
        S("contract_fingerprint", "role:hr_personnel", "buddy_plan", parallel_group="day1"),
        S("orientation", "role:hr_training", "buddy_plan", parallel_group="day1"),
        S("buddy_plan", HM, "kpis", sla_hours=120),
        S("kpis", "role:hr_od", "training_plan", sla_hours=120),
        S("training_plan", "role:hr_training", "followup_od", sla_hours=120),
        S("followup_od", "role:hr_od", "probation_form", parallel_group="month1_2", sla_hours=1440),
        S("followup_hm", HM, "probation_form", parallel_group="month1_2", sla_hours=1440),
        S("probation_form", "role:hr_recruiter", "hm_decision"),
        S("hm_decision", HM, "inform_employee", "decision", "goto:eval_360"),
        # 360 'Match?' is ambiguous in the deck (plan section 7, owner decision open): read literally
        # Yes -> written dismissal, No -> appeal. Until the owner decides, approve = RETAIN (confirm)
        # and reject = the 360 supports the failing result -> the employee's appeal (never a dismissal
        # without an appeal); the plan page labels the buttons that way (lane D).
        S("eval_360", "role:hr_od", "inform_employee", "decision", "goto:appeal"),
        # a worker without an account: Personnel records the appeal (its form is theirs), not the HR manager
        S("appeal", "subject_employee", "appeal_decision", fallback_role="hr_personnel"),
        S("appeal_decision", HM, "inform_employee", "decision", "goto:dismissal"),
        S("inform_employee", HM, "end", end_status="confirmed"),
        S("dismissal", "role:hr_personnel", "end", end_status="dismissed"),
    ]},
    # 2.1 New employee file — subject = the employee, requester = recruitment
    "p21_employee_file": {"version": 1, "title": "Employee file", "start": "open_file", "steps": [
        S("open_file", "role:hr_personnel", "master_data", sla_hours=24),
        S("master_data", "role:hr_personnel", "docs_check"),
        S("docs_check", "role:hr_personnel", "it_account", on_reject="goto:missing_docs"),
        # the new hire rarely has an account yet: Personnel collects the papers then
        S("missing_docs", "subject_employee", "master_data", fallback_role="hr_personnel"),
        # lane A: IT records fingerprint / card; a linked account is required unless ticked 'no system account'
        S("it_account", "role:it_onboarding", "pm_approval", sets=["no_account"]),
        S("pm_approval", "role:hr_personnel_manager", "social_insurance", "decision", "goto:master_data"),
        S("social_insurance", "role:hr_personnel", "end", end_status="activated"),
    ]},
    # 2.2 Attendance exception / leave / overtime — subject = the employee
    "p22_attendance": {"version": 1, "title": "Attendance, leave & overtime", "start": "capture", "steps": [
        S("capture", "role:hr_ta_officer", "justification", sla_hours=24, sets=["exception"]),
        S("justification", "subject_employee", "manager_review", condition="exception"),
        S("manager_review", HM, "update_records", "decision", "notify_end", condition="exception",
          notify=["requester", "subject"]),                          # deck: notify the employee
        S("update_records", "role:hr_ta_officer", "overtime", condition="exception"),
        S("overtime", "role:hr_ta_officer", "close_cycle"),
        S("close_cycle", "role:hr_ta_officer", "end", end_status="closed"),
    ]},
    # 2.2 (lane B) one employee request: justification / leave / permission. The deck's
    # "Direct Manager reviews"; reject = notify the employee and end. T&A's "update attendance
    # record & leave balance" is the close hook (app/hrm/time/requests.py), not a manual task.
    "p22_request": {"version": 1, "title": "Attendance / leave request", "start": "manager_review", "steps": [
        S("manager_review", HM, "hr_review", "decision", "notify_end", sla_hours=24,
          notify=["requester", "subject"], end_status="approved"),
        S("hr_review", "role:hr_manager", "end", "decision", "notify_end", sla_hours=24,
          condition="leave_above_hr_days", notify=["requester", "subject"], end_status="approved"),
    ]},
    # 2.3 Monthly payroll — subject = the pay period
    "p23_payroll": {"version": 1, "title": "Monthly payroll", "start": "calculate", "steps": [
        S("calculate", "role:payroll_maker", "payroll_manager"),        # gross, deductions, draft
        S("payroll_manager", "role:payroll_manager", "hr_manager", "decision", "goto:calculate",
          requires_signature=True),
        S("hr_manager", "role:hr_manager", "finance_budget", "decision", "goto:calculate",
          requires_signature=True),
        S("finance_budget", "role:finance_payroll", "fm_ceo", "decision", "goto:calculate"),
        S("fm_ceo", "role:factory_manager|ceo", "disburse", "decision", "goto:calculate",
          requires_signature=True),
        S("disburse", "role:finance_payroll", "payslips"),
        S("payslips", "role:payroll_maker", "end", end_status="paid"),
    ]},
    # --- lane C: salary advance / loan (HR package IN-17) feeding P2.3 deductions.
    # requester = the employee (or HR for them), subject = the employee.
    "p23a_advance": {"version": 1, "title": "Salary advance", "start": "manager", "steps": [
        S("manager", HM, "payroll_manager", "decision", "notify_end"),
        S("payroll_manager", "role:payroll_manager", "disburse", "decision", "notify_end",
          requires_signature=True),
        S("disburse", "role:finance_payroll", "end", end_status="disbursed"),
    ]},
    # --- end lane C ---
    # 2.4 Job change — requester = the direct manager, subject = the employee
    "p24_job_change": {"version": 1, "title": "Job change", "start": "eligibility", "steps": [
        S("eligibility", "role:hr_personnel", "hr_manager", "decision", "notify_end"),
        S("hr_manager", "role:hr_manager", "factory_manager", "decision", "goto:eligibility"),
        S("factory_manager", "role:factory_manager", "update_record", "decision", "goto:hr_manager",
          condition="above_threshold", requires_signature=True),
        S("update_record", "role:hr_personnel", "end", end_status="changed"),
    ]},
    # 2.5 End of service — subject = the exit case (context employee_id). v2 (lane A):
    # the deck's "notify departments" is a parallel sign-off, one task per area
    # (app/hrm/exit: each task clears its checklist item, or marks it not applicable).
    # v3: Payroll can send a total something has moved since back to Finance (exit/schema.py gives it to
    # the exits already open).
    "p25_exit": {"version": 3, "title": "End of service", "start": "confirm_lwd", "steps": [
        S("confirm_lwd", HM, "clearance"),
        S("clearance", "role:hr_personnel", "clr_it", sets=["notice_served"]),
        S("clr_it", "role:it_onboarding", "notice_deduction", parallel_group="clearance_depts",
          sets=["not_applicable"]),
        S("clr_assets", "role:hr_personnel", "notice_deduction", parallel_group="clearance_depts",
          sets=["not_applicable"]),
        S("clr_finance", "role:finance_payroll", "notice_deduction", parallel_group="clearance_depts",
          sets=["not_applicable"]),
        S("clr_production", HM, "notice_deduction", parallel_group="clearance_depts",
          sets=["not_applicable"]),
        S("clr_hr", "role:hr_personnel", "notice_deduction", parallel_group="clearance_depts",
          sets=["not_applicable"]),
        S("notice_deduction", "role:finance_payroll", "settlement", condition="not_notice_served"),
        S("settlement", "role:finance_payroll", "assets_access"),
        S("assets_access", "role:hr_personnel", "hr_manager"),
        S("hr_manager", "role:hr_manager", "final_payment", "decision", "goto:settlement"),
        S("final_payment", "role:payroll_maker", "end", on_reject="goto:settlement", end_status="exit_completed"),
    ]},
}

# ---- HR lane F: merit cycle (subject = the comp cycle) and expense claim (subject = the employee) ----
PROCESSES.update({
    # requester = the HR compensation officer who sends the cycle for approval. The FM step uses
    # the owner's P2.4 rule (workflow 'above_threshold' on the cycle's largest raise %); 'apply'
    # writes the effective-dated hrm_salaries rows (app/hrm/comp/services.py hooks).
    "pf_comp_cycle": {"version": 1, "title": "Merit review cycle", "start": "hr_review", "steps": [
        S("hr_review", "role:hr_manager", "factory_manager", "decision", "notify_end", sla_hours=72),
        S("factory_manager", "role:factory_manager", "apply", "decision", "goto:hr_review",
          condition="above_threshold", requires_signature=True, sla_hours=72),
        # send back = HR review again (re-read salaries / leave someone out) when the apply refuses
        S("apply", "role:hr_manager", "end", on_reject="goto:hr_review", end_status="applied"),
    ]},
    # requester = the employee; direct manager, then finance (app/hrm/expenses/services.py hooks)
    "pf_exp_claim": {"version": 1, "title": "Expense claim", "start": "manager", "steps": [
        S("manager", HM, "finance", "decision", "notify_end", notify=["requester", "subject"]),
        S("finance", "role:finance_payroll", "end", "decision", "notify_end", sla_hours=72,
          notify=["requester", "subject"], end_status="approved"),
    ]},
})
# ---- end lane F ----


# --- lane E: performance appraisal + training request (app/hrm/perf, app/hrm/learn) ---
# p7a_appraisal — subject = the employee, one instance per review. The steps' evidence gates
# (ratings entered, calibration note, SoD) are PRE_HOOKS in app/hrm/perf/services.py; the
# employee's acknowledgement / appeal after sign-off is a record action, not an engine step.
# v2: the supervisor's own manager confirms a worker's marks before HR. v3: the factory manager approves what HR
# reviewed, before the HR manager signs. The appraisals already open get both (perf/schema.py upgrade_open).
PROCESSES["p7a_appraisal"] = {"version": 3, "title": "Performance appraisal", "start": "self_review", "steps": [
    S("self_review", "subject_employee", "manager_review", condition="perf_self_review",
      fallback_role="hr_od", sla_hours=336),
    S("manager_review", HM, "manager_confirm", fallback_role="hr_od", sla_hours=336),
    S("manager_confirm", "manager_above:subject", "calibration", "decision", "goto:manager_review", sla_hours=168,
      optional=True),
    S("calibration", "role:hr_od|hr_manager", "fm_approval", "decision", "goto:manager_review", sla_hours=168),
    S("fm_approval", "role:factory_manager", "hr_signoff", "decision", "goto:calibration", sla_hours=168, optional=True),
    S("hr_signoff", "role:hr_manager", "end", "decision", "goto:calibration", requires_signature=True,
      end_status="signed_off"),
]}
# p7a_training — subject = the training request (context employee_id). The deck's manager
# approval, then the training department; a rejection tells the employee and ends.
PROCESSES["p7a_training"] = {"version": 1, "title": "Training request", "start": "manager", "steps": [
    S("manager", HM, "training", "decision", "notify_end", sla_hours=72, notify=["requester", "subject"]),
    S("training", "role:hr_training|hr_manager", "end", "decision", "notify_end", sla_hours=72,
      notify=["requester", "subject"], end_status="approved"),
]}
# --- end lane E ---
# ---- HR lane G: employee-relations case + appeal (HR package, no USoft deck). subject = the case
# (subject_type 'er_case', context employee_id = the worker, so they never decide it). The due-process
# gates and the decision itself live in app/hrm/er/services.py (PRE_HOOKS / HOOKS).
PROCESSES["p8_er_case"] = {"version": 1, "title": "Employee relations case", "start": "investigate", "steps": [
    # reject = 'no case to answer': closed with no action (reason required)
    S("investigate", "role:hr_er_specialist|hr_manager", "decide", on_reject="end", sla_hours=240),
    # send back = investigate further; the investigator never signs (written waiver only)
    S("decide", "role:hr_manager", "end", "decision", "goto:investigate", sla_hours=72, end_status="decided"),
]}
PROCESSES["p8_er_appeal"] = {"version": 1, "title": "Employee relations appeal", "start": "appeal_review", "steps": [
    # heard by someone who did not decide, own or investigate the case (impartiality bar, no waiver)
    S("appeal_review", "role:hr_manager|factory_manager", "end", "decision", sla_hours=120,
      end_status="appeal_decided"),
]}
# ---- end lane G ----
# ---- HR lane H: communication (HR package communications + policies). requester = the author;
# the HR Manager approves (never the author: the engine blocks the requester on a decision);
# the Factory Manager may approve too, so an item written by the only HR Manager is not stuck.
# A rejection returns the item to draft (app/hrm/engage/services.py ON_CLOSE hook).
PROCESSES["p9_campaign"] = {"version": 2, "title": "Campaign publication", "start": "approve", "steps": [
    S("approve", "role:hr_manager|factory_manager", "end", "decision", "notify_end", sla_hours=24,
      end_status="approved"),
]}
PROCESSES["p9_policy"] = {"version": 2, "title": "Policy version publication", "start": "approve", "steps": [
    S("approve", "role:hr_manager|factory_manager", "end", "decision", "notify_end", sla_hours=48,
      end_status="published"),
]}
# ---- end lane H ----
# --- HR lane I: business travel (HR package travel module) — subject 'travel', context employee_id.
# Owner brief: manager + HR approval; the travel desk then books the itinerary (app/hrm/travel:
# the booking step needs at least one itinerary leg; the close hook sets the request status).
# v2: the travel desk can close a trip that cannot be booked (no flights, visa refused): reject ends it.
PROCESSES["trv_travel"] = {"version": 2, "title": "Business travel", "start": "manager", "steps": [
    S("manager", HM, "hr", "decision", "notify_end", sla_hours=24, notify=["requester", "subject"]),
    S("hr", "role:hr_manager", "booking", "decision", "notify_end", sla_hours=24, notify=["requester", "subject"]),
    S("booking", "role:hr_travel_coordinator|hr_personnel", "end", "task", "notify_end", sla_hours=72,
      end_status="booked", notify=["requester", "subject"]),
]}
# --- end lane I ---


def validate(definition):
    """List of problems (empty = valid): every target exists, every assignee /
    condition / kind is known, parallel members agree on where they go next,
    and from every step reachable from the start 'end' can still be reached."""
    from .workflow import CONDITIONS
    errs = []
    steps = {s["key"]: s for s in definition["steps"]}
    if len(steps) != len(definition["steps"]):
        errs.append("duplicate step key")
    if definition.get("start") not in steps:
        errs.append("start step missing")

    def targets(s):
        out = [s["on_approve"]]
        r = s.get("on_reject")
        if r and r.startswith("goto:"):
            out.append(r[5:])
        return out

    for s in steps.values():
        a = s["assignee"]
        if not (a in ("requester", "subject_employee", "manager_of:requester", "manager_of:subject", "manager_above:subject")
                or (a.startswith("role:") and all(a[5:].split("|")))):
            errs.append(f"{s['key']}: bad assignee {a}")
        if s["kind"] not in ("task", "decision"):
            errs.append(f"{s['key']}: bad kind")
        if set(s.get("notify") or ()) - {"requester", "subject"}:
            errs.append(f"{s['key']}: bad notify {s['notify']}")
        if s.get("condition") and s["condition"] not in CONDITIONS:
            errs.append(f"{s['key']}: unknown condition {s['condition']}")
        r = s.get("on_reject")
        if r not in (None, "end", "notify_end") and not (r or "").startswith("goto:"):
            errs.append(f"{s['key']}: bad on_reject {r}")
        for t in targets(s):
            if t != "end" and t not in steps:
                errs.append(f"{s['key']}: target {t} does not exist")
        g = s.get("parallel_group")
        if g:
            nxt = {m["on_approve"] for m in steps.values() if m.get("parallel_group") == g}
            if len(nxt) != 1:
                errs.append(f"group {g}: members disagree on on_approve")
    if errs:
        return errs
    seen, todo = set(), [definition["start"]]
    while todo:
        k = todo.pop()
        if k == "end" or k in seen:
            continue
        seen.add(k)
        todo.extend(targets(steps[k]))
    ends = {"end"}
    changed = True
    while changed:                     # fixpoint: steps that can reach 'end'
        changed = False
        for k in seen - ends:
            s = steps[k]
            # rejects that end the instance are a way out too
            if any(t in ends for t in targets(s)) or s.get("on_reject") in ("end", "notify_end"):
                ends.add(k)
                changed = True
    errs += [f"{k}: cannot reach end" for k in sorted(seen - ends)]
    return errs


def validate_all():
    return {k: validate(d) for k, d in PROCESSES.items()}
