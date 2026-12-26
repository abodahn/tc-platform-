"""Payroll (lane C) — schema, additive only; runs on every boot after app.hrm.

Money and day counts are Decimal strings (TEXT), as in app/hrm/contracts.py.
Every table has id INTEGER PRIMARY KEY (nothing for db._NO_ID_TABLES).
"""
import json
import logging

from .constants import RULE_SEED

SCHEMA = """
CREATE TABLE IF NOT EXISTS hrm_pay_periods (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    period TEXT NOT NULL,                    -- 'YYYY-MM'
    status TEXT DEFAULT 'open',              -- open / locked / paid
    cutoff_date TEXT, budget_amount TEXT,
    created_by TEXT, created_at TEXT, locked_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_payp_period ON hrm_pay_periods(period);

-- Effective-dated rule versions. A run reads the row with the latest effective_from
-- on or before the period end; status blocked = may calculate, may not lock.
CREATE TABLE IF NOT EXISTS hrm_pay_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rule_key TEXT NOT NULL, version INTEGER NOT NULL,
    value_json TEXT, unit TEXT, effective_from TEXT NOT NULL,
    status TEXT DEFAULT 'blocked',           -- active / blocked / rejected (a withdrawn proposal)
    decision_ref TEXT, note TEXT,
    created_by TEXT, created_at TEXT, decided_by TEXT, decided_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_payr_ver ON hrm_pay_rules(rule_key, version);

CREATE TABLE IF NOT EXISTS hrm_pay_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    period TEXT NOT NULL, source TEXT NOT NULL, filename TEXT,
    checksum TEXT, idempotency_key TEXT NOT NULL,
    row_count INTEGER, accepted INTEGER, rejected INTEGER,
    control_totals_json TEXT, declared_total TEXT, computed_total TEXT,
    status TEXT DEFAULT 'staged',            -- staged / failed / approved / rejected / void
    created_by TEXT, created_at TEXT, checked_by TEXT, checked_at TEXT, reason TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_payb_idem ON hrm_pay_batches(idempotency_key);
CREATE INDEX IF NOT EXISTS ix_hrm_payb_period ON hrm_pay_batches(period, status);

CREATE TABLE IF NOT EXISTS hrm_pay_inputs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL, period TEXT NOT NULL, row_no INTEGER,
    employee_code TEXT, employee_id INTEGER, code TEXT, value TEXT,
    status TEXT DEFAULT 'ok', error TEXT     -- ok / error
);
CREATE INDEX IF NOT EXISTS ix_hrm_payi_batch ON hrm_pay_inputs(batch_id);

CREATE TABLE IF NOT EXISTS hrm_pay_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    period TEXT NOT NULL, version INTEGER DEFAULT 0, engine TEXT DEFAULT '210',
    status TEXT DEFAULT 'draft',             -- constants.RUN_STATUSES
    wf_instance_id INTEGER, rules_json TEXT, totals_json TEXT, issues_json TEXT,
    sha256 TEXT, maker_user_id INTEGER, calculated_at TEXT,
    locked_by TEXT, locked_at TEXT, disbursed_by TEXT, disbursed_at TEXT,
    paid_at TEXT, created_by TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_payrun_period ON hrm_pay_runs(period, status);

CREATE TABLE IF NOT EXISTS hrm_pay_run_emps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL, employee_id INTEGER NOT NULL, employee_code TEXT,
    gross TEXT, deductions TEXT, net TEXT, net_before_floor TEXT,
    prev_net TEXT, variance TEXT, fingerprint TEXT, issues_json TEXT, inputs_json TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_payre ON hrm_pay_run_emps(run_id, employee_id);

-- A payment that came back (bank return, cash not collected): what was sent, where, and the return
-- reference. The amount is open again until repaid_at. One row per payment that came back.
CREATE TABLE IF NOT EXISTS hrm_pay_returns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL, employee_id INTEGER NOT NULL, amount TEXT, paid_at TEXT NOT NULL,
    pay_channel TEXT, pay_bank_code TEXT, pay_account_enc TEXT, pay_nid_enc TEXT,
    reference TEXT, created_by TEXT, created_at TEXT, repaid_at TEXT, repaid_by TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_payret ON hrm_pay_returns(run_id, employee_id, paid_at);

CREATE TABLE IF NOT EXISTS hrm_pay_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL, employee_id INTEGER NOT NULL,
    code TEXT, label_ar TEXT, label_en TEXT, category TEXT, amount TEXT,
    rule_id TEXT, param_refs TEXT, status TEXT, blocked_by TEXT, counts_to_net INTEGER,
    trace_json TEXT, gl_account TEXT, taxable INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_hrm_payl_run ON hrm_pay_lines(run_id, employee_id);

CREATE TABLE IF NOT EXISTS hrm_pay_adjustments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL, target_period TEXT NOT NULL, origin_period TEXT,
    code TEXT, label TEXT, category TEXT, amount TEXT, reason TEXT, evidence TEXT,
    status TEXT DEFAULT 'pending',           -- pending / approved / rejected / applied / void
    maker TEXT, checker TEXT, decided_at TEXT, decision_reason TEXT, run_id INTEGER,
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_payadj ON hrm_pay_adjustments(target_period, status);

CREATE TABLE IF NOT EXISTS hrm_payslips (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL, employee_id INTEGER NOT NULL, period TEXT,
    net TEXT, verify_ref TEXT, issued_by TEXT, issued_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_payslip ON hrm_payslips(run_id, employee_id);
CREATE INDEX IF NOT EXISTS ix_hrm_payslip_emp ON hrm_payslips(employee_id);

CREATE TABLE IF NOT EXISTS hrm_advances (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT, employee_id INTEGER NOT NULL, kind TEXT, principal TEXT, installments INTEGER,
    reason TEXT, status TEXT DEFAULT 'in_approval',  -- in_approval / rejected / approved / disbursed / settled
    wf_instance_id INTEGER, requested_by INTEGER, first_period TEXT,
    disbursed_by TEXT, disbursed_at TEXT, closed_at TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_adv_emp ON hrm_advances(employee_id, status);

CREATE TABLE IF NOT EXISTS hrm_advance_installments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    advance_id INTEGER NOT NULL, seq INTEGER, period TEXT, amount TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_advi ON hrm_advance_installments(advance_id, period);

-- Append-only: disbursement +principal, repayment -amount (one per advance and period).
CREATE TABLE IF NOT EXISTS hrm_advance_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    advance_id INTEGER NOT NULL, entry_type TEXT, amount TEXT, period TEXT, run_id INTEGER,
    created_by TEXT, created_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_advl ON hrm_advance_ledger(advance_id, entry_type, period);

-- Penalty days: manual entries (maker-checker) and, at lock, executed / carried per month.
CREATE TABLE IF NOT EXISTS hrm_penalty_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_id INTEGER NOT NULL, period TEXT NOT NULL,
    kind TEXT,                               -- manual / executed / carried
    days TEXT, reason TEXT, status TEXT DEFAULT 'approved',  -- manual: pending / approved / rejected / void
    run_id INTEGER, maker TEXT, checker TEXT, created_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_hrm_pen ON hrm_penalty_ledger(employee_id, period);
"""


