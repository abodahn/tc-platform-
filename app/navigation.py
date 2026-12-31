"""
TC Platform — sidebar navigation definition.

Item: (key, i18n_key, icon, endpoint, permission[, band]).
The optional 6th element groups items under a small label INSIDE a section.

WHY IT IS SHAPED THIS WAY

Fourteen collapsed section headers plus one open section of nineteen flat rows is
about thirty rows on screen at rest, which is the "too long" problem. So there
are now EIGHT top-level domains, and the big ones carry visible sub-bands.

Bands are a property of the ITEMS, not a separate list, which matters: the
permission filter runs per item, so a band whose every item is hidden from a
user simply never appears. A parallel list of headings would leave orphan labels
above nothing for scope-restricted users.

ORDER IS THE FLOW OF A GARMENT ORDER:

    design it -> sell and plan it -> buy for it -> make it -> ship it

then the functions that keep that running (maintenance, people), then the layers
that watch it, then govern and administer it. Materials sits ABOVE the floor
that consumes it. A supervisor reading top to bottom walks the factory in the
order the work happens.

TWO RULES, learned from the mess this replaces:

  1. ONE NAME PER JOB. "Quality" and "AI Insights" each appeared twice under
     different sections, and "Reports Center"/"Reports Centre" were two different
     pages one letter apart. The sidebar has a filter box, which flattens
     sections, so identical names are genuinely ambiguous and not just untidy.
  2. Smart Factory is ONE entry, not thirteen. Its sub-pages duplicated the
     native modules and are reachable from its own command center.
"""
from app.hrm.constants import HUB_PERMS
from app.hrm.desks import (DESK_PEOPLE, DESK_TIME, DESK_PAY, DESK_HIRING, DESK_GROWTH, DESK_REL,
                            DESK_SETUP)

def _gio_items():
    from app.gio.constants import GROUP_ORDER
    from app.gio.core import _collect
    tiles = sorted(_collect("TILES"), key=lambda t: GROUP_ORDER.index(t["group"]) if t["group"] in GROUP_ORDER
                   else len(GROUP_ORDER))
    items = [("gio", "nav.gio_home", "grid", "gio.index", "gio_view", "gio.group.floor")]
    items += [("gio_%s_%s" % (t["lane"], t["key"]), t["i18n"], t.get("icon") or "grid", t["endpoint"],
               t.get("perm") or "gio_view", "gio.group." + t["group"]) for t in tiles]
    items.append(("gio_guide", "nav.gio_guide", "book", "gio.guide", "gio_view", "gio.group.setup"))
    items.append(("gio_setup", "nav.gio_setup", "settings", "gio.setup", "gio_manage", "gio.group.setup"))
    return items


