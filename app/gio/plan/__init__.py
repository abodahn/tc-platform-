"""
Garments IO — plan lane: leadership dashboard, KPI snapshots + before/after impact,
order -> schedule wizard, disruption detection with re-plan proposals, and the
balanced operator scorecard. Reads MES / quality / planning / people / shipping
through their services; writes to planning only through planning.services.
"""
from app.gio.plan import services as _svc

TILES = [
    {"lane": "plan", "key": "leadership", "i18n": "gio.plan.tile.leadership", "en": "Leadership dashboard",
     "desc_i18n": "gio.plan.tile.leadership_d",
     "desc_en": "Output, efficiency, OEE, quality, downtime and cost per minute — per line and factory.",
     "icon": "chart", "endpoint": "gio.plan_leadership", "perm": "gio_view", "group": "management",
     "primary": True},
    {"lane": "plan", "key": "impact", "i18n": "gio.plan.tile.impact", "en": "Before / after impact",
     "desc_i18n": "gio.plan.tile.impact_d", "desc_en": "Compare today's results with a frozen baseline period.",
     "icon": "trend", "endpoint": "gio.plan_impact", "perm": "gio_view", "group": "management",
     "primary": False},
    {"lane": "plan", "key": "schedule", "i18n": "gio.plan.tile.schedule", "en": "Schedule orders",
     "desc_i18n": "gio.plan.tile.schedule_d", "desc_en": "Unplanned orders get a proposed line and start date.",
     "icon": "kanban", "endpoint": "gio.plan_schedule", "perm": "gio_plan", "group": "engineering",
     "primary": False},
    {"lane": "plan", "key": "proposals", "i18n": "gio.plan.tile.proposals", "en": "Re-plan proposals",
     "desc_i18n": "gio.plan.tile.proposals_d",
     "desc_en": "Lines behind plan, machines down, absences — apply a fix or dismiss.",
     "icon": "alert", "endpoint": "gio.plan_proposals", "perm": "gio_plan", "group": "engineering",
     "primary": False},
    {"lane": "plan", "key": "scorecard", "i18n": "gio.plan.tile.scorecard", "en": "Operator scorecard",
     "desc_i18n": "gio.plan.tile.scorecard_d",
     "desc_en": "Balanced score per operator and an incentive preview.",
     "icon": "target", "endpoint": "gio.plan_scorecard", "perm": "gio_plan", "group": "management",
     "primary": False},
]


def search(conn, q, user):
    return _svc.search(conn, q, user)


def my_work(conn, user):
    return _svc.my_work(conn, user)


def sweep(conn):
    _svc.sweep(conn)
