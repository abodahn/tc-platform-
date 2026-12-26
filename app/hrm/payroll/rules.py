"""Payroll rules (hrm_pay_rules): effective-dated versions with an active/blocked flag.

A new version is always created BLOCKED; a different person holding
hrm_payroll_approve activates it with a decision reference (maker-checker, audited)
or rejects it. Calculations use the latest ACTIVE version, so a proposal never
replaces the value in force before it is approved.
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
    """{rule_key: row dict (+ 'value', 'pending')} — per key the latest ACTIVE version
    effective on or before on_date; a key with no active version (a seeded placeholder,
    a statutory figure still waiting for Finance) resolves to its latest blocked one.
    A newer proposal never shadows the active value: it is reported in 'pending'.
    Rejected versions are skipped everywhere."""
    d = k._d(on_date)
    best, latest = {}, {}
    for r in conn.execute("SELECT * FROM hrm_pay_rules WHERE effective_from<=? AND status!='rejected' "
                          "ORDER BY rule_key, effective_from, version", (d,)).fetchall():
        row = dict(r)
        row["value"] = _parse(row["value_json"])
        latest[row["rule_key"]] = row
        if row["status"] == "active":
            best[row["rule_key"]] = row
    out = {}
    for key, row in latest.items():
        chosen = best.get(key, row)
        chosen["pending"] = None if row is chosen else {"id": row["id"], "version": row["version"],
                                                        "value": row["value"], "status": row["status"]}
        out[key] = chosen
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
    raw = k.western(raw).strip()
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
        return format(Decimal(raw), "f"), None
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
    from . import bell
    bell.to_perm(conn, "hrm_payroll_approve", f"hrm:pay:rule:{rid}", "Payroll rule version to decide",
                 f"{rule_key} v{ver + 1} proposed (blocked until activated)", "/hr/payroll/rules",
                 exclude=(user["username"],))
    return rid, None


def decide(conn, rule_id, status, decision_ref, user):
    """Activate (needs a decision reference; never by its own maker), block, or reject a
    proposal that was never active (rejected versions are never used again)."""
    r = conn.execute("SELECT * FROM hrm_pay_rules WHERE id=?", (rule_id,)).fetchone()
    if not r:
        return "not_found"
    if status not in ("active", "blocked", "rejected"):
        return "bad_status"
    if status == "rejected" and (r["status"] != "blocked" or r["decided_at"] or r["created_by"] == "system"):
        return "bad_status"                            # only an undecided proposal is withdrawn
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