NAV = [
    # ---- Where a shift starts -----------------------------------------
    {"section": "nav.g_home", "items": [
        ("command_center", "nav.command_center", "grid", "main.dashboard", "view_dashboard"),
        ("my_work", "nav.my_work", "check", "main.my_work", "open_module"),
        ("calls", "nav.calls", "phone", "calls.history", "open_module"),
        ("chat", "nav.chat", "chat", "chat.inbox", "open_module"),
        ("launcher", "nav.launcher", "apps", "main.launcher", "open_module"),
    ]},

    # ---- What we promised a client, and whether it pays ---------------
    {"section": "nav.g_orders", "items": [
        ("plm", "nav.plm", "book", "plm.index", "plm_view", "nav.b_product"),
        ("plm_styles", "nav.plm_styles", "kanban", "plm.styles", "plm_view", "nav.b_product"),
        ("orders", "nav.orders", "boxes", "orders.index", "view_dashboard", "nav.b_order"),
        ("orders_tna", "nav.orders_tna", "clock", "orders.tna", "view_dashboard", "nav.b_order"),
        ("planning", "nav.planning_board", "target", "planning.index", "pln_view", "nav.b_plan"),
        ("pln_lines", "nav.pln_lines", "factory", "planning.lines", "pln_view", "nav.b_plan"),
        ("costing", "nav.costing", "wallet", "costing.index", "cost_view", "nav.b_money"),
        ("cost_orders", "nav.cost_orders", "chart", "costing.orders", "cost_view", "nav.b_money"),
    ]},

    # ---- Buying for it ------------------------------------------------
    {"section": "nav.procurement_cycle", "items": [
        ("procurement", "nav.proc_home", "cart", "approvals.index", "proc_view", "nav.b_requests"),
        ("proc_new", "nav.proc_new", "report", "approvals.new", "proc_create", "nav.b_requests"),
        ("proc_list", "nav.proc_list", "kanban", "approvals.listing", "proc_view", "nav.b_requests"),
        # Sits with the requests, not under Insight: "who is sitting on my PR" is
        # something a buyer acts on this morning, not something they report on.
        ("proc_aging", "aging.nav", "clock", "proc_aging.index", "proc_view", "nav.b_requests"),
        ("proc_deliveries", "proc.delivery.late_nav", "clock", "approvals.deliveries", "proc_view", "nav.b_requests"),
        # Everyone with procurement view; a plain requester sees their own orders only.
        ("proc_on_the_way", "otw.nav", "map", "approvals.on_the_way", "proc_view", "nav.b_requests"),
        # DOAM §3.4 — the register that makes "...or agreed forecast" real.
        ("proc_forecasts", "nav.proc_forecasts", "target", "approvals.forecasts", "proc_view", "nav.b_requests"),
        ("proc_item_requests", "nir.queue", "boxes", "approvals.item_requests", "proc_purchasing", "nav.b_requests"),
        # A typed line nobody can act on is how the item master decays. This
        # sits next to the new-item queue because it is the same decision.
        ("proc_off_cat", "offc.nav", "report", "approvals.off_catalogue", "proc_purchasing", "nav.b_requests"),
        # The store maintains the item master, so this sits with the requests the
        # store already works from rather than behind the admin import screen.
        ("proc_items", "items.nav", "boxes", "approvals.items", "proc_catalogue", "nav.b_requests"),
        ("proc_vendors", "nav.proc_vendors", "users", "approvals.vendors", "proc_view", "nav.b_suppliers"),
        ("proc_agreements", "proc.imports.nav", "book", "approvals.agreements", "proc_view", "nav.b_suppliers"),
        ("proc_budgets", "nav.proc_budgets", "wallet", "approvals.budgets", "proc_view", "nav.b_suppliers"),
        ("proc_delegations", "nav.proc_delegations", "users", "approvals.delegations", "proc_view", "nav.b_suppliers"),
        ("proc_analytics", "nav.proc_analytics", "chart", "approvals.analytics", "proc_view", "nav.b_insight"),
        # Every order number's life cycle; a plain requester sees their own, money per row.
        ("proc_prpo", "proc.prpo.nav", "report", "approvals.pr_vs_po", "proc_view", "nav.b_insight"),
        # Management only: never an ordinary signer's menu (or bell, or My Work).
        # Time-in-stage is management data (owner rule): super_admin ("*") and proc_admin only.
        ("proc_bottleneck", "bn.nav", "chart", "proc_bottleneck.index", "proc_admin", "nav.b_insight"),
        # Every late approval and late delivery with its item lines; same rule (time-in-stage).
        ("proc_overdue", "proc.analytics.ovd.title", "alert", "approvals.analytics_overdue", "proc_admin", "nav.b_insight"),
        ("proc_fastsign", "fastsign.nav", "clock", "approvals.fastsign_report", ("proc_pay", "proc_admin"), "nav.b_insight"),
        ("proc_savings", "sav.nav", "wallet", "approvals.savings", ("proc_pay", "proc_admin"), "nav.b_insight"),
        ("proc_itemlife", "proc.itemlife.nav", "clock", "approvals.item_life", "proc_view", "nav.b_insight"),
        # Finance / management / warehouse (no prices) and mapped department managers;
        # routes.main hides it from everyone else (monthly_report.nav_hidden).
        ("proc_monthly", "mrep.nav", "report", "approvals.monthly_report", "proc_view", "nav.b_insight"),
        ("proc_workflow", "nav.proc_workflow", "map", "approvals.workflow", "proc_view", "nav.b_setup"),
        ("proc_guide", "nav.proc_guide", "book", "approvals.guide", "proc_view", "nav.b_setup"),
        ("proc_settings", "nav.proc_settings", "settings", "approvals.settings", "proc_admin", "nav.b_setup"),
        ("proc_itemctl", "nav.proc_itemctl", "users", "approvals.itemctl_settings", "proc_admin", "nav.b_setup"),
    ]},

    # ---- Making it. Material in, then cut, sew, wash, inspect, ship ---
    {"section": "nav.g_factory", "items": [
        ("warehouse", "nav.warehouse", "server", "warehouse.index", "wh_view", "nav.b_materials"),
        # The store's door to the orders waiting for goods (the open-orders list, rows -> receive form).
        ("wh_receiving", "proc.delivery.recv_nav", "boxes", "approvals.deliveries", "proc_receive", "nav.b_materials"),
        ("wh_rolls", "nav.wh_rolls", "boxes", "warehouse.rolls", "wh_view", "nav.b_materials"),
        ("wh_fg", "nav.wh_fg", "kanban", "warehouse.fg", "wh_view", "nav.b_materials"),
        ("cutroom", "nav.cutroom", "target", "cutroom.index", "cut_view", "nav.b_make"),
        ("mes", "nav.mes", "activity", "mes.index", "mes_view", "nav.b_make"),
        ("mes_board", "nav.mes_board", "grid", "mes.board", "mes_view", "nav.b_make"),
        ("mes_bundles", "nav.mes_bundles", "boxes", "mes.bundles", "mes_view", "nav.b_make"),
        ("wash", "nav.wash", "refresh", "wash.index", "wsh_view", "nav.b_make"),
        ("quality", "nav.quality", "check", "quality.index", "qc_view", "nav.b_make"),
        ("production", "nav.production", "factory", "production.index", "open_module", "nav.b_make"),
        ("shipping", "nav.shipping", "cart", "shipping.index", "shp_view", "nav.b_out"),
        ("trace", "nav.trace", "map", "trace.index", "trc_view", "nav.b_out"),
    ]},

    # ---- Garments IO: the floor system, its own section ----------------
    # Built from the lanes' TILES (one list feeds the hub and the sidebar), banded
    # by hub group; each row carries the tile's own permission, so a line
    # supervisor sees the scan pages and an inspector the quality ones.
    {"section": "nav.g_gio", "items": _gio_items()},

    # ---- Keeping it running. Nineteen items, so they are banded -------
    {"section": "nav.maintenance", "items": [
        ("maint_floor", "nav.maint_floor", "target", "maintenance.floor", "maint_view", "nav.b_today"),
        ("maint_dashboard", "nav.maint_dashboard", "grid", "maintenance.dashboard", "maint_view", "nav.b_today"),
        ("maint_new", "nav.maint_new", "report", "maintenance.ticket_new", "maint_ticket_create", "nav.b_today"),
        ("maint_tickets", "nav.maint_tickets", "kanban", "maintenance.tickets", "maint_view", "nav.b_today"),
        ("maint_pm", "nav.maint_pm", "refresh", "maintenance.pm", "maint_view", "nav.b_planned"),
        ("maint_calendar", "nav.maint_calendar", "clock", "maintenance.calendar", "maint_view", "nav.b_planned"),
        # The engineering justification comes BEFORE a requisition exists, so it
        # leads the parts band (DOAM §6).
        ("maint_ejr", "nav.maint_ejr", "shield", "maintenance.justifications", "maint_view", "nav.b_parts"),
        ("maint_spares", "nav.maint_spares", "boxes", "maintenance.spares", "maint_view", "nav.b_parts"),
        ("maint_stock", "nav.maint_stock", "server", "maintenance.stock", "maint_view", "nav.b_parts"),
        ("maint_requests", "nav.maint_requests", "cart", "maintenance.requests", "maint_view", "nav.b_parts"),
        ("maint_approvals", "nav.maint_approvals", "check", "maintenance.approvals", "maint_approve", "nav.b_parts"),
        ("maint_preorders", "pp.nav", "sparkles", "maintenance.preorders", "maint_approve", "nav.b_parts"),
        ("maint_machines", "nav.maint_machines", "factory", "maintenance.machines", "maint_view", "nav.b_assets"),
        ("maint_locations", "nav.maint_locations", "map", "maintenance.locations", "maint_view", "nav.b_assets"),
        ("maint_needle", "nav.maint_needle", "wallet", "maintenance.needle_costs", "maint_view", "nav.b_assets"),
        ("maint_labels", "mf.nav_labels", "qr", "maintenance.labels", "maint_view", "nav.b_assets"),
        ("maint_heatmap", "mt2f.nav", "map", "maintenance.heatmap", "maint_view", "nav.b_insight"),
        ("maint_ai", "nav.maint_ai", "sparkles", "maintenance.ai_insights", "maint_view", "nav.b_insight"),
        ("maint_reports", "nav.maint_reports", "chart", "maintenance.reports", "maint_view", "nav.b_insight"),
        ("maint_insights", "mf.nav_insights", "trend", "maintenance.insights", "maint_view", "nav.b_insight"),
        ("maint_workflow", "nav.maint_workflow", "map", "maintenance.workflow", "maint_view", "nav.b_setup"),
        ("maint_import", "nav.maint_import", "boxes", "maintenance.import_page", "maint_admin", "nav.b_setup"),
        ("maint_settings", "nav.maint_settings", "settings", "maintenance.settings", "maint_admin", "nav.b_setup"),
    ]},

    # ---- The people who do the work ----------------------------------
    {"section": "nav.hr", "items": [
        # perm = HUB_PERMS: any HR grant, or an employee link (hrm_self, added in security.user_permissions)
        ("hrm_hub", "nav.hrm_hub", "users", "hrm.hub", HUB_PERMS, "nav.b_workforce"),
        # --- HR desks: the short sidebar (HR_SIDEBAR); every other HR entry stays here, quiet ---
        ("hrm_inbox", "nav.hrm_inbox", "check", "hrm.approvals", HUB_PERMS, None),
        ("hrd_people", "hrm.desk.people", "users", "hrm.desk", DESK_PEOPLE, "nav.hr_desks"),
        ("hrd_time", "hrm.desk.time", "clock", "hrm.desk", DESK_TIME, "nav.hr_desks"),
        ("hrd_payroll", "hrm.desk.payroll", "wallet", "hrm.desk", DESK_PAY, "nav.hr_desks"),
        ("hrd_hiring", "hrm.desk.hiring", "rocket", "hrm.desk", DESK_HIRING, "nav.hr_desks"),
        ("hrd_growth", "hrm.desk.growth", "trend", "hrm.desk", DESK_GROWTH, "nav.hr_desks"),
        ("hrd_relations", "hrm.desk.relations", "shield", "hrm.desk", DESK_REL, "nav.hr_desks"),
        ("hrd_setup", "hrm.desk.setup", "settings", "hrm.desk", DESK_SETUP, "nav.hr_desks"),
        ("hrm_settings_org", "hrm.core.nav.settings_org", "grid", "hrm.settings_org", "hrm_core_manage", None),
        # --- lane B: time & leave (self-service, direct manager, T&A) ---
        ("hrm_me_attendance", "hrm.time.nav.my_attendance", "clock", "hrm_time.me_attendance", "hrm_self", "hrm.time.nav.b_me"),
        ("hrm_me_leave", "hrm.time.nav.my_leave", "book", "hrm_time.me_leave", "hrm_self", "hrm.time.nav.b_me"),
        ("hrm_me_requests", "hrm.time.nav.my_requests", "report", "hrm_time.my_requests", "hrm_self", "hrm.time.nav.b_me"),
        ("hrm_team", "hrm.time.nav.team", "users", "hrm_time.team", "hrm_self", "hrm.time.nav.b_me"),
        ("hrm_time_console", "hrm.time.nav.console", "check", "hrm_time.console", "hrm_time_view", "hrm.time.nav.b_time"),
        ("hrm_time_roster", "hrm.time.nav.roster", "grid", "hrm_time.roster", "hrm_time_view", "hrm.time.nav.b_time"),
        ("hrm_time_overtime", "hrm.time.nav.overtime", "trend", "hrm_time.overtime", "hrm_time_view", "hrm.time.nav.b_time"),
        ("hrm_time_periods", "hrm.time.nav.periods", "wallet", "hrm_time.periods", "hrm_time_view", "hrm.time.nav.b_time"),
        ("hrm_time_devices", "hrm.time.nav.devices", "server", "hrm_time.devices", "hrm_time_view", "hrm.time.nav.b_time"),
        ("hrm_time_leave_admin", "hrm.time.nav.leave_admin", "settings", "hrm_time.leave_admin", "hrm_time_view", "hrm.time.nav.b_time"),
        # --- end lane B ---
        ("people", "nav.people", "users", "people.index", "ppl_view", "nav.b_workforce"),
        ("ppl_attendance", "nav.ppl_attendance", "check", "people.attendance", "ppl_view", "nav.b_workforce"),
        ("ppl_leave", "nav.ppl_leave", "clock", "people.leave", "ppl_view", "nav.b_workforce"),
        ("ppl_skills", "nav.ppl_skills", "trend", "people.skills", "ppl_view", "nav.b_workforce"),
        # --- lane C: payroll (P2.3) + the employee's own payslips ---
        ("hrm_payroll", "hrm.pay.nav.payroll", "wallet", "hrm_pay.payroll_index",
         ("hrm_payroll_view", "hrm_payroll_manage", "hrm_payroll_approve"), "hrm.pay.nav.band"),
        ("hrm_my_payslips", "hrm.pay.nav.my_payslips", "wallet", "hrm_pay.my_payslips", "hrm_self",
         "hrm.pay.nav.band"),
        # --- end lane C ---
        ("prob_dashboard", "nav.prob_dashboard", "grid", "probation.dashboard", "prob_view", "nav.b_probation"),
        ("prob_mine", "nav.prob_mine", "check", "probation.mine", "prob_view", "nav.b_probation"),
        ("prob_cases", "nav.prob_cases", "users", "probation.cases", "prob_view", "nav.b_probation"),
        ("prob_initiate", "nav.prob_initiate", "report", "probation.initiate", "prob_hr_review", "nav.b_probation"),
        ("prob_review", "nav.prob_review", "check", "probation.review", "prob_hr_review", "nav.b_probation"),
        ("prob_reminders", "nav.prob_reminders", "clock", "probation.reminders", "prob_hr_review", "nav.b_probation"),
        ("prob_reports", "nav.prob_reports", "chart", "probation.reports", "prob_reports", "nav.b_probation"),
        ("prob_import", "nav.prob_import", "boxes", "probation.import_data", "prob_import", "nav.b_setup"),
        ("prob_settings", "nav.prob_settings", "settings", "probation.settings", "prob_admin", "nav.b_setup"),
    ]},

    # ---- Watching all of it. Smart Factory is ONE door here ----------
    {"section": "nav.intelligence", "items": [
        ("ai_center", "nav.ai_center", "sparkles", "intelligence.command_center", "view_dashboard"),
        ("ai_alerts", "nav.ai_alerts", "alert", "intelligence.alerts", "view_dashboard"),
        ("ai_breakdown", "nav.ai_breakdown", "chart", "intelligence.breakdown", "view_dashboard"),
        ("ai_assistant", "nav.ai_assistant", "robot", "intelligence.assistant", "view_dashboard"),
        ("bi", "nav.bi", "chart", "bi.index", "open_module"),
        ("sf_cc", "nav.smart_factory", "cpu", "smartfactory.command_center", "view_dashboard"),
        ("ai_reports", "nav.ai_reports", "report", "intelligence.reports", "view_dashboard"),
        ("ai_settings", "nav.ai_settings", "settings", "intelligence.settings", "access_admin"),
    ]},

    # ---- The other systems, proving we run it properly, and admin ----
    {"section": "nav.g_systems", "items": [
        ("itsm", "nav.service_desk", "headset", "main.module", "open_module", "nav.b_connected"),
        ("assets", "nav.assets", "boxes", "main.module", "open_module", "nav.b_connected"),
        ("monitoring", "nav.monitoring", "activity", "main.module", "open_module", "nav.b_connected"),
        ("commandtrack", "nav.work", "kanban", "main.module", "open_module", "nav.b_connected"),
        ("registry", "nav.registry", "users", "main.registry", "open_module", "nav.b_connected"),
        ("compliance", "nav.compliance", "shield", "compliance.index", "cmp_view", "nav.b_compliance"),
        ("cmp_audits", "nav.cmp_audits", "check", "compliance.audits", "cmp_view", "nav.b_compliance"),
        ("cmp_certs", "nav.cmp_certs", "book", "compliance.certs", "cmp_view", "nav.b_compliance"),
        ("governance", "nav.governance", "map", "governance.index", "access_admin", "nav.b_compliance"),
        # The two report pages are NOT duplicates and are named for what each
        # holds: the hub is where every module registers its own reports;
        # "Platform Reports" owns the audit log, users, notifications,
        # maintenance and production.
        ("reporting", "nav.reporting", "chart", "reports_hub.hub", "view_reports", "nav.b_reports"),
        ("reports", "nav.reports", "report", "main.reports", "view_reports", "nav.b_reports"),
        ("health", "nav.health", "pulse", "main.health", "view_system_health", "nav.b_system"),
        ("roadmap", "nav.roadmap", "map", "main.roadmap", "view_dashboard", "nav.b_system"),
        ("admin", "nav.admin_center", "settings", "admin.index", "access_admin", "nav.b_admin"),
        ("registrations", "nav.registrations", "users", "admin.registrations", "users_view", "nav.b_admin"),
        ("garamento_kb", "nav.garamento_kb", "book", "admin.garamento", "access_admin", "nav.b_admin"),
    ]},

    # ---- NOT RENDERED IN THE SIDEBAR ---------------------------------
    # Every item below is in WIP_KEYS, so the sidebar filters this section to
    # empty and drops it. They stay declared on purpose: the module dispatcher
    # and the App Launcher (which reads the `systems` table) still serve them,
    # and keeping them listed means WIP_KEYS has something to point at. Move an
    # item into a real section the day it is built.
    {"section": "nav.services", "items": [
        ("ai_hub", "nav.ai_hub", "sparkles", "main.module", "open_module"),
        ("finance", "nav.finance", "wallet", "main.module", "open_module"),
        ("automation", "nav.automation", "robot", "main.module", "open_module"),
        ("hr", "nav.hr_services", "users", "main.module", "open_module"),
        ("saplite", "nav.saplite", "server", "main.module", "open_module"),
        ("kb", "nav.kb", "book", "main.module", "open_module"),
    ]},
]

