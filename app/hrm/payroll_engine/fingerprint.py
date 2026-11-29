"""Run fingerprint (DP-01 determinism).

fingerprint = SHA-256 over a canonical serialization of:
  normalized inputs + active parameter values/versions + rule ids/versions +
  code/build version.

Two runs with the same fingerprint MUST produce byte-identical results. This is
both the reproducibility proof for auditors and the idempotency key for retries.
"""
from __future__ import annotations

import hashlib
import json
from decimal import Decimal

from . import __version__
from .params import PARAMS, active_overlay


def _canonical(obj):
    if isinstance(obj, Decimal):
        return f"D:{obj}"
    if isinstance(obj, dict):
        return {k: _canonical(obj[k]) for k in sorted(obj)}
    if isinstance(obj, (list, tuple)):
        return [_canonical(x) for x in obj]
    return obj


def _paramset_snapshot() -> dict:
    # Only ACTIVE params affect production math; blocked ones are recorded
    # separately so activating one changes the fingerprint.
    snap = {
        k: {"value": str(p.value), "blocked_by": p.blocked_by}
        for k, p in sorted(PARAMS.items())
    }
    # platform port: the hrm_pay_rules overlay is what the run really used
    for k, v in sorted((active_overlay() or {}).items()):
        snap[k] = {"value": _canonical(v), "blocked_by": (snap.get(k) or {}).get("blocked_by")}
    return snap


def run_fingerprint(normalized_inputs: dict, rule_versions: dict,
                    build_version: str = __version__) -> str:
    payload = {
        "inputs": _canonical(normalized_inputs),
        "params": _paramset_snapshot(),
        "rules": _canonical(rule_versions),
        "build": build_version,
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()