def seed_rules(conn, now):
    """One version-1 row per known rule key, only when the key has no row yet."""
    have = {r["rule_key"] for r in conn.execute("SELECT DISTINCT rule_key FROM hrm_pay_rules").fetchall()}
    for key, value, unit, status, ref, note in RULE_SEED:
        if key in have:
            continue
        conn.execute("INSERT INTO hrm_pay_rules (rule_key, version, value_json, unit, effective_from, status, "
                     "decision_ref, note, created_by, created_at) VALUES (?,1,?,?,?,?,?,?,?,?)",
                     (key, None if value is None else json.dumps(value), unit, "2026-01-01", status, ref, note,
                      "system", now))
    conn.commit()


# Additive columns on tables above (ALTER ADD COLUMN once; existing rows keep NULL).
COLUMNS = (("hrm_pay_periods", "budget_set_by", "TEXT"), ("hrm_pay_periods", "budget_set_at", "TEXT"),
           ("hrm_payslips", "snapshot_json", "TEXT"),
           # where the money goes, copied at lock ('' = no destination then; NULL = locked before this
           # column existed) and when it left; paid_at NULL after the disbursement = still held
           ("hrm_pay_run_emps", "pay_channel", "TEXT"), ("hrm_pay_run_emps", "pay_bank_code", "TEXT"),
           ("hrm_pay_run_emps", "pay_account_enc", "TEXT"), ("hrm_pay_run_emps", "pay_nid_enc", "TEXT"),
           ("hrm_pay_run_emps", "paid_at", "TEXT"),
           # a manual penalty names its employee-relations case or its document
           ("hrm_penalty_ledger", "doc_ref", "TEXT"), ("hrm_penalty_ledger", "decided_at", "TEXT"),
           ("hrm_penalty_ledger", "decision_reason", "TEXT"))


def _add_columns(conn):
    for table, col, typ in COLUMNS:
        try:
            have = {c[0] for c in conn.execute(f"SELECT * FROM {table} WHERE 1=0").description}
            if col not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
            conn.commit()
        except Exception:
            conn.rollback()


def create_and_seed(conn):
    from app.db import utcnow
    conn.executescript(SCHEMA)
    conn.commit()
    _add_columns(conn)
    # a run paid before the paid_at column existed paid everybody at once (pay_channel stays NULL there; a
    # held or returned amount has one)
    conn.execute("UPDATE hrm_pay_run_emps SET paid_at=(SELECT COALESCE(r.disbursed_at, r.paid_at) FROM hrm_pay_runs r "
                 "WHERE r.id=hrm_pay_run_emps.run_id) WHERE paid_at IS NULL AND pay_channel IS NULL AND run_id IN "
                 "(SELECT id FROM hrm_pay_runs WHERE status IN ('disbursed','paid'))")
    conn.commit()
    try:            # one live run per month, whoever clicks twice
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_hrm_payrun_live ON hrm_pay_runs(period) "
                     "WHERE status<>'cancelled'")
        conn.commit()
    except Exception as e:
        conn.rollback()
        dup = [r["period"] for r in conn.execute("SELECT period FROM hrm_pay_runs WHERE status<>'cancelled' "
                                                 "GROUP BY period HAVING COUNT(*)>1 ORDER BY period").fetchall()]
        logging.getLogger(__name__).warning("payroll: the database lock against two runs for one month is NOT in place; "
                                            "months with two live runs: %s (%s)", ", ".join(dup) or "none", e)
    try:
        seed_rules(conn, utcnow())
    except Exception:
        conn.rollback()