# --- HR lane A: employee file, self-service, job change, end of service (after the hub) ---
_HRA_EDIT = ("hrm_core_manage", "hrm_changes_manage")
_HRA_ITEMS = [
    ("hrm_me", "hrm.core.nav.me", "user", "hrm_core.me", HUB_PERMS, "nav.b_workforce"),
    ("hrm_directory", "hrm.core.nav.directory", "search", "hrm_core.directory", ("hrm_self", "hrm_core_view"), "nav.b_workforce"),
    ("hrm_org", "hrm.core.nav.org", "map", "hrm_core.org", ("hrm_self", "hrm_core_view"), "nav.b_workforce"),
    ("hrm_employees", "hrm.core.nav.employees", "users", "hrm_core.employees", ("hrm_core_view",) + _HRA_EDIT, "nav.b_workforce"),
    ("hrm_contracts", "hrm.core.nav.contracts", "book", "hrm_core.contracts", "hrm_core_view", "nav.b_workforce"),
    ("hrm_changes", "hrm.core.nav.changes", "trend", "hrm_changes.changes", ("hrm_changes_view", "hrm_changes_manage", "hrm_changes_approve"), "nav.b_workforce"),
    ("hrm_exits", "hrm.core.nav.exits", "logout", "hrm_exit.exits", ("hrm_exit_view", "hrm_exit_manage"), "nav.b_workforce"),
    ("hrm_import", "hrm.core.nav.import", "boxes", "hrm_core.import_page", _HRA_EDIT, "nav.b_setup"),
    ("hrm_confirm", "hrm.core.nav.confirm", "check", "hrm_core.confirmations", ("hrm_pay_amounts_view", "hrm_changes_approve"), "nav.b_setup"),
    ("hrm_links", "hrm.core.nav.links", "user", "hrm_core.links", "hrm_core_manage", "nav.b_setup"),
    ("hrm_readiness", "hrm.core.nav.readiness", "check", "hrm_core.readiness", ("hrm_core_manage", "hrm_admin_manage"), "nav.b_setup"),
    ("hrm_rules", "hrm.core.nav.rules", "settings", "hrm_core.rules", "hrm_core_manage", "nav.b_setup"),
    ("hrm_doc_types", "hrm.core.nav.doc_types", "book", "hrm_core.doc_types", "hrm_core_manage", "nav.b_setup"),
]
for _sec in NAV:
    if _sec["section"] == "nav.hr":
        _i = next(n for n, it in enumerate(_sec["items"]) if it[0] == "hrm_hub") + 1
        _sec["items"][_i:_i] = _HRA_ITEMS
