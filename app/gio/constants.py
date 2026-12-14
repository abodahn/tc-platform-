"""
Garments IO — constants, permissions and default thresholds.

One hub (/gio) over the whole floor: cut -> sew -> inspect -> wash -> pack -> ship,
plus the machines that keep it running. It OWNS only what no module had (operator
scans, assignments, piece-level QC, cartons, snapshots...) and READS the rest
through the owning modules' services (mes, quality, planning, people, costing,
cutroom, shipping, warehouse, maintenance). Never two copies of one fact.
"""

# --- the lanes (sub-packages app/gio/<lane>/). Order = hub tile order. -------
LANES = ("capture", "balance", "quality", "pack", "plan", "floor", "assist")

# --- RBAC --------------------------------------------------------------------
#   gio_view     see the hub, boards, dashboards, charts
#   gio_entry    record on the floor: scans, station, supervisor quick entry, attendance
#   gio_inspect  inline / end-of-line quality tally, CAPA (independent of production)
#   gio_plan     balancing, AI allocation (apply), targets, rescheduling (apply)
#   gio_pack     finishing & packing: cartons, packing lists
#   gio_manage   masters + settings: operators, line setup, defect codes, displays, thresholds
GIO_PERMISSIONS = ["gio_view", "gio_entry", "gio_inspect", "gio_plan", "gio_pack", "gio_manage"]

GIO_PERMISSION_LABELS = {
    "gio_view": "Garments IO — view",
    "gio_entry": "Garments IO — floor entry & scanning",
    "gio_inspect": "Garments IO — quality tally & CAPA",
    "gio_plan": "Garments IO — balancing, allocation & rescheduling",
    "gio_pack": "Garments IO — packing & cartons",
    "gio_manage": "Garments IO — settings & masters",
}
GIO_PERMISSION_DESC = {
    "gio_view": "Open the Garments IO hub, boards, charts and dashboards.",
    "gio_entry": "Scan bundles/operations, record line output and attendance on the floor.",
    "gio_inspect": "Record inline / end-of-line checks, defects and corrective actions.",
    "gio_plan": "Apply operator allocation, line balancing, targets and re-plans.",
    "gio_pack": "Build cartons, scan pieces into them and post packing lists.",
    "gio_manage": "Edit operators, line setup, defect codes, TV displays and thresholds.",
}

# Segregation of duties as in app/security.py: production reads quality numbers,
# it does not sign its own pieces off (no gio_inspect for production roles).
GIO_ROLE_PERMS = {
    "production_manager": ["gio_view", "gio_entry", "gio_plan", "gio_pack", "gio_manage"],
    "line_supervisor": ["gio_view", "gio_entry", "mes_view", "mes_entry"],
    "quality_inspector": ["gio_view", "gio_inspect"],
    "production_planner": ["gio_view", "gio_plan"],
    "export_officer": ["gio_view", "gio_pack"],
    "finishing_supervisor": ["gio_view", "gio_entry", "gio_pack", "mes_view"],
    "executive_viewer": ["gio_view"],
}
GIO_ROLE_LABELS = {
    "line_supervisor": "Line Supervisor",
    "production_planner": "Production Planner",
    "export_officer": "Export Officer",
    "finishing_supervisor": "Finishing & Packing Supervisor",
}

# --- masters -------------------------------------------------------------------
GARMENT_TYPES = ("jeans", "shirt", "jacket", "tee", "other")
CAPTURE_MODES = ("manual", "scan")          # scan lines post their hourly output from scans
SCAN_RESULTS = ("good", "rework", "reject")
# One meaning everywhere (output, earned minutes, WIP, DHU base, piece-rate):
#   good   = a finished piece at that operation (output, earned minutes, pay)
#   reject = the piece left the flow at that operation (processed, never output)
#   rework = the same piece sent back; it is NOT another piece (never output, never processed)
OUTPUT_RESULTS = ("good",)
PROCESSED_RESULTS = ("good", "reject")
SCAN_SOURCES = ("camera", "manual", "device", "supervisor")

# --- default thresholds (every one overridable in gio_settings) ----------------
# hub groups and sidebar bands, in floor-first order (one list for both)
GROUP_ORDER = ("floor", "quality", "machines", "packing", "engineering", "management", "setup")

DEFAULTS = {
    "smv_deviation_pct": 20.0,      # actual min/piece above SMV by more than this -> alert
    "dhu_line_alert": 8.0,          # line DHU in the last hour above this -> alert
    "defect_repeat_alert": 5,       # same defect, same line, within the hour -> alert
    "operator_dhu_alert": 10.0,     # one operator's DHU today above this (min 20 checked) -> alert
    "bottleneck_wip_pcs": 60,       # WIP piling in front of one operation above this -> alert
    "target_efficiency_pct": 75.0,  # default planned efficiency when a line has no history
    "labour_cost_per_min": 0.0,     # EGP per paid operator minute (0 = not set -> CPM hidden)
    "overhead_cost_per_min": 0.0,   # EGP per paid operator minute, factory overhead
    "response_sla_min": 15,         # maintenance: report -> technician starts
    "stale_down_days": 7,           # stop ticket open longer than this = forgotten, not counted as down (0 = off)
    "tv_rotate_sec": 20,            # TV: seconds per screen
    "tv_public": 0,                 # TV token links work without login (owner switch, off)
}

MAX_QTY = 100000
MAX_ID = 2 ** 31 - 1
