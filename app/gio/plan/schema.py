"""
Garments IO plan lane — schema. Additive only; demo rows only off production and
only while the lane's tables are empty.
"""
import json
from datetime import date, timedelta

from app.gio import core

SCHEMA = """
-- Daily KPI snapshot (filled by the sweep for past days). line_id NULL = whole factory.
CREATE TABLE IF NOT EXISTS gio_plan_kpi_daily (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_date TEXT NOT NULL,
    line_id INTEGER,
    kpi TEXT NOT NULL,
    value REAL,
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_gio_plan_kpi_day ON gio_plan_kpi_daily(work_date, kpi);

-- A frozen "before" period to measure improvement against. Voided, never deleted.
CREATE TABLE IF NOT EXISTS gio_plan_baselines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    line_id INTEGER,                       -- NULL = whole factory
    date_from TEXT NOT NULL,
    date_to TEXT NOT NULL,
    kpis_json TEXT,
    days_with_data INTEGER DEFAULT 0,
    period_days INTEGER DEFAULT 0,
    notes TEXT,
    created_by TEXT, created_at TEXT,
    voided INTEGER DEFAULT 0, voided_by TEXT, voided_at TEXT
);

-- A disruption the sweep found and the fix it proposes. Applied / dismissed with who + when;
-- the replaced allocation is kept in prev_json so nothing is lost.
CREATE TABLE IF NOT EXISTS gio_plan_proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_date TEXT NOT NULL,
    kind TEXT NOT NULL,                    -- behind | machine_down | absenteeism
    line_id INTEGER,                       -- production_lines.id
    pline_id INTEGER,                      -- pln_lines.id
    allocation_id INTEGER,                 -- pln_allocations.id
    order_id INTEGER,
    reason TEXT,
    proposal_json TEXT,
    prev_json TEXT,
    result_json TEXT,
    status TEXT DEFAULT 'open',            -- open | applied | dismissed
    decision TEXT,                         -- extend | split | overtime
    decision_note TEXT,
    created_by TEXT, created_at TEXT,
    decided_by TEXT, decided_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_gio_plan_prop_status ON gio_plan_proposals(status);
CREATE INDEX IF NOT EXISTS ix_gio_plan_prop_alloc ON gio_plan_proposals(allocation_id, kind);
"""


def create_and_seed(conn):
    conn.executescript(SCHEMA)
    conn.commit()
    if not core.demo_allowed():
        return
    if conn.execute("SELECT COUNT(*) AS c FROM gio_plan_baselines").fetchone()["c"]:
        return
    # One clearly-marked demo baseline so the impact page shows a before/after on dev/beta.
    t = date.fromisoformat(core.work_date())
    kpis = {"efficiency": 52.0, "oee": 48.0, "ppo": 38.0, "mpw": 250.0, "dhu": 9.5, "rft": 88.0,
            "good_pct": 96.0, "downtime_per_day": 140.0, "pieces_per_day": 900.0, "otd": 70.0,
            "days": 20, "has_data": 1}
    conn.execute("INSERT INTO gio_plan_baselines (name, line_id, date_from, date_to, kpis_json, "
                 "days_with_data, period_days, notes, created_by, created_at, voided) "
                 "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                 ("Demo baseline (before Garments IO)", None, str(t - timedelta(days=120)),
                  str(t - timedelta(days=91)), json.dumps(kpis), 20, 30, "Demo data", "seed",
                  core.now_utc(), 0))
    conn.commit()