# --- end HR lane A ---
# ---- HR lane D: recruitment + onboarding entries, placed before the probation band ----
for _sec in NAV:
    if _sec["section"] == "nav.hr":
        _at = next((n for n, it in enumerate(_sec["items"]) if it[0] == "prob_dashboard"), len(_sec["items"]))
        _sec["items"][_at:_at] = [
            ("hrm_rec", "hrm.rec.nav.home", "report", "hrm_recruit.analytics", "hrm_recruit_view", "hrm.rec.band"),
            ("hrm_rec_req", "hrm.rec.nav.requisitions", "check", "hrm_recruit.requisitions", "hrm_recruit_view", "hrm.rec.band"),
            ("hrm_rec_cand", "hrm.rec.nav.candidates", "users", "hrm_recruit.candidates", "hrm_recruit_view", "hrm.rec.band"),
            ("hrm_rec_pools", "hrm.rec.tab.pools", "users", "hrm_recruit.pools", "hrm_recruit_view", "hrm.rec.band"),
            ("hrm_rec_board", "hrm.rec.nav.board", "grid", "hrm_recruit.board", "hrm_recruit_view", "hrm.rec.band"),
            ("hrm_rec_iv", "hrm.rec.nav.interviews", "clock", "hrm_recruit.interviews", "hrm_recruit_view", "hrm.rec.band"),
            ("hrm_rec_off", "hrm.rec.nav.offers", "report", "hrm_recruit.offers", "hrm_recruit_view", "hrm.rec.band"),
            ("hrm_onb", "hrm.onb.nav.home", "trend", "hrm_onboard.console", "hrm_onboard_view", "hrm.onb.band"),
            ("hrm_onb_plans", "hrm.onb.nav.plans", "check", "hrm_onboard.plans", "hrm_onboard_view", "hrm.onb.band"),
            ("hrm_onb_ind", "hrm.onb.nav.induction", "users", "hrm_onboard.induction", "hrm_onboard_view", "hrm.onb.band"),
            ("hrm_onb_mine", "hrm.onb.nav.mine", "check", "hrm_onboard.mine", "hrm_self", "hrm.onb.band"),
            # line managers (no HR role): shown only to a reporting-line manager (routes.main hides them otherwise)
            ("hrm_rec_mine", "hrm.rec.nav.my_requisitions", "check", "hrm_recruit.requisitions", "hrm_self", "hrm.rec.band"),
            ("hrm_team_iv", "hrm.rec.team.iv_title", "clock", "hrm_recruit_team.team_interviews", "hrm_self", "hrm.rec.band"),
            ("hrm_team_req", "hrm.rec.team.req_title", "check", "hrm_recruit_team.team_request_new", "hrm_self", "hrm.rec.band"),
            ("hrm_onb_hires", "hrm.onb.nav.my_hires", "users", "hrm_onboard.plans", "hrm_self", "hrm.onb.band"),
        ]
