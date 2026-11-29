"""
Suggested pre-orders — order the spare parts a machine is likely to need BEFORE
it fails.

Inputs (all existing data, read in a fixed number of queries, never per machine):
  * failure risk      ai.risk_ranking(candidates_only=True); a machine is in
                      scope at/above the `preorder_risk_threshold` setting.
  * failures          mnt_tickets (not cancelled/rejected) — each ticket is one
                      failure of its machine.
  * parts per failure mnt_stock_movements issue + return rows on a ticket
                      (net of returns), joined to the ticket's machine.
  * cover             mnt_spare_parts available (stock - reserved) + the open
                      quantity of every open PR line for that spare (pr_items,
                      qty - received_qty), drafts included, so nothing already
                      requested is ordered twice.
  * hidden            mnt_preorder_dismissals (snooze = 7 days; dismiss = until
                      the machine fails again).

Basis, first that has evidence: the machine's own last LAST_N failures; else the
last PEER_N failures of machines of the same brand+model; else of the same type.
A part is suggested when it was used in at least MIN_SHARE of those failures;
quantity = the average used per failure, rounded up, minus what cover is left.

Nothing here writes a PR. create_draft() makes ONE unsubmitted draft owned by the
clicking manager, which then goes through the normal procurement ladder.
"""
from __future__ import annotations

import math
import time
from datetime import datetime, timedelta, timezone

from app.maintenance import ai
from app.maintenance import workflow as wf
from app.maintenance.procure_bridge import _CLOSED_STATUSES

LAST_N = 4          # own failures looked at
PEER_N = 12         # pooled peer failures (same model / type)
MIN_SHARE = 0.5     # part used in at least half of those failures
SNOOZE_DAYS = 7
SOURCE_PREFIX = "preorder:"   # pr_requests.source_ref = 'preorder:<machine_id>'
_TS = "%Y-%m-%d %H:%M:%S"


def _now():
    return datetime.now(timezone.utc).strftime(_TS)


def _chunks(ids, n=500):
    ids = list(ids)
    for i in range(0, len(ids), n):
        yield ids[i:i + n]


def _in(conn, sql, ids, args=()):
    """Run `sql` (one '{}' for the IN list) over ids in chunks; rows concatenated."""
    out = []
    for part in _chunks(ids):
        out.extend(conn.execute(sql.format(",".join("?" for _ in part)),
                                tuple(args) + tuple(part)).fetchall())
    return out


def _key(text):
    return (text or "").strip().lower()


