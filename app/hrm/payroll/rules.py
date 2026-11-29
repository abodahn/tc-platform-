"""Payroll rules (hrm_pay_rules): effective-dated versions with an active/blocked flag.

A new version is always created BLOCKED; a different person holding
hrm_payroll_approve activates it with a decision reference (maker-checker, audited).
A run calculates with blocked values (the capability is built and tested) but
cannot be locked while any line it produced depends on one (blocked_used).
"""
import json
from datetime import date

from app.db import utcnow
from app.hrm import contracts as k

from .constants import BASE_RULES


def _parse(v):
    return None if v in (None, "") else json.loads(v)


def in_force(conn, on_date):
    """{rule_key: row dict (+ 'value')} — latest effective_from <= on_date, then the
    highest version."""
    d = k._d(on_date)
    out = {}
    for r in conn.execute("SELECT * FROM hrm_pay_rules WHERE effective_from<=? "
                          "ORDER BY rule_key, effective_from, version", (d,)).fetchall():
        row = dict(r)
        row["value"] = _parse(row["value_json"])
        out[row["rule_key"]] = row
    return out


def overlay(rules):
    """The params.overlay mapping for a set of rules in force (rows without a value
    are placeholders and fall back to the kernel default — they are never used)."""
    return {key: r["value"] for key, r in rules.items() if r["value"] is not None}


def snapshot(rules):
    """What a run stores: enough to rebuild its overlay and prove which versions it used."""
    return {key: {"version": r["version"], "status": r["status"], "value": r["value"],
                  "effective_from": r["effective_from"]} for key, r in rules.items()}


def overlay_from_snapshot(snap):
    return {key: v["value"] for key, v in (snap or {}).items() if v.get("value") is not None}


def used_keys(param_refs_iter):
    used = set(BASE_RULES)
    for refs in param_refs_iter:
        used |= {p for p in (refs or "").split(",") if p}
    return used


def blocked_used(snap, used):
    """Rule keys a run used whose version was blocked (lock is refused while any)."""
    return sorted(key for key in used if (snap.get(key) or {}).get("status") == "blocked")


def history(conn):
    rows = [dict(r) for r in conn.execute("SELECT * FROM hrm_pay_rules ORDER BY rule_key, version DESC")]
    for r in rows:
        r["value"] = _parse(r["value_json"])
    return rows


def _valid_value(raw):
    """A scalar is a Decimal string; a scale is a JSON list of [upper|null, rate]."""
    raw = (raw or "").strip()
    if not raw:
        return None, "value_required"
    if raw.startswith("["):
        try:
            v = json.loads(raw)
            assert isinstance(v, list) and all(isinstance(x, list) and len(x) == 2 for x in v)
            for upper, rate in v:
                if upper is not None:
                    k.money(str(upper))
                k.days(str(rate))
            return v, None
        except Exception:
            return None, "bad_value"
    try:
        from decimal import Decimal
        Decimal(raw)
        return raw, None
    except Exception:
        return None, "bad_value"


def new_version(conn, rule_key, raw_value, effective_from, note, user):
    """Draft (blocked) version. Returns (id, None) or (None, error)."""
    cur = conn.execute("SELECT unit FROM hrm_pay_rules WHERE rule_key=? ORDER BY version DESC LIMIT 1",
                       (rule_key,)).fetchone()
    if not cur:
        return None, "not_found"
    value, err = _valid_value(raw_value)
    if err:
        return None, err
    try:
        eff = date.fromisoformat(str(effective_from)[:10]).isoformat()
    except ValueError:
        return None, "bad_date"
    ver = conn.execute("SELECT MAX(version) AS v FROM hrm_pay_rules WHERE rule_key=?",
                       (rule_key,)).fetchone()["v"] or 0
    rid = conn.execute(
        "INSERT INTO hrm_pay_rules (rule_key, version, value_json, unit, effective_from, status, note, "
        "created_by, created_at) VALUES (?,?,?,?,?,'blocked',?,?,?)",
        (rule_key, ver + 1, json.dumps(value), cur["unit"], eff, (note or "").strip()[:300] or None,
         user["username"], utcnow())).lastrowid
    return rid, None


def decide(conn, rule_id, status, decision_ref, user):
    """Activate (needs a decision reference; never by its own maker) or block a version."""
    r = conn.execute("SELECT * FROM hrm_pay_rules WHERE id=?", (rule_id,)).fetchone()
    if not r:
        return "not_found"
    if status not in ("active", "blocked"):
        return "bad_status"
    if status == "active":
        if not (decision_ref or "").strip():
            return "decision_required"
        if r["value_json"] in (None, ""):
            return "value_required"
        if r["created_by"] == user["username"]:
            return "self_approval"
    conn.execute("UPDATE hrm_pay_rules SET status=?, decision_ref=COALESCE(?, decision_ref), decided_by=?, "
                 "decided_at=? WHERE id=?",
                 (status, (decision_ref or "").strip()[:200] or None, user["username"], utcnow(), rule_id))
    return None