# ---- end lane D ----
# ---- HR lane J: gap-closure pages, each placed next to its module's entries ----
_HRJ_AFTER = (
    ("hrm_org", [("hrm_positions", "hrm.core.nav.positions", "grid", "hrm_core.positions", ("hrm_core_view", "hrm_core_manage"), "nav.b_workforce"),
                 ("hrm_doc_expiry", "hrm.core.nav.expiring", "clock", "hrm_core.documents_expiring", "hrm_core_view", "nav.b_workforce")]),
    ("hrm_rules", [("hrm_letters", "hrm.core.nav.letters", "book", "hrm_core.letter_templates", "hrm_core_manage", "nav.b_setup"),
                   ("hrm_bulk", "hrm.core.nav.bulk", "settings", "hrm_core.employees_bulk", "hrm_core_manage", "nav.b_setup")]),
    ("hrm_time_leave_admin", [("hrm_time_options", "hrm.time.opt.nav", "settings", "hrm_time.time_options", "hrm_time_view", "hrm.time.nav.b_time")]),
    ("hrm_team", [("hrm_careers", "hrm.rec.nav.careers", "search", "hrm_onboard.careers", "hrm_self", "hrm.time.nav.b_me"),
                  ("hrm_referral", "hrm.rec.nav.referral", "users", "hrm_onboard.me_referral", "hrm_self", "hrm.time.nav.b_me")]),
    ("hrm_onb_ind", [("hrm_onb_surveys", "hrm.onb.nav.surveys", "trend", "hrm_onboard.survey_analytics", "hrm_onboard_view", "hrm.onb.band"),
                     ("hrm_onb_it", "hrm.onb.nav.it", "server", "hrm_onboard.it_handoffs", "hrm_onboard_view", "hrm.onb.band")]),
    ("hrm_payroll", [("hrm_pay_scopes", "hrm.pay.nav.scopes", "settings", "hrm_pay.pay_scopes", "hrm_core_manage", "hrm.pay.nav.band")]),
)
for _sec in NAV:
    if _sec["section"] == "nav.hr":
        for _key, _new in _HRJ_AFTER:
            _at = next((n for n, it in enumerate(_sec["items"]) if it[0] == _key), None)
            if _at is None:
                _sec["items"].extend(_new)
            else:
                _sec["items"][_at + 1:_at + 1] = _new