def suggestions(conn, threshold=None):
    """{"rows": [...], "threshold", "at_risk", "covered", "hidden", "no_history"}.

    rows: one per (machine, part) still short after cover, highest risk first."""
    if threshold is None:
        threshold = wf.num(conn, "preorder_risk_threshold")
    risks = [r for r in ai.risk_ranking(conn, candidates_only=True) if r["risk"] >= threshold]
    out = {"rows": [], "threshold": threshold, "at_risk": len(risks),
           "covered": 0, "hidden": 0, "no_history": 0}
    if not risks:
        return out
    risk_by = {r["machine_id"]: r for r in risks}

    # Every failure in the fleet with its machine's model/type: ONE query. The
    # peer fallback needs other machines' failures too, so an IN list would not do.
    tickets, peers_model, peers_type, last_fail = {}, {}, {}, {}
    mach = {}
    for t in conn.execute(
            "SELECT t.id, t.machine_id, t.created_at, m.brand, m.model, m.type "
            "FROM mnt_tickets t JOIN mnt_machines m ON m.id=t.machine_id "
            "WHERE t.status NOT IN ('cancelled','rejected') "
            "ORDER BY t.created_at DESC, t.id DESC").fetchall():
        mid = t["machine_id"]
        mk = (_key(t["brand"]), _key(t["model"])) if _key(t["model"]) else None
        tk = _key(t["type"]) or None
        mach.setdefault(mid, (mk, tk))
        tickets.setdefault(mid, []).append(t["id"])
        last_fail.setdefault(mid, t["created_at"] or "")
        if mk:
            peers_model.setdefault(mk, []).append((mid, t["id"]))
        if tk:
            peers_type.setdefault(tk, []).append((mid, t["id"]))

    # Parts per failure, net of returns: ONE query.
    used = {}   # ticket_id -> {spare_id: qty}
    for u in conn.execute(
            "SELECT ticket_id, spare_id, -SUM(qty) q FROM mnt_stock_movements "
            "WHERE type IN ('issue','return') AND ticket_id IS NOT NULL AND spare_id IS NOT NULL "
            "GROUP BY ticket_id, spare_id").fetchall():
        if (u["q"] or 0) > 0:
            used.setdefault(u["ticket_id"], {})[u["spare_id"]] = float(u["q"])

    def basis_for(mid):
        own = tickets.get(mid, [])[:LAST_N]
        if any(t in used for t in own):
            return "machine", own
        mk, tk = mach.get(mid, (None, None))
        for kind, pool in (("model", peers_model.get(mk) if mk else None),
                           ("type", peers_type.get(tk) if tk else None)):
            ids = [t for m, t in (pool or []) if m != mid][:PEER_N]
            if any(t in used for t in ids):
                return kind, ids
        return None, []

    need = []   # (risk row, spare_id, qty, k, n, basis)
    for r in risks:
        basis, tids = basis_for(r["machine_id"])
        if not basis:
            out["no_history"] += 1
            continue
        per = {}
        for t in tids:
            for sid, q in used.get(t, {}).items():
                per.setdefault(sid, []).append(q)
        for sid, qs in per.items():
            if len(qs) / len(tids) >= MIN_SHARE:
                need.append((r, sid, math.ceil(sum(qs) / len(qs)), len(qs), len(tids), basis))
    if not need:
        return out

    sids = sorted({n[1] for n in need})
    spares = {s["id"]: s for s in _in(
        conn, "SELECT id, code, name, uom, stock_qty, reserved_qty, lead_time_days, vendor, "
              "spec, description, is_active FROM mnt_spare_parts WHERE id IN ({})", sids)}
    ph = ",".join("?" for _ in _CLOSED_STATUSES)
    on_order = {r["spare_id"]: float(r["q"] or 0) for r in _in(
        conn, "SELECT i.spare_id, SUM(CASE WHEN i.qty > COALESCE(i.received_qty,0) "
              "THEN i.qty - COALESCE(i.received_qty,0) ELSE 0 END) q "
              "FROM pr_items i JOIN pr_requests p ON p.id=i.pr_id "
              f"WHERE p.is_active=1 AND p.status NOT IN ({ph}) AND i.spare_id IN ({{}}) "
              "GROUP BY i.spare_id", sids, _CLOSED_STATUSES)}
    hidden = _hidden(conn, list(risk_by), last_fail)

    cover = {sid: max(0.0, float((s["stock_qty"] or 0) - (s["reserved_qty"] or 0)))
             + on_order.get(sid, 0.0) for sid, s in spares.items()}
    need.sort(key=lambda n: (-n[0]["risk"], n[1]))
    for r, sid, qty, k, n, basis in need:
        s = spares.get(sid)
        if not s or not s["is_active"]:
            continue
        if (r["machine_id"], sid) in hidden:
            out["hidden"] += 1
            continue
        take = min(cover[sid], qty)
        cover[sid] -= take
        short = qty - take
        if short <= 0:
            out["covered"] += 1
            continue
        lead = int(s["lead_time_days"] or 0)
        days = r["predicted_days"]
        out["rows"].append({
            "machine_id": r["machine_id"], "machine_code": r["code"], "machine_name": r["name"],
            "risk": r["risk"], "band": r["band"], "predicted_days": days,
            "spare_id": sid, "spare_code": s["code"], "spare_name": s["name"], "uom": s["uom"] or "pcs",
            "need": qty, "suggested": short,
            "on_hand": round(float((s["stock_qty"] or 0) - (s["reserved_qty"] or 0)), 2),
            "on_order": round(on_order.get(sid, 0.0), 2),
            "lead_days": lead,
            # lead time at/after the predicted failure: the part cannot arrive in time
            "lead_late": bool(lead and days is not None and lead >= days),
            "k": k, "n": n, "basis": basis,
        })
    return out


def _hidden(conn, machine_ids, last_fail):
    """{(machine_id, spare_id)} currently snoozed or dismissed. Latest row wins."""
    latest = {}
    for d in _in(conn, "SELECT machine_id, spare_id, action, until, created_at "
                       "FROM mnt_preorder_dismissals WHERE machine_id IN ({}) ORDER BY id",
                 machine_ids):
        latest[(d["machine_id"], d["spare_id"])] = d
    now = _now()
    out = set()
    for key, d in latest.items():
        if d["action"] == "snooze" and (d["until"] or "") > now:
            out.add(key)
        elif d["action"] == "dismiss" and (last_fail.get(key[0]) or "") <= (d["created_at"] or ""):
            out.add(key)   # until the machine fails again
    return out


def hide(conn, pairs, action, user):
    """Snooze / dismiss (machine_id, spare_id) pairs. One row each; latest wins."""
    if action not in ("snooze", "dismiss") or not pairs:
        return 0
    now = datetime.now(timezone.utc)
    until = (now + timedelta(days=SNOOZE_DAYS)).strftime(_TS) if action == "snooze" else None
    for mid, sid in pairs:
        conn.execute("INSERT INTO mnt_preorder_dismissals (machine_id, spare_id, action, until, "
                     "by_user, created_at) VALUES (?,?,?,?,?,?)",
                     (mid, sid, action, until, (user or {}).get("username"), now.strftime(_TS)))
    conn.commit()
    _CACHE.pop("n", None)
    return len(pairs)