# ---- end lane J ----
# ---- HR lane E: performance + learning entries, placed before the probation band ----
_HRE_ANY_PERF = ("hrm_perf_view", "hrm_perf_manage", "hrm_perf_approve")
_HRE_ANY_LEARN = ("hrm_learn_view", "hrm_learn_manage", "hrm_learn_approve")
for _sec in NAV:
    if _sec["section"] == "nav.hr":
        _at = next((n for n, it in enumerate(_sec["items"]) if it[0] == "prob_dashboard"), len(_sec["items"]))
        _sec["items"][_at:_at] = [
            ("hrm_perf", "hrm.perf.nav.perf", "trend", "hrm_perf.overview", _HRE_ANY_PERF, "hrm.perf.nav.band"),
            ("hrm_perf_reports", "hrm.perf.nav.reports", "chart", "hrm_perf.reports", "hrm_perf_view", "hrm.perf.nav.band"),
            ("hrm_learn", "hrm.learn.nav.learn", "book", "hrm_learn.admin", _HRE_ANY_LEARN, "hrm.perf.nav.band"),
            ("hrm_skills", "hrm.learn.nav.skills", "chart", "hrm_learn.skills", _HRE_ANY_LEARN, "hrm.perf.nav.band"),
            ("hrm_me_reviews", "hrm.perf.me.t_reviews", "report", "hrm_perf.my_reviews", "hrm_self", "hrm.perf.nav.band"),
            ("hrm_me_learning", "hrm.learn.me.t_learning", "book", "hrm_learn.my_learning", "hrm_self", "hrm.perf.nav.band"),
            ("hrm_me_training", "hrm.learn.me.t_training", "check", "hrm_learn.my_training", "hrm_self", "hrm.perf.nav.band"),
            ("hrm_me_skills", "hrm.learn.me.t_skills", "chart", "hrm_learn.my_skills", "hrm_self", "hrm.perf.nav.band"),
            # reporting-line managers only (routes.main hides it otherwise)
            ("hrm_team_appraisals", "hrm.perf.team.title", "users", "hrm_perf.team", "hrm_self", "hrm.perf.nav.band"),
        ]
# ---- end lane E ----
# ---- HR lane F: compensation, benefits, expenses (before the probation band) ----
_HRF_COMP = ("hrm_comp_view", "hrm_comp_manage", "hrm_comp_approve")
_HRF_EXP = ("hrm_exp_view", "hrm_exp_manage", "hrm_exp_approve")
for _sec in NAV:
    if _sec["section"] == "nav.hr":
        _at = next((n for n, it in enumerate(_sec["items"]) if it[0] == "prob_dashboard"), len(_sec["items"]))
        _sec["items"][_at:_at] = [
            ("hrm_comp", "hrm.comp.nav.cycles", "trend", "hrm_comp.cycles", _HRF_COMP, "hrm.comp.nav.band"),
            ("hrm_comp_plans", "hrm.comp.nav.plans", "chart", "hrm_comp.plans", _HRF_COMP, "hrm.comp.nav.band"),
            ("hrm_comp_bands", "hrm.comp.nav.bands", "grid", "hrm_comp.bands", _HRF_COMP, "hrm.comp.nav.band"),
            ("hrm_ben_admin", "hrm.ben.nav.admin", "check", "hrm_benefits.admin", ("hrm_ben_view", "hrm_ben_manage"), "hrm.comp.nav.band"),
            ("hrm_exp_queue", "hrm.exp.nav.queue", "wallet", "hrm_expenses.queue", _HRF_EXP, "hrm.comp.nav.band"),
            ("hrm_exp_cats", "hrm.exp.nav.categories", "settings", "hrm_expenses.categories", _HRF_EXP, "hrm.comp.nav.band"),
            ("hrm_me_expenses", "hrm.exp.nav.mine", "wallet", "hrm_expenses.mine", "hrm_self", "hrm.comp.nav.band"),
            ("hrm_me_benefits", "hrm.ben.nav.mine", "check", "hrm_benefits.me", "hrm_self", "hrm.comp.nav.band"),
            ("hrm_me_salary", "hrm.comp.nav.my_salary", "wallet", "hrm_comp.my_salary", "hrm_self", "hrm.comp.nav.band"),
            # line managers (no HR comp / expense view): shown only with direct reports (comp.common.nav_hidden)
            ("hrm_comp_team", "hrm.comp.nav.team", "trend", "hrm_comp.cycles", "hrm_self", "hrm.comp.nav.band"),
            ("hrm_exp_team", "hrm.exp.nav.team", "wallet", "hrm_expenses.queue", "hrm_self", "hrm.comp.nav.band"),
        ]
# ---- end lane F ----
# ---- HR lane G: relations, safety, compliance + ethics (before the probation band) ----
for _sec in NAV:
    if _sec["section"] == "nav.hr":
        _at = next((n for n, it in enumerate(_sec["items"]) if it[0] == "prob_dashboard"), len(_sec["items"]))
        _sec["items"][_at:_at] = [
            ("hrm_er_queue", "hrm.er.nav.queue", "check", "hrm_er.queue", ("hrm_er_view", "hrm_er_manage", "hrm_er_approve"), "hrm.er.band"),
            ("hrm_er_cases", "hrm.er.nav.cases", "book", "hrm_er.cases", ("hrm_er_view", "hrm_er_manage", "hrm_er_approve"), "hrm.er.band"),
            ("hrm_labour", "hrm.er.nav.labour", "users", "hrm_er.labour", ("hrm_self", "hrm_er_view", "hrm_er_manage"), "hrm.er.band"),
            ("hrm_safety", "hrm.safe.nav.register", "shield", "hrm_safety.register", ("hrm_safety_view", "hrm_safety_manage"), "hrm.er.band"),
            ("hrm_cmpl_audits", "hrm.cmpl.nav.audits", "check", "hrm_cmpl.audits", ("hrm_cmpl_view", "hrm_cmpl_manage", "cmp_view"), "hrm.er.band"),
            ("hrm_ethics_inbox", "hrm.cmpl.nav.inbox", "bell", "hrm_cmpl.ethics_inbox", ("hrm_ethics_view", "hrm_ethics_manage"), "hrm.er.band"),
            ("hrm_er_settings", "hrm.er.nav.settings", "settings", "hrm_er.settings", "hrm_core_manage", "nav.b_setup"),
            # self-service: every linked employee
            ("hrm_me_cases", "hrm.er.nav.my_cases", "book", "hrm_er.my_cases", "hrm_self", "hrm.er.band_me"),
            ("hrm_me_safety", "hrm.safe.nav.report", "shield", "hrm_safety.report", "hrm_self", "hrm.er.band_me"),
            ("hrm_ethics", "hrm.cmpl.nav.ethics", "bell", "hrm_cmpl.ethics", "hrm_self", "hrm.er.band_me"),
        ]