def create_draft(conn, picks, user):
    """ONE draft PR for the picked suggestions. Returns (pr_id, pr_no) or (None, code).

    `picks` = [(machine_id, spare_id, qty)]. Only pairs that are a CURRENT suggestion
    are accepted (a stale or forged pair is dropped); qty must be > 0 and is capped
    at 10x the suggestion so a typo cannot order a warehouse. Never submits."""
    from app.approvals import services as proc
    from app.maintenance.services import audit

    current = {(r["machine_id"], r["spare_id"]): r for r in suggestions(conn)["rows"]}
    lines = {}   # spare_id -> [qty, [rows]]
    for mid, sid, qty in picks:
        r = current.get((mid, sid))
        if not r or not (qty and qty > 0):
            continue
        slot = lines.setdefault(sid, [0.0, []])
        slot[0] += min(float(qty), r["suggested"] * 10)
        slot[1].append(r)
    if not lines:
        return None, "pp_nothing_picked"
    first = max((r for _q, rs in lines.values() for r in rs), key=lambda r: r["risk"])
    codes = sorted({r["machine_code"] for _q, rs in lines.values() for r in rs})
    spares = {s["id"]: s for s in _in(
        conn, "SELECT id, code, name, uom, spec, description, vendor, stock_qty "
              "FROM mnt_spare_parts WHERE id IN ({})", list(lines))}
    items = []
    for sid, (qty, rs) in lines.items():
        s = spares[sid]
        items.append({
            "item": f"{s['code']} — {s['name'] or ''}".strip(" —"),
            "description": s["spec"] or s["description"] or "",
            "unit": s["uom"] or "Pcs", "qty": qty,
            "current_stock": float(s["stock_qty"] or 0),
            "vendor": s["vendor"] or None, "spare_id": sid, "unit_price": 0,
            "notes": "; ".join(f"{r['machine_code']} risk {r['risk']}%, used in "
                               f"{r['k']}/{r['n']} failures ({r['basis']})" for r in rs),
        })
    header = {
        "title": f"Predictive pre-order — {', '.join(codes)}"[:200],
        "request_for": "Maintenance spare parts before predicted failure",
        "department": "Maintenance",
        "notes": (f"Suggested pre-order: machine(s) {', '.join(codes)} at/above failure-risk "
                  f"threshold {wf.num(conn, 'preorder_risk_threshold'):g}%. "
                  "Quantities net of stock on hand and open requests."),
    }
    pr_id, pr_no = proc.create_pr(header, items, user, submit=False, priced=False)
    proc.link_source(pr_id, "maintenance", f"{SOURCE_PREFIX}{first['machine_id']}", user)
    audit(conn, user, "preorder_draft", "machine", first["machine_id"],
          comment=f"{pr_no}: " + ", ".join(i["item"] for i in items))
    conn.commit()
    _CACHE.pop("n", None)
    return pr_id, pr_no


# --- /my-work count + weekly bell -------------------------------------------
_CACHE = {}
_TTL = 600   # shortcut: per-process 10-min cache of the count; fine for a badge, not for decisions


def pending_count(conn):
    hit = _CACHE.get("n")
    if hit and time.time() - hit[1] < _TTL:
        return hit[0]
    n = len(suggestions(conn)["rows"])
    _CACHE["n"] = (n, time.time())
    return n


def weekly_bell(conn):
    """At most one bell per ISO week to the maintenance managers, opportunistic
    (dashboard load, re-checked at most hourly per process). The week is claimed
    with a conditional UPDATE before sending, so two workers cannot both send it.
    Never raises."""
    try:
        y, w, _ = datetime.now(timezone.utc).isocalendar()
        week = f"{y}-W{w:02d}"
        seen = _CACHE.get("bell")
        if seen and (seen[0] == week or time.time() - seen[1] < 3600):
            return False
        _CACHE["bell"] = ("", time.time())
        row = conn.execute("SELECT value FROM mnt_settings WHERE key='preorder_bell_week'").fetchone()
        if row and row["value"] == week:
            _CACHE["bell"] = (week, time.time())
            return False
        rows = suggestions(conn)["rows"]
        if not rows:
            return False          # nothing this hour; look again later in the week
        conn.execute("INSERT OR IGNORE INTO mnt_settings (key,value) VALUES ('preorder_bell_week','')")
        cur = conn.execute("UPDATE mnt_settings SET value=? WHERE key='preorder_bell_week' "
                           "AND COALESCE(value,'')<>?", (week, week))
        conn.commit()
        _CACHE["bell"] = (week, time.time())
        if not (cur.rowcount or 0) > 0:
            return False          # another worker sent it
        from app.maintenance import services as msvc
        users = (msvc._role_usernames(conn, "maintenance_manager")
                 or msvc._role_usernames(conn, "super_admin"))
        if not users:
            return False
        machines = len({r["machine_id"] for r in rows})
        msvc._PENDING_NOTES.setdefault(conn, []).append(
            (users, "Suggested spare-part pre-orders",
             "%s parts suggested for %s high-risk machines — review before they fail.",
             (len(rows), machines), "/maintenance/pre-orders", "warning", False))
        msvc._flush_notes(conn)
        return True
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return False