# ---- end lane G ----
# ---- HR lane H: communication (employees first, then the HR admin pages), before the probation band ----
_ENG = ("hrm_engage_view",)
for _sec in NAV:
    if _sec["section"] == "nav.hr":
        _at = next((n for n, it in enumerate(_sec["items"]) if it[0] == "prob_dashboard"), len(_sec["items"]))
        _sec["items"][_at:_at] = [
            ("hrm_eng_news", "hrm.eng.nav.news", "report", "hrm_engage.news", "hrm_self", "hrm.eng.nav.band"),
            ("hrm_eng_policies", "hrm.eng.nav.policies", "book", "hrm_engage.policies", "hrm_self", "hrm.eng.nav.band"),
            ("hrm_eng_surveys", "hrm.eng.nav.surveys", "chart", "hrm_engage.surveys", "hrm_self", "hrm.eng.nav.band"),
            ("hrm_eng_emergency", "hrm.eng.nav.emergency", "alert", "hrm_engage.emergency", "hrm_self", "hrm.eng.nav.band"),
            ("hrm_eng_recognition", "hrm.eng.nav.recognition", "sparkles", "hrm_engage.recognition", "hrm_self", "hrm.eng.nav.band"),
            ("hrm_eng_campaigns", "hrm.eng.nav.campaigns", "sparkles", "hrm_engage.campaigns", _ENG, "hrm.eng.nav.band"),
            ("hrm_eng_policies_admin", "hrm.eng.nav.policies_admin", "book", "hrm_engage.policies_admin", _ENG, "hrm.eng.nav.band"),
            ("hrm_eng_surveys_admin", "hrm.eng.nav.surveys_admin", "chart", "hrm_engage.surveys_admin", _ENG, "hrm.eng.nav.band"),
            ("hrm_eng_emergency_admin", "hrm.eng.nav.emergency_admin", "alert", "hrm_engage.emergency_admin", _ENG, "hrm.eng.nav.band"),
        ]
# ---- end lane H ----
# ---- HR lane I: my tasks, travel, reports / analytics / exec, HR admin (before the probation band) ----
for _sec in NAV:
    if _sec["section"] == "nav.hr":
        _at = next((n for n, it in enumerate(_sec["items"]) if it[0] == "prob_dashboard"), len(_sec["items"]))
        _sec["items"][_at:_at] = [
            ("hrm_adm_tasks", "hrm.adm.nav.tasks", "check", "hrm_adm.tasks", HUB_PERMS, "nav.b_workforce"),
            ("hrm_trv", "hrm.trv.nav.travel", "map", "hrm_trv.travel", HUB_PERMS, "nav.b_workforce"),
            ("hrm_an_reports", "hrm.an.nav.reports", "report", "hrm_an.reports", "hrm_analytics_view", "hrm.an.nav.band"),
            ("hrm_an_analytics", "hrm.an.nav.analytics", "chart", "hrm_an.analytics", "hrm_analytics_view", "hrm.an.nav.band"),
            ("hrm_an_exec", "hrm.an.nav.exec", "trend", "hrm_an.executive", "hrm_exec_view", "hrm.an.nav.band"),
            ("hrm_adm_matrix", "hrm.adm.nav.matrix", "map", "hrm_adm.matrix", ("hrm_admin_manage", "hrm_core_manage"),
             "nav.b_setup"),
            ("hrm_adm_config", "hrm.adm.nav.config", "settings", "hrm_adm.config", "hrm_admin_manage", "nav.b_setup"),
            ("hrm_adm_roles", "hrm.adm.nav.roles", "users", "hrm_adm.users_roles", "hrm_admin_manage", "nav.b_setup"),
        ]
# ---- end lane I ----

# ---- HR desks: the sidebar shows only these HR links (base.html marks the rest quiet). They go first,
# in this order, and Home / My HR lose their band so the section prints one header ("Desks"). ----
HR_SIDEBAR_ORDER = ("hrm_hub", "hrm_inbox", "hrm_me", "hrd_people", "hrd_time", "hrd_payroll", "hrd_hiring",
                    "hrd_growth", "hrd_relations", "hrd_setup")
HR_SIDEBAR = frozenset(HR_SIDEBAR_ORDER)
for _sec in NAV:
    if _sec["section"] == "nav.hr":
        _keep = sorted((it for it in _sec["items"] if it[0] in HR_SIDEBAR), key=lambda it: HR_SIDEBAR_ORDER.index(it[0]))
        _keep = [it[:5] + (None,) if it[0] in ("hrm_hub", "hrm_me") else it for it in _keep]
        _sec["items"][:] = _keep + [it for it in _sec["items"] if it[0] not in HR_SIDEBAR]
from app.hrm.desks import _self_check as _desk_check   # noqa: E402  every desk key is a real nav key
_desk_check()
# ---- end HR desks ----

# Modules that are still placeholders (a "coming soon" landing page, not built
# out). Hidden from the sidebar for EVERYONE, admins included — six dead entries
# mixed in with working modules was a large part of why the menu felt confusing.
# They remain reachable from the App Launcher, which lists the `systems` table
# rather than this file. Move a key out of here the moment its module is real.
WIP_KEYS = {"ai_hub", "finance", "automation", "hr", "saplite", "kb"}


def band_of(item):
    """The band label for an item, or None. Items are 5- or 6-tuples, so this
    is the one place that difference is handled."""
    return item[5] if len(item) > 5 else None


# endpoint -> sidebar key for the Garments IO section (pages without their own row light the hub)
GIO_NAV_KEYS = {it[3]: it[0] for sec in NAV if sec["section"] == "nav.g_gio" for it in sec["items"]}
