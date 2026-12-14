"""
Garments IO — line engineering lane (balance).

  * operation bulletin (planning.pln_ops) view + editor, skill mapping, copy by style;
  * Yamazumi per station: planned (bulletin SMV x assignment share) or actual
    (measured cycle time from the scan ledger);
  * AI operator allocation: greedy cover -> greedy fill -> split -> local search,
    minimising the slowest operation's pitch (min-max), skills first;
  * machine needs vs the line's machines (maintenance register, down ones excluded);
  * realistic hourly targets from present operators x efficiency / SMV, pushed to
    the MES through its own save_hourly;
  * live WIP between operations + bottleneck, SMV deviation per operator.

Reads other modules through their services; writes pln_ops (planning has no
update/skill CRUD), gio_assignments (shared, ours to plan) and gio_balance_log.
Services return data, or (ok, i18n_key) for writes. The caller commits.
"""
import re
import statistics
from datetime import date, datetime, timedelta, timezone

from app.gio import core
from app.gio.constants import OUTPUT_RESULTS, PROCESSED_RESULTS

GAP_MAX_MIN = 20.0           # longer than this between two scans of one operator = a break
MIN_DEV_PCS = 10             # SMV deviation needs at least this many pieces today
TRAIN_EFF = 0.5              # assumed efficiency of an operator with no skill on an operation
MAX_OPS_PER_OPERATOR = 2     # an operator splits across at most two light operations
SPLIT_STEPS = (0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9)
PART_STEPS = (0.2, 0.3, 0.5)
IMPROVE_ROUNDS = 150
EFF_DAYS = 5                 # line efficiency history window for realistic targets
MAX_OP_SMV = 60.0
MAX_OP_OPERATORS = 50
INF = float("inf")


# ------------------------------------------------------------------ small helpers
def _dt(ts):
    try:
        return datetime.strptime(str(ts)[:19], "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def _days_ago(wd, n):
    return (date.fromisoformat(str(wd)[:10]) - timedelta(days=n)).isoformat()


def _uname(user):
    return (user or {}).get("username") or "system"


def _in(ids):
    return ",".join("?" * len(ids))


def _log(conn, action, user, line_id=None, order_id=None, ref_id=None, detail=""):
    conn.execute("INSERT INTO gio_balance_log (ts, work_date, action, line_id, order_id, ref_id, detail, "
                 "created_by) VALUES (?,?,?,?,?,?,?,?)",
                 (core.now_utc(), core.work_date(), action, line_id, order_id, ref_id,
                  core.clean(detail, 1000), _uname(user)))


def last_log(conn, action, line_id=None, order_id=None):
    q, a = "SELECT * FROM gio_balance_log WHERE action=?", [action]
    if line_id:
        q += " AND line_id=?"
        a.append(line_id)
    if order_id:
        q += " AND order_id=?"
        a.append(order_id)
    try:
        r = conn.execute(q + " ORDER BY id DESC LIMIT 1", a).fetchone()
    except Exception:
        conn.rollback()
        return None
    return dict(r) if r else None


def names(conn, ids):
    ids = sorted({i for i in ids if i})
    if not ids:
        return {}
    rows = conn.execute(f"SELECT id, employee_code, employee_name FROM prob_employees WHERE id IN ({_in(ids)})",
                        ids).fetchall()
    return {r["id"]: {"name": r["employee_name"], "code": r["employee_code"]} for r in rows}


def _stations(conn, line_id):
    return {r["employee_id"]: r["station"] for r in conn.execute(
        "SELECT employee_id, station FROM gio_operators WHERE line_id=?", (line_id,)).fetchall()}


def order_row(conn, order_id):
    r = conn.execute("SELECT id, order_no, buyer, style_ref, style_name, qty, status FROM ord_orders WHERE id=?",
                     (core.as_id(order_id) or 0,)).fetchone()
    return dict(r) if r else None


def order_smv(conn, order_id):
    """Garment SMV: the bulletin's sum, else the platform's canonical resolver."""
    s = sum(float(o["smv"] or 0) for o in core.bulletin(conn, order_id))
    if s > 0:
        return round(s, 3)
    try:
        from app.services.smv import smv_for
        return float(smv_for(conn, order_id=order_id).get("smv") or 0)
    except Exception:
        conn.rollback()
        return 0.0


# ----------------------------------------------------------------------- skills
def skill_names(conn):
    try:
        rows = conn.execute("SELECT DISTINCT operation FROM ppl_skills WHERE operation IS NOT NULL "
                            "ORDER BY operation").fetchall()
    except Exception:
        conn.rollback()
        return []
    return [r["operation"] for r in rows if (r["operation"] or "").strip()]


def suggest_skill(name, skill_list):
    """Best-guess skill for an operation name: exact, else the longest overlap."""
    n = (name or "").strip().lower()
    if not n:
        return None
    for s in skill_list:
        if s.lower() == n:
            return s
    hits = [s for s in skill_list if s.lower() in n or n in s.lower()]
    return max(hits, key=len) if hits else None


def skill_rows(conn, employee_ids):
    ids = sorted({i for i in employee_ids if i})
    if not ids:
        return []
    try:
        return [dict(r) for r in conn.execute(
            f"SELECT employee_id, operation, level, efficiency_pct FROM ppl_skills WHERE employee_id IN ({_in(ids)})",
            ids).fetchall()]
    except Exception:
        conn.rollback()
        return []


def capability(sk):
    """(efficiency fraction, level, training?) of one operator on one operation.
    'training' = no skill record at all. A level-1 record (the ppl_skills default) is a
    real skill: its efficiency already makes it slower, and flagging it as training
    left such operators idle and labelled "no skill record"."""
    if not sk:
        return TRAIN_EFF, 0, True
    lvl = core.as_int(sk.get("level"), 0, 9, 0)
    pct = core.as_float(sk.get("efficiency_pct"), 0, 1000)
    e = pct / 100.0 if pct else (lvl * 0.2 if lvl else TRAIN_EFF)
    return min(max(e, 0.2), 1.5), lvl, False


def _op_key(op):
    return (op.get("skill_op") or op.get("name") or "").strip().lower()


def _cap_table(ops, emp_ids, skills):
    sk = {}
    for s in skills or []:
        k = (s.get("operation") or "").strip().lower()
        if s.get("employee_id") and k:
            sk[(s["employee_id"], k)] = s
    return {(e, o["id"]): capability(sk.get((e, _op_key(o)))) for o in ops for e in emp_ids}


# ------------------------------------------------------------- AI allocation
class _Plan:
    """Mutable assignment state with incremental pitch / training / level sums."""

    def __init__(self, ops, emps, cap):
        self.emps = list(emps)
        self.cap = cap
        self.smv = {o["id"]: float(o["smv"]) for o in ops}
        self.A = {o["id"]: {} for o in ops}
        self.P = {o["id"]: INF for o in ops}
        self.L = {e: 0.0 for e in self.emps}
        self.n = {e: 0 for e in self.emps}
        self.train = 0
        self.lvl = 0.0

    def _repitch(self, o):
        c = sum(s * self.cap[(e, o)][0] for e, s in self.A[o].items())
        self.P[o] = round(self.smv[o] / c, 4) if c > 0 else INF

    def set(self, o, e, share):
        old = self.A[o].get(e, 0.0)
        share = round(max(share, 0.0), 4)
        eff, lvl, tr = self.cap[(e, o)]
        if old:
            self.n[e] -= 1
            self.train -= 1 if tr else 0
            self.lvl -= lvl * old
            del self.A[o][e]
        if share > 1e-6:
            self.A[o][e] = share
            self.n[e] += 1
            self.train += 1 if tr else 0
            self.lvl += lvl * share
        self.L[e] = round(self.L[e] - old + (share if share > 1e-6 else 0.0), 4)
        self._repitch(o)

    def score(self):
        unmanned = sum(1 for a in self.A.values() if not a)
        return (unmanned, self.train, tuple(sorted(self.P.values(), reverse=True)), -round(self.lvl, 2))

    def try_(self, changes):
        old = [(o, e, self.A[o].get(e, 0.0)) for o, e, _ in changes]
        for o, e, s in changes:
            self.set(o, e, s)
        ok = all(self.L[e] <= 1.0001 and self.n[e] <= MAX_OPS_PER_OPERATOR for _, e, _ in changes)
        sc = self.score() if ok else None
        for o, e, s in reversed(old):
            self.set(o, e, s)
        return sc

    def bottleneck(self):
        return max(self.A, key=lambda o: (self.P[o], self.smv[o])) if self.A else None

    def moves(self):
        b = self.bottleneck()
        out = []
        on_b = self.A[b]
        for o, a in self.A.items():
            if o == b:
                continue
            for e, s in list(a.items()):
                # all of e's share on o moves to the bottleneck (op count unchanged or lower)
                out.append([(o, e, 0.0), (b, e, on_b.get(e, 0.0) + s)])
                if e in on_b or self.n[e] < MAX_OPS_PER_OPERATOR:
                    for st in PART_STEPS:   # part of it: e splits between o and the bottleneck
                        if s - st >= 0.1:
                            out.append([(o, e, s - st), (b, e, on_b.get(e, 0.0) + st)])
                for e2, s1 in on_b.items():   # swap places with someone on the bottleneck
                    if e2 != e and e2 not in a and e not in on_b:
                        out.append([(b, e2, 0.0), (o, e, 0.0), (b, e, s1), (o, e2, s)])
        # trainees: swap with a skilled operator elsewhere
        for o, a in self.A.items():
            for e, s in a.items():
                if not self.cap[(e, o)][2]:
                    continue
                for x, ax in self.A.items():
                    if x == o:
                        continue
                    for f, s2 in ax.items():
                        if f != e and f not in a and e not in ax and not self.cap[(f, o)][2]:
                            out.append([(o, e, 0.0), (x, f, 0.0), (o, f, s), (x, e, s2)])
        return out


def _cover(plan, ops):
    """Every operation one operator, scarcest skill first, best efficiency wins."""
    free = list(plan.emps)

    def skilled(e, o):
        return not plan.cap[(e, o)][2]

    order = sorted(ops, key=lambda o: (sum(1 for e in free if skilled(e, o["id"])), -float(o["smv"]),
                                       o.get("seq") or 0, o["id"]))
    for o in order:
        if not free:
            break
        cands = [e for e in free if skilled(e, o["id"])] or free
        e = max(cands, key=lambda x: (plan.cap[(x, o["id"])][0], plan.cap[(x, o["id"])][1], -plan.emps.index(x)))
        plan.set(o["id"], e, 1.0)
        free.remove(e)
    return free


def _fill(plan, free):
    """Spare operators go where they lift output most (skilled placements only)."""
    while free:
        cur = plan.score()
        best = None
        for e in free:
            for o in plan.A:
                sc = plan.try_([(o, e, 1.0)])
                if sc is not None and sc < cur and (best is None or sc < best[0]):
                    best = (sc, e, o)
        if not best:
            break
        plan.set(best[2], best[1], 1.0)
        free.remove(best[1])
    return free


def _split(plan):
    """More operations than operators: light operations share one operator."""
    for o in sorted([o for o, a in plan.A.items() if not a], key=lambda o: -plan.smv[o]):
        best = None
        for e in plan.emps:
            if plan.n[e] != 1:
                continue
            j = next(x for x, a in plan.A.items() if e in a)
            for s in SPLIT_STEPS:
                if plan.A[j][e] - s < 0.1:
                    continue
                sc = plan.try_([(j, e, plan.A[j][e] - s), (o, e, s)])
                if sc is not None and (best is None or sc < best[0]):
                    best = (sc, [(j, e, plan.A[j][e] - s), (o, e, s)])
        if best:
            for ch in best[1]:
                plan.set(*ch)


def _improve(plan):
    for _ in range(IMPROVE_ROUNDS):
        cur = plan.score()
        best = None
        for ch in plan.moves():
            sc = plan.try_(ch)
            if sc is not None and sc < cur and (best is None or sc < best[0]):
                best = (sc, ch)
        if not best:
            break
        for o, e, s in best[1]:
            plan.set(o, e, s)


def evaluate(ops, assign, cap, people=None):
    """Rows + line numbers for one assignment {op_id: {employee_id: share 0..1}}.
    pitch = SMV / sum(share x efficiency); the slowest pitch sets the line's output."""
    people = people or {}
    rows, used, total_smv = [], {}, 0.0
    pmax, bop, unmanned, training = 0.0, None, 0, 0
    for o in ops:
        smv = float(o.get("smv") or 0)
        a = assign.get(o["id"]) or {}
        who = []
        capsum = 0.0
        for e, s in sorted(a.items(), key=lambda kv: -kv[1]):
            eff, lvl, tr = cap.get((e, o["id"]), (TRAIN_EFF, 0, True))
            capsum += s * eff
            used[e] = used.get(e, 0) + 1
            training += 1 if tr else 0
            who.append({"employee_id": e, "share_pct": round(s * 100), "eff_pct": round(eff * 100),
                        "level": lvl, "training": tr, **(people.get(e) or {"name": "#%s" % e, "code": ""})})
        pitch = smv / capsum if capsum > 0 and smv > 0 else None
        if smv > 0 and not a:
            unmanned += 1
        if smv > 0:
            total_smv += smv
        if pitch and pitch > pmax:
            pmax, bop = pitch, o
        rows.append({"op_id": o["id"], "seq": o.get("seq"), "name": o.get("name"), "smv": smv,
                     "skill": o.get("skill_op"), "who": who, "capacity": round(capsum, 2),
                     "pitch": round(pitch, 3) if pitch else None,
                     "out_hr": round(60.0 / pitch, 1) if pitch else None, "unmanned": smv > 0 and not a})
    for r in rows:
        r["is_bottleneck"] = bop is not None and r["op_id"] == bop["id"]
        for w in r["who"]:
            if w["training"]:
                w["why"] = "training"
            elif used.get(w["employee_id"], 0) > 1:
                w["why"] = "split"
            elif len(r["who"]) > 1:
                w["why"] = "helper"
            else:
                w["why"] = "best"
    n = len(used)
    out_hr = round(60.0 / pmax, 1) if pmax > 0 and not unmanned else 0.0
    eff = round(out_hr * total_smv / (n * 60.0) * 100.0, 1) if n and out_hr else 0.0
    return {"rows": rows, "output_per_hour": out_hr, "efficiency": eff, "operators_used": n,
            "bottleneck_op": bop.get("name") if bop else None, "bottleneck_pitch": round(pmax, 3) if pmax else None,
            "unmanned": unmanned, "training": training, "total_smv": round(total_smv, 3)}


def allocate(ops, operators, skills):
    """Pure: bulletin ops [{id, seq, name, smv, skill_op}] x present operators
    [{employee_id, ...}] x skills [{employee_id, operation, level, efficiency_pct}]
    -> {assign: {op_id: {employee_id: share}}, idle: [employee_id], ...evaluate()}.
    Greedy cover (scarcest skill first) -> greedy fill of spare skilled operators
    -> split operators across light operations when they are fewer than the ops
    -> local search (move / part-move / swap / trainee swap) on the bottleneck.
    Objective, in order: no unmanned operation, fewest trainees, lowest pitches
    (sorted, so the slowest operation first), highest skill level."""
    work = [o for o in ops if float(o.get("smv") or 0) > 0]
    emps = []
    for p in operators:
        e = p.get("employee_id")
        if e and e not in emps:
            emps.append(e)
    cap = _cap_table(work, emps, skills)
    plan = _Plan(work, emps, cap)
    if work and emps:
        free = _cover(plan, work)
        free = _fill(plan, free)
        _split(plan)
        _improve(plan)
    people = {p["employee_id"]: {"name": p.get("employee_name") or p.get("name") or "#%s" % p["employee_id"],
                                 "code": p.get("employee_code") or p.get("code") or ""} for p in operators
              if p.get("employee_id")}
    res = evaluate(ops, plan.A, cap, people)
    res["assign"] = {o: dict(a) for o, a in plan.A.items()}
    res["idle"] = [e for e in emps if plan.n[e] == 0]
    res["cap"] = cap
    return res


# ------------------------------------------------------------ assignments
def assignments(conn, line_id, wd=None):
    """Today's placements that still carry work: share_pct 0 = moved away (capture's
    one-tap move keeps the old row at 0), NULL = the whole operation (100)."""
    return [dict(r) for r in conn.execute(
        "SELECT id, op_id, employee_id, share_pct, station, source, order_id, created_by, created_at "
        "FROM gio_assignments WHERE work_date=? AND line_id=? AND COALESCE(share_pct,100) > 0 "
        "ORDER BY station, id",
        (wd or core.work_date(), line_id)).fetchall()]


def _present_operators(conn, line_id, wd):
    ops = core.line_operators(conn, line_id)
    here = core.present_today(conn, [o["employee_id"] for o in ops], wd)
    return [o for o in ops if o["employee_id"] in here], [o for o in ops if o["employee_id"] not in here]


def allocation(conn, line_id, order_id=None):
    """Proposal vs current for one line today."""
    ln = core.line(conn, line_id)
    if not ln:
        return None
    wd = core.work_date()
    oid = core.as_id(order_id) or core.running_order(conn, ln["id"], wd)
    ops = core.bulletin(conn, oid) if oid else []
    sk_names = skill_names(conn)
    for o in ops:
        o["skill_op"] = o.get("skill_op") or suggest_skill(o["name"], sk_names)
    present, absent = _present_operators(conn, ln["id"], wd)
    cur_rows = [a for a in assignments(conn, ln["id"], wd) if a["op_id"] in {o["id"] for o in ops}]
    emp_all = {p["employee_id"] for p in present} | {a["employee_id"] for a in cur_rows}
    skills = skill_rows(conn, emp_all)
    people = names(conn, emp_all)
    for p in present:
        p.update({"name": p["employee_name"], "code": p["employee_code"]})
    prop = allocate(ops, present, skills)
    cur = None
    if cur_rows:
        assign = {}
        for a in cur_rows:
            assign.setdefault(a["op_id"], {})[a["employee_id"]] = (a["share_pct"] or 100) / 100.0
        cap = _cap_table(ops, list(emp_all), skills)
        cur = evaluate(ops, assign, cap, people)
    by_cur = {r["op_id"]: r for r in (cur or {}).get("rows", [])}
    for r in prop["rows"]:
        r["current"] = by_cur.get(r["op_id"], {}).get("who", [])
    return {"line": ln, "work_date": wd, "order_id": oid, "order": core.order_label(conn, oid) if oid else None,
            "ops": ops, "present": present, "absent": absent,
            "idle": [people.get(e) or {"name": "#%s" % e} for e in prop["idle"]],
            "proposal": prop, "current": cur, "last": last_log(conn, "allocate", line_id=ln["id"])}


def apply_allocation(conn, line_id, user, order_id=None):
    """Write the proposal as today's plan for the line (replaces today's rows)."""
    a = allocation(conn, line_id, order_id)
    if not a:
        return False, "gio.err.no_line"
    if not a["order_id"] or not a["ops"]:
        return False, "gio.balance.err.no_bulletin"
    rows = [(r["op_id"], w) for r in a["proposal"]["rows"] for w in r["who"]]
    if not rows:
        return False, "gio.balance.err.no_operators"
    lid, wd, now = a["line"]["id"], a["work_date"], core.now_utc()
    st = _stations(conn, lid)
    try:
        conn.execute("DELETE FROM gio_assignments WHERE work_date=? AND line_id=?", (wd, lid))
        # an operator moved here from another line still has today's placement there; the
        # unique (work_date, op_id, employee_id) index made the whole apply fail when both
        # lines run the same order. One person sits on one line: the stale row goes.
        emp = sorted({w["employee_id"] for _, w in rows})
        conn.execute(f"DELETE FROM gio_assignments WHERE work_date=? AND employee_id IN ({_in(emp)})", [wd] + emp)
        for op_id, w in rows:
            conn.execute("INSERT INTO gio_assignments (work_date, line_id, order_id, op_id, employee_id, station, "
                         "share_pct, source, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                         (wd, lid, a["order_id"], op_id, w["employee_id"], st.get(w["employee_id"]),
                          w["share_pct"], "ai", _uname(user), now))
        p = a["proposal"]
        _log(conn, "allocate", user, lid, a["order_id"], None,
             "rows=%d out_hr=%s eff=%s bottleneck=%s" % (len(rows), p["output_per_hour"], p["efficiency"],
                                                         p["bottleneck_op"]))
    except Exception:
        conn.rollback()
        return False, "gio.balance.err.save"
    return True, "gio.balance.msg.applied"


# ------------------------------------------------------------------ scans
def scan_rows(conn, wd_from, wd_to, line_id=None):
    q = ("SELECT id, ts, work_date, line_id, order_id, op_id, employee_id, qty, result FROM gio_scans "
         "WHERE voided=0 AND work_date>=? AND work_date<=?")
    a = [wd_from, wd_to]
    if line_id:
        q += " AND line_id=?"
        a.append(line_id)
    try:
        return [dict(r) for r in conn.execute(q + " ORDER BY ts, id", a).fetchall()]
    except Exception:
        conn.rollback()
        return []


def cycle_stats(rows, gap_max=GAP_MAX_MIN):
    """Pure: measured minutes per piece per (work_date, employee_id, op_id).
    A scan closes the cycle that began at the SAME operator's previous scan:
    gap minutes / pieces in this scan. Gaps longer than gap_max are breaks.
    The robust median of those cycles is the operator's actual time."""
    by = {}
    for r in rows or []:
        if r.get("employee_id") and r.get("op_id"):
            by.setdefault((str(r["work_date"])[:10], r["employee_id"]), []).append(r)
    out = {}
    for (wd, emp), rs in by.items():
        rs.sort(key=lambda r: (str(r["ts"]), r.get("id") or 0))
        prev = None
        for r in rs:
            t, q = _dt(r["ts"]), core.as_int(r.get("qty"), 0, core.MAX_QTY, 0)
            s = out.setdefault((wd, emp, r["op_id"]), {"cycles": [], "pcs": 0})
            s["pcs"] += q
            if prev and t and q > 0:
                gap = (t - prev).total_seconds() / 60.0
                if 0 < gap <= gap_max:
                    s["cycles"].append(gap / q)
            prev = t or prev
    for s in out.values():
        s["median"] = round(statistics.median(s["cycles"]), 4) if s["cycles"] else None
    return out


# --------------------------------------------------------------- Yamazumi
def line_view(conn, line_id, order_id=None, mode="planned"):
    """Stations x stacked work content vs pitch (balanced) and takt (target)."""
    ln = core.line(conn, line_id)
    if not ln:
        return None
    wd = core.work_date()
    oid = core.as_id(order_id) or core.running_order(conn, ln["id"], wd)
    ops = core.bulletin(conn, oid) if oid else []
    opmap = {o["id"]: o for o in ops}
    asg = [a for a in assignments(conn, ln["id"], wd) if a["op_id"] in opmap]
    tot = {}
    for a in asg:
        tot[a["op_id"]] = tot.get(a["op_id"], 0.0) + (a["share_pct"] or 100) / 100.0
    st_codes = _stations(conn, ln["id"])
    for a in asg:
        st_codes.setdefault(a["employee_id"], a["station"])
    loads = {}       # employee_id -> {op_id: minutes per garment}
    basis = "bulletin"
    measured = {}
    if mode == "actual":
        basis = "actual"
        stats = cycle_stats(scan_rows(conn, wd, wd, ln["id"]))
        scanners = {}
        for (d, e, o), s in stats.items():
            if o in opmap and s["median"] is not None:
                measured[(e, o)] = s
                scanners[o] = scanners.get(o, 0) + 1
        share = {(a["employee_id"], a["op_id"]): (a["share_pct"] or 100) / 100.0 for a in asg}
        for (e, o), s in measured.items():
            frac = share[(e, o)] / tot[o] if (e, o) in share and tot.get(o) else 1.0 / scanners[o]
            loads.setdefault(e, {})[o] = s["median"] * frac
    elif asg:
        basis = "assignments"
        for a in asg:
            o = opmap[a["op_id"]]
            frac = ((a["share_pct"] or 100) / 100.0) / tot[a["op_id"]]
            loads.setdefault(a["employee_id"], {})
            loads[a["employee_id"]][o["id"]] = loads[a["employee_id"]].get(o["id"], 0.0) + float(o["smv"] or 0) * frac
    people = names(conn, loads.keys())
    stations = []
    if basis == "bulletin":
        from app.planning.services import balance_metrics
        bm = balance_metrics(ops)
        for r in bm["rows"]:
            stations.append({"key": "op%s" % r["id"], "label": "%s. %s" % (r["seq"], r["name"]),
                             "sub": "x%s" % (r.get("operators") or 0),
                             "segs": [{"op_id": r["id"], "name": r["name"], "load": round(r["pitch"], 3)}],
                             "total": round(r["pitch"], 3)})
        n = bm["total_operators"]
        total = bm["total_smv"]
        m = {"line_efficiency": bm["line_efficiency"], "output_per_hour": bm["output_per_hour"],
             "bottleneck_op": bm["bottleneck_op"], "bottleneck_time": bm["bottleneck_time"],
             "unmanned": bm["unmanned_ops"]}
    else:
        for e, segs in loads.items():
            p = people.get(e) or {"name": "#%s" % e, "code": ""}
            sg = [{"op_id": o, "name": opmap[o]["name"], "load": round(v, 3)}
                  for o, v in sorted(segs.items(), key=lambda kv: (opmap[kv[0]]["seq"] or 0, kv[0]))]
            stations.append({"key": "e%s" % e, "label": st_codes.get(e) or p["code"] or p["name"],
                             "sub": p["name"], "segs": sg, "total": round(sum(s["load"] for s in sg), 3),
                             "first_seq": min((opmap[s["op_id"]]["seq"] or 0) for s in sg)})
        stations.sort(key=lambda s: (s["first_seq"], s["label"] or ""))
        n = len(stations)
        total = sum(s["total"] for s in stations)
        worst = max(stations, key=lambda s: s["total"]) if stations else None
        bmax = worst["total"] if worst else 0
        covered = {s["op_id"] for st in stations for s in st["segs"]}
        m = {"line_efficiency": round(total / (n * bmax) * 100.0, 1) if n and bmax else 0.0,
             "output_per_hour": round(60.0 / bmax, 1) if bmax else 0.0,
             "bottleneck_op": max(worst["segs"], key=lambda s: s["load"])["name"] if worst else None,
             "bottleneck_time": round(bmax, 3), "bottleneck_station": worst["label"] if worst else None,
             "unmanned": sum(1 for o in ops if float(o["smv"] or 0) > 0 and o["id"] not in covered)}
    m["pitch"] = round(total / n, 3) if n else 0.0
    m["balance_loss"] = round(100.0 - m["line_efficiency"], 1) if m["line_efficiency"] else None
    m["stations"] = n
    m["total"] = round(total, 3)
    t = targets(conn, ln["id"]) or {}
    tph = t.get("tph") or 0
    if oid and oid != t.get("order_id"):   # viewing another order: takt from ITS garment SMV
        osmv = order_smv(conn, oid)
        tph = int((t.get("present") or 0) * 60 * (t.get("eff") or 0) / 100.0 / osmv) if osmv > 0 else 0
    m["tph"] = tph
    m["takt"] = round(60.0 / tph, 3) if tph else None
    for s in stations:
        s["over_takt"] = bool(m["takt"]) and s["total"] > m["takt"]
    return {"line": ln, "work_date": wd, "order_id": oid, "order": core.order_label(conn, oid) if oid else None,
            "ops": ops, "mode": mode, "basis": basis, "stations": stations, "m": m,
            "orders": bulletin_orders(conn, limit=60)}


def chart_data(view):
    """Chart.js stacked bar: one dataset per operation, one bar per station."""
    labels = [s["label"] for s in view["stations"]]
    ds = []
    for i, o in enumerate(view["ops"]):
        data = []
        for s in view["stations"]:
            data.append(sum(g["load"] for g in s["segs"] if g["op_id"] == o["id"]) or 0)
        if any(data):
            ds.append({"label": "%s. %s" % (o["seq"], o["name"]), "data": data, "tone": i % 2})
    return {"labels": labels, "datasets": ds, "over": [s["over_takt"] for s in view["stations"]],
            "pitch": view["m"]["pitch"], "takt": view["m"]["takt"]}


# --------------------------------------------------------------- machines
_ALIASES = {
    "snls": "lockstitch", "singleneedle": "lockstitch", "singleneedlelockstitch": "lockstitch",
    "lockstitch": "lockstitch", "sewingmachine": "lockstitch", "plainmachine": "lockstitch",
    "dnls": "doubleneedle", "doubleneedle": "doubleneedle", "twinneedle": "doubleneedle",
    "overlock": "overlock", "ol": "overlock", "serger": "overlock", "safetystitch": "overlock",
    "fol": "feedoffarm", "feedoffarm": "feedoffarm", "chainstitch": "chainstitch",
    "bartack": "bartack", "buttonhole": "buttonhole", "buttonattach": "buttonattach",
    "buttonsew": "buttonattach", "waistband": "waistband", "flatlock": "flatlock",
    "coverstitch": "flatlock", "kansai": "kansai", "beltloop": "beltloop",
}
_ALIAS_PREFIX = sorted(_ALIASES, key=len, reverse=True)


def machine_key(text):
    k = re.sub(r"[^a-z0-9]", "", (text or "").lower())
    if not k:
        return ""
    if k in _ALIASES:
        return _ALIASES[k]
    for a in _ALIAS_PREFIX:
        if len(a) >= 4 and k.startswith(a):
            return _ALIASES[a]
    return k


def machines(conn, line_id):
    """Machines the running order needs per type vs what the line has running."""
    ln = core.line(conn, line_id)
    if not ln:
        return None
    wd = core.work_date()
    oid = core.running_order(conn, ln["id"], wd)
    ops = core.bulletin(conn, oid) if oid else []
    opmap = {o["id"]: o for o in ops}
    asg = [a for a in assignments(conn, ln["id"], wd) if a["op_id"] in opmap]
    need, label, op_names = {}, {}, {}
    if asg:
        who = {}
        for a in asg:
            k = machine_key(opmap[a["op_id"]]["machine"])
            if k:
                who.setdefault(k, set()).add(a["employee_id"])
        need = {k: len(v) for k, v in who.items()}
    for o in ops:
        k = machine_key(o["machine"])
        if not k:
            continue
        label.setdefault(k, o["machine"])
        op_names.setdefault(k, []).append(o["name"])
        if not asg:
            need[k] = need.get(k, 0) + max(core.as_int(o["operators"], 0, MAX_OP_OPERATORS, 1) or 1, 1)
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT id, code, name, type, status FROM mnt_machines WHERE COALESCE(is_active,1)=1 "
            "AND status <> 'decommissioned' AND LOWER(TRIM(COALESCE(line_no,'')))=LOWER(TRIM(?)) "
            "ORDER BY code", (ln["name"],)).fetchall()]
    except Exception:
        conn.rollback()
        rows = []
    try:
        from app.maintenance.mes_bridge import down_machines
        down_ids = {d["id"] for d in down_machines()}
    except Exception:
        down_ids = set()
    have, down, spare = {}, {}, []
    for m in rows:
        keys = {machine_key(m["type"]), machine_key(m["name"])}
        k = next((x for x in keys if x in need), None) or machine_key(m["type"]) or machine_key(m["name"])
        is_down = m["id"] in down_ids or m["status"] != "running"
        m["down"] = is_down
        if k in need:
            (down if is_down else have).setdefault(k, []).append(m)
        else:
            spare.append(m)
    types = []
    for k in sorted(need, key=lambda x: (-(need[x] - len(have.get(x, []))), label.get(x, x))):
        ok = len(have.get(k, []))
        types.append({"key": k, "label": label.get(k, k), "need": need[k], "ok": ok,
                      "down": len(down.get(k, [])), "gap": max(need[k] - ok, 0),
                      "ops": op_names.get(k, []), "codes": [m["code"] for m in have.get(k, [])],
                      "down_codes": [m["code"] for m in down.get(k, [])]})
    short = {t["key"] for t in types if t["gap"]}
    people = names(conn, [a["employee_id"] for a in asg])
    who_by_op = {}
    for a in asg:
        p = people.get(a["employee_id"]) or {"name": "#%s" % a["employee_id"]}
        who_by_op.setdefault(a["op_id"], []).append({"name": p["name"], "station": a["station"],
                                                     "share_pct": a["share_pct"]})
    layout = [{"seq": o["seq"], "name": o["name"], "machine": o["machine"], "key": machine_key(o["machine"]),
               "short": machine_key(o["machine"]) in short, "who": who_by_op.get(o["id"], [])} for o in ops]
    return {"line": ln, "work_date": wd, "order_id": oid, "order": core.order_label(conn, oid) if oid else None,
            "types": types, "spare": spare, "layout": layout, "machines_total": len(rows),
            "need_total": sum(need.values()), "gap_total": sum(t["gap"] for t in types),
            "down_total": sum(t["down"] for t in types) + sum(1 for m in spare if m["down"]),
            "basis": "assignments" if asg else "bulletin"}


# ------------------------------------------------------------------ targets
def line_efficiency(conn, line_id, wd=None):
    """The line's measured efficiency over the previous EFF_DAYS (MES), else the setting."""
    wd = wd or core.work_date()
    try:
        from app.planning.services import _mes_rows, measured
        rows = [r for r in _mes_rows(conn, line_id=line_id, since=_days_ago(wd, EFF_DAYS))
                if str(r["work_date"])[:10] < wd]
        m = measured(rows)
        if m["efficiency"]:
            return m["efficiency"], "history"
    except Exception:
        conn.rollback()
    return float(core.setting(conn, "target_efficiency_pct") or 0), "setting"


def _slot_bounds(slot):
    a, b = slot.split("-")
    return int(a[:2]), int(b[:2])


def targets(conn, line_id, now=None):
    """Realistic target / hour = present operators x 60 x efficiency / garment SMV."""
    ln = core.line(conn, line_id)
    if not ln:
        return None
    from app.mes.constants import HOUR_SLOTS
    now = now or core.local_now()
    wd = core.work_date(now)
    oid = core.running_order(conn, ln["id"], wd)
    smv = order_smv(conn, oid) if oid else 0.0
    ops = core.line_operators(conn, ln["id"])
    if ops:
        present, headcount, src = len(core.present_today(conn, [o["employee_id"] for o in ops], wd)), len(ops), "roster"
    else:
        present = headcount = core.as_int(ln.get("operators"), 0, 10000, 0)
        src = "line"
    eff, eff_src = line_efficiency(conn, ln["id"], wd)
    tph = int(present * 60 * eff / 100.0 / smv) if present and smv > 0 else 0
    mes = {}
    try:
        for r in conn.execute("SELECT hour_slot, order_id, target_qty, actual_qty, reject_qty, operators, smv, notes "
                              "FROM mes_hourly WHERE line_id=? AND work_date=?", (ln["id"], wd)).fetchall():
            mes[r["hour_slot"]] = dict(r)
    except Exception:
        conn.rollback()
    hours = []
    for slot in HOUR_SLOTS:
        a, b = _slot_bounds(slot)
        r = mes.get(slot) or {}
        has_out = (r.get("actual_qty") or 0) > 0
        remaining = now.hour < b
        # Only an hour already on the board with a target gets a new one: a new row would sit
        # under the pusher's name (capture.sync then refuses the scans as hand-typed), count
        # operator minutes before they are worked, and a target on an empty hour is a red hour
        # mes.alert_sweep bells once, forever. Such an hour is already red, so no new bell.
        hours.append({"slot": slot, "mes_target": r.get("target_qty"), "actual": r.get("actual_qty"),
                      "row": r or None, "realistic": tph, "has_output": has_out, "remaining": remaining,
                      "pushable": remaining and not has_out and tph > 0 and bool(oid)
                      and (r.get("target_qty") or 0) > 0 and r.get("target_qty") != tph,
                      "gap": (r.get("actual_qty") or 0) - tph if has_out else None})
    return {"line": ln, "work_date": wd, "order_id": oid, "order": core.order_label(conn, oid) if oid else None,
            "smv": smv, "present": present, "headcount": headcount, "present_src": src,
            "eff": eff, "eff_src": eff_src, "tph": tph, "hours": hours,
            "day_target": tph * len(HOUR_SLOTS), "pushable": sum(1 for h in hours if h["pushable"]),
            "last": last_log(conn, "push_targets", line_id=ln["id"])}


def push_targets(conn, line_id, user, now=None):
    """Replace the MES target with the realistic one on today's remaining hours that are
    already on the board with a target and no output yet — through the MES's own
    save_hourly (its checks apply), every other field of the hour kept as it is.
    Never creates an hour (see targets())."""
    t = targets(conn, line_id, now)
    if not t:
        return False, "gio.err.no_line"
    if not t["order_id"]:
        return False, "gio.balance.err.no_order"
    if t["tph"] <= 0:
        return False, "gio.balance.err.no_target"
    slots = [h for h in t["hours"] if h["pushable"]]
    if not slots:
        return False, "gio.balance.err.nothing_to_push"
    conn.commit()   # nothing of ours pending while the MES writes (own connection on SQLite)
    from app.mes import services as mes
    for h in slots:
        r = h["row"]
        ok, key = mes.save_hourly({"line_id": t["line"]["id"], "work_date": t["work_date"], "hour_slot": h["slot"],
                                   "order_id": r["order_id"] or t["order_id"], "target_qty": t["tph"],
                                   "actual_qty": r["actual_qty"] or 0, "reject_qty": r["reject_qty"] or 0,
                                   "operators": r["operators"] or 0, "smv": r["smv"] or 0,
                                   "notes": r["notes"]}, user)
        if not ok:
            return False, key
    _log(conn, "push_targets", user, t["line"]["id"], t["order_id"], None,
         "slots=%s tph=%s" % (",".join(h["slot"] for h in slots), t["tph"]))
    return True, "gio.balance.msg.pushed"


# ------------------------------------------------------- live WIP + bottleneck
def _live_lines(conn, lns, wd):
    """Live state of many lines in a fixed number of queries (scans are aggregated in
    the DB, never fetched row by row; the running order comes from today's last scan,
    core.running_order only for lines that have not scanned today)."""
    thr = core.setting(conn, "bottleneck_wip_pcs")
    since = (datetime.now(timezone.utc) - timedelta(minutes=60)).strftime("%Y-%m-%d %H:%M:%S")
    agg, last = {}, {}
    for r in conn.execute(
            "SELECT line_id, order_id, op_id, "
            "SUM(CASE WHEN result='good' THEN qty ELSE 0 END) AS done, "
            "SUM(CASE WHEN result='good' AND ts>=? THEN qty ELSE 0 END) AS hr, "
            "SUM(CASE WHEN result='good' THEN 1 ELSE 0 END) AS n, MAX(id) AS last_id "
            "FROM gio_scans WHERE work_date=? AND voided=0 AND order_id IS NOT NULL "
            "GROUP BY line_id, order_id, op_id", (since, wd)).fetchall():
        agg[(r["line_id"], r["order_id"], r["op_id"])] = r
        if r["last_id"] > last.get(r["line_id"], (0, None))[0]:
            last[r["line_id"]] = (r["last_id"], r["order_id"])
    oid_of = {ln["id"]: (last.get(ln["id"]) or (0, None))[1] or core.running_order(conn, ln["id"], wd)
              for ln in lns}
    oids = sorted({o for o in oid_of.values() if o})
    ops_of, lab = {}, {}
    if oids:
        for r in conn.execute("SELECT id, order_id, seq, name, smv, operators, machine, skill_op FROM pln_ops "
                              f"WHERE order_id IN ({_in(oids)}) ORDER BY seq, id", oids).fetchall():
            ops_of.setdefault(r["order_id"], []).append(dict(r))
        lab = {r["id"]: dict(r) for r in conn.execute(
            f"SELECT id, order_no, style_ref FROM ord_orders WHERE id IN ({_in(oids)})", oids).fetchall()}
    # WIP is cumulative for the line + order (pieces that left op N-1 yesterday still wait
    # at op N today): forward = good at N-1, consumed at N = good + reject (rework is the
    # same piece sent back, still waiting). "done" / rate stay today's.
    cum = {}
    pairs = {(lid, o) for lid, o in oid_of.items() if o}
    if pairs:
        lids = sorted({p[0] for p in pairs})
        out_in = ",".join("'%s'" % x for x in OUTPUT_RESULTS)
        proc_in = ",".join("'%s'" % x for x in PROCESSED_RESULTS)
        for r in conn.execute(
                f"SELECT line_id, order_id, op_id, SUM(CASE WHEN result IN ({out_in}) THEN qty ELSE 0 END) AS fwd, "
                f"SUM(CASE WHEN result IN ({proc_in}) THEN qty ELSE 0 END) AS used FROM gio_scans "
                f"WHERE voided=0 AND line_id IN ({_in(lids)}) AND order_id IN ({_in(oids)}) "
                "GROUP BY line_id, order_id, op_id", lids + oids).fetchall():
            if (r["line_id"], r["order_id"]) in pairs:
                cum[(r["line_id"], r["order_id"], r["op_id"])] = (int(r["fwd"] or 0), int(r["used"] or 0))
    out = []
    for ln in lns:
        oid = oid_of[ln["id"]]
        ops = ops_of.get(oid, [])
        done, hour, n, c = {}, {}, 0, {}
        for o in ops:
            r = agg.get((ln["id"], oid, o["id"]))
            if r:
                done[o["id"]], hour[o["id"]] = int(r["done"] or 0), int(r["hr"] or 0)
                n += int(r["n"] or 0)
            if (ln["id"], oid, o["id"]) in cum:
                c[o["id"]] = cum[(ln["id"], oid, o["id"])]
        out.append(_flow(ln, oid, ops, lab.get(oid), done, hour, n, thr, c,
                         core.output_seq(conn, ln["id"], ops) if ops else None))
    return out


def live_line(conn, ln, wd=None):
    return _live_lines(conn, [ln], wd or core.work_date())[0]


def _flow(ln, oid, ops, lab, done, hour, n_scans, thr, cum=None, out_seq=None):
    """cum: op_id -> (good to date, good + reject to date) for the line + order."""
    out = {"line_id": ln["id"], "name": ln["name"], "order_id": oid,
           "order_no": (lab or {}).get("order_no"), "style": (lab or {}).get("style_ref"),
           "flow": [], "bottleneck": None, "alert": False, "scans": 0, "threshold": thr, "output": 0}
    if not ops:
        return out
    rows = n_scans
    cum = cum or {}
    prev = None
    for o in ops:
        fwd, used = cum.get(o["id"], (0, 0))
        out["flow"].append({"op_id": o["id"], "seq": o["seq"], "name": o["name"], "done": done.get(o["id"], 0),
                            "rate_hr": hour.get(o["id"], 0),
                            "wip": max(prev - used, 0) if prev is not None else None})
        prev = fwd
    out["scans"] = rows
    out["output"] = next((f["done"] for f in reversed(out["flow"]) if f["seq"] == out_seq), 0)
    tail = [f for f in out["flow"][1:] if f["wip"]]
    worst = max(tail, key=lambda f: (f["wip"], -f["seq"] if f["seq"] is not None else 0)) if tail else None
    if worst and worst["wip"] >= thr:
        out["bottleneck"] = {"op_id": worst["op_id"], "name": worst["name"], "wip": worst["wip"], "kind": "wip"}
        out["alert"] = True
    elif rows:      # the slowest rate needs today's scans
        fed = [out["flow"][0]] + tail
        slow = min(fed, key=lambda f: (f["rate_hr"], f["seq"] or 0)) if fed else None
        if slow:
            out["bottleneck"] = {"op_id": slow["op_id"], "name": slow["name"], "wip": slow["wip"] or 0,
                                 "rate_hr": slow["rate_hr"], "kind": "rate"}
    for f in out["flow"]:
        f["is_bottleneck"] = bool(out["bottleneck"]) and f["op_id"] == out["bottleneck"]["op_id"]
        f["state"] = ("crit" if f["is_bottleneck"] and out["alert"] else
                      "warn" if (f["wip"] or 0) >= thr * 0.5 else "ok")
    return out


def live(conn, line_ids=None):
    wd = core.work_date()
    lns = [ln for ln in core.lines(conn) if line_ids is None or ln["id"] in line_ids]
    try:
        out = _live_lines(conn, lns, wd) if lns else []
    except Exception:
        conn.rollback()
        out = []
    out.sort(key=lambda l: (not l["alert"], not l["scans"], l["name"] or ""))
    return {"work_date": wd, "lines": out, "as_of": core.now_utc()}


# ------------------------------------------------------------- SMV deviation
def deviations(conn, wd=None, line_id=None, trend=True):
    """Operators x operations today whose measured time is over SMV by more than
    the threshold, on at least MIN_DEV_PCS pieces; with the last 7 days' trend."""
    wd = wd or core.work_date()
    thr = float(core.setting(conn, "smv_deviation_pct") or 0)
    rows = scan_rows(conn, _days_ago(wd, 6) if trend else wd, wd, line_id)
    stats = cycle_stats(rows)
    line_of = {}
    for r in rows:
        if str(r["work_date"])[:10] == wd:
            line_of[(r["employee_id"], r["op_id"])] = r["line_id"]
    op_ids = sorted({k[2] for k in stats})
    ops = {}
    if op_ids:
        ops = {r["id"]: dict(r) for r in conn.execute(
            f"SELECT id, name, smv, order_id FROM pln_ops WHERE id IN ({_in(op_ids)})", op_ids).fetchall()}
    days = [_days_ago(wd, i) for i in range(6, -1, -1)]
    items, checked = [], 0
    for (d, e, o), s in stats.items():
        op = ops.get(o)
        if d != wd or not op or s["median"] is None or s["pcs"] < MIN_DEV_PCS:
            continue
        smv = float(op["smv"] or 0)
        if smv <= 0:
            continue
        checked += 1
        dev = (s["median"] - smv) / smv * 100.0
        if dev <= thr:
            continue
        tr = []
        for dd in days:
            x = stats.get((dd, e, o))
            tr.append({"d": dd, "dev": round((x["median"] - smv) / smv * 100.0, 1)
                       if x and x["median"] is not None else None})
        items.append({"employee_id": e, "op_id": o, "op_name": op["name"], "order_id": op["order_id"],
                      "line_id": line_of.get((e, o)), "smv": round(smv, 3), "actual": round(s["median"], 3),
                      "dev_pct": round(dev, 1), "pcs": s["pcs"], "samples": len(s["cycles"]), "trend": tr})
    people = names(conn, [i["employee_id"] for i in items])
    lnames = {l["id"]: l["name"] for l in core.lines(conn, active_only=False)}
    for i in items:
        p = people.get(i["employee_id"]) or {"name": "#%s" % i["employee_id"], "code": ""}
        i.update({"name": p["name"], "code": p["code"], "line_name": lnames.get(i["line_id"], "")})
        vals = [abs(t["dev"]) for t in i["trend"] if t["dev"] is not None] or [1]
        top = max(vals) or 1
        for t in i["trend"]:
            t["h"] = round(abs(t["dev"]) / top * 100) if t["dev"] is not None else 0
    items.sort(key=lambda i: -i["dev_pct"])
    return {"work_date": wd, "threshold": thr, "items": items, "checked": checked, "min_pcs": MIN_DEV_PCS}


# ---------------------------------------------------------------- bulletin
def bulletin_orders(conn, q=None, limit=200):
    """Orders with their bulletin size, bulletins first."""
    sql = ("SELECT o.id, o.order_no, o.buyer, o.style_ref, o.style_name, o.status, o.qty, "
           "(SELECT COUNT(*) FROM pln_ops p WHERE p.order_id=o.id) AS n_ops, "
           "(SELECT COALESCE(SUM(p.smv),0) FROM pln_ops p WHERE p.order_id=o.id) AS smv FROM ord_orders o")
    a = []
    q = core.clean(q, 60).lower()
    if q:
        like = "%" + q.replace("%", "").replace("_", "") + "%"
        sql += (" WHERE LOWER(o.order_no) LIKE ? OR LOWER(COALESCE(o.style_ref,'')) LIKE ? "
                "OR LOWER(COALESCE(o.style_name,'')) LIKE ?")
        a = [like, like, like]
    rows = [dict(r) for r in conn.execute(sql + " ORDER BY o.id DESC LIMIT ?", a + [limit]).fetchall()]
    rows.sort(key=lambda r: (r["n_ops"] == 0, -r["id"]))
    return rows


def _usage(conn, op_ids):
    if not op_ids:
        return {}
    u = {}
    for t in ("gio_scans", "gio_assignments"):
        for r in conn.execute(f"SELECT op_id, COUNT(*) AS c FROM {t} WHERE op_id IN ({_in(op_ids)}) GROUP BY op_id",
                              op_ids).fetchall():
            u[r["op_id"]] = u.get(r["op_id"], 0) + r["c"]
    return u


def copy_sources(conn, order):
    if not order or not (order.get("style_ref") or "").strip():
        return []
    return [dict(r) for r in conn.execute(
        "SELECT o.id, o.order_no, o.style_ref, COUNT(p.id) AS n_ops FROM ord_orders o JOIN pln_ops p "
        "ON p.order_id=o.id WHERE LOWER(TRIM(o.style_ref))=LOWER(TRIM(?)) AND o.id<>? "
        "GROUP BY o.id, o.order_no, o.style_ref ORDER BY o.id DESC LIMIT 20",
        (order["style_ref"], order["id"])).fetchall()]


def bulletin_page(conn, order_id):
    o = order_row(conn, order_id)
    if not o:
        return None
    from app.planning.services import balance_metrics
    ops = core.bulletin(conn, o["id"])
    sk = skill_names(conn)
    used = _usage(conn, [x["id"] for x in ops])
    for x in ops:
        x["suggest"] = None if x.get("skill_op") else suggest_skill(x["name"], sk)
        x["used"] = used.get(x["id"], 0)
    try:
        mtypes = sorted({(r["type"] or "").strip() for r in conn.execute(
            "SELECT DISTINCT type FROM mnt_machines WHERE type IS NOT NULL").fetchall()} - {""})
    except Exception:
        conn.rollback()
        mtypes = []
    mtypes = sorted(set(mtypes) | {(x["machine"] or "").strip() for x in ops} - {""})
    return {"order": o, "ops": ops, "bm": balance_metrics(ops), "skills": sk, "machine_types": mtypes,
            "sources": copy_sources(conn, o) if not ops else [], "unmapped": sum(1 for x in ops if not x.get("skill_op")),
            "last": last_log(conn, "op_save", order_id=o["id"]) or last_log(conn, "op_add", order_id=o["id"])}


def _op_fields(conn, data):
    name = core.clean(data.get("name"), 120)
    if not name:
        return None, "gio.balance.err.name"
    smv = core.as_float(data.get("smv"), 0.0, MAX_OP_SMV)
    if not smv or smv <= 0:
        return None, "gio.balance.err.smv"
    raw_ops = data.get("operators")
    n = 1 if raw_ops is None or str(raw_ops).strip() == "" else core.as_int(raw_ops, 0, MAX_OP_OPERATORS)
    if n is None:
        return None, "gio.balance.err.operators"
    raw_seq = data.get("seq")
    seq = core.as_int(raw_seq, 0, 9999)
    if seq is None and raw_seq is not None and str(raw_seq).strip():
        return None, "gio.balance.err.seq"   # a typo'd sequence must not be silently dropped
    skill = core.clean(data.get("skill_op"), 120) or None
    if skill and skill not in skill_names(conn):
        return None, "gio.balance.err.skill"
    return {"name": name, "smv": round(smv, 4), "operators": n, "seq": seq,
            "machine": core.clean(data.get("machine"), 60) or None, "skill_op": skill}, None


def add_op(conn, order_id, data, user):
    o = order_row(conn, order_id)
    if not o:
        return False, "gio.balance.err.no_order"
    f, err = _op_fields(conn, data)
    if err:
        return False, err
    if f["seq"] is None:
        f["seq"] = int(conn.execute("SELECT COALESCE(MAX(seq),0) AS c FROM pln_ops WHERE order_id=?",
                                    (o["id"],)).fetchone()["c"] or 0) + 1
    cur = conn.execute("INSERT INTO pln_ops (order_id, seq, name, smv, operators, machine, skill_op, created_at) "
                       "VALUES (?,?,?,?,?,?,?,?)", (o["id"], f["seq"], f["name"], f["smv"], f["operators"],
                                                     f["machine"], f["skill_op"], core.now_utc()))
    _log(conn, "op_add", user, None, o["id"], cur.lastrowid, "%(seq)s %(name)s smv=%(smv)s" % f)
    return True, "gio.balance.msg.op_added"


def _op(conn, op_id):
    r = conn.execute("SELECT id, order_id, seq, name, smv, operators, machine, skill_op FROM pln_ops WHERE id=?",
                     (core.as_id(op_id) or 0,)).fetchone()
    return dict(r) if r else None


def save_op(conn, op_id, data, user):
    op = _op(conn, op_id)
    if not op:
        return False, "gio.balance.err.no_op"
    f, err = _op_fields(conn, data)
    if err:
        return False, err
    if f["seq"] is None:
        f["seq"] = op["seq"]
    conn.execute("UPDATE pln_ops SET seq=?, name=?, smv=?, operators=?, machine=?, skill_op=? WHERE id=?",
                 (f["seq"], f["name"], f["smv"], f["operators"], f["machine"], f["skill_op"], op["id"]))
    _log(conn, "op_save", user, None, op["order_id"], op["id"],
         "was: %(seq)s %(name)s smv=%(smv)s ops=%(operators)s mc=%(machine)s skill=%(skill_op)s" % op)
    return True, "gio.msg.saved"


def delete_op(conn, op_id, user):
    """Only an operation nothing has used yet (no scans, no assignments) can go;
    the full row is kept in the log."""
    op = _op(conn, op_id)
    if not op:
        return False, "gio.balance.err.no_op"
    if _usage(conn, [op["id"]]).get(op["id"]):
        return False, "gio.balance.err.in_use"
    conn.execute("DELETE FROM pln_ops WHERE id=?", (op["id"],))
    _log(conn, "op_delete", user, None, op["order_id"], op["id"],
         "%(seq)s %(name)s smv=%(smv)s ops=%(operators)s mc=%(machine)s skill=%(skill_op)s" % op)
    return True, "gio.balance.msg.op_deleted"


def copy_bulletin(conn, order_id, from_id, user):
    o, src = order_row(conn, order_id), order_row(conn, from_id)
    if not o or not src or o["id"] == src["id"]:
        return False, "gio.balance.err.no_order"
    if (o["style_ref"] or "").strip().lower() != (src["style_ref"] or "").strip().lower() or not o["style_ref"]:
        return False, "gio.balance.err.other_style"
    if core.bulletin(conn, o["id"]):
        return False, "gio.balance.err.not_empty"
    ops = core.bulletin(conn, src["id"])
    if not ops:
        return False, "gio.balance.err.no_bulletin"
    now = core.now_utc()
    for x in ops:
        conn.execute("INSERT INTO pln_ops (order_id, seq, name, smv, operators, machine, skill_op, created_at) "
                     "VALUES (?,?,?,?,?,?,?,?)", (o["id"], x["seq"], x["name"], x["smv"], x["operators"],
                                                   x["machine"], x["skill_op"], now))
    _log(conn, "copy", user, None, o["id"], src["id"], "from %s: %d ops" % (src["order_no"], len(ops)))
    return True, "gio.balance.msg.copied"


# ---------------------------------------------------------------- overview
def lines_overview(conn, username):
    wd = core.work_date()
    lns = core.lines(conn)
    mine = {l["id"] for l in lns if username and (l.get("supervisor_user") or "").lower() == username.lower()}
    roster = {}   # same rows as core.line_operators, all lines in one query
    for r in conn.execute("SELECT o.line_id, o.employee_id FROM gio_operators o JOIN prob_employees e "
                          "ON e.id = o.employee_id WHERE o.active=1").fetchall():
        roster.setdefault(r["line_id"], []).append(r["employee_id"])
    here = core.present_today(conn, [e for ids in roster.values() for e in ids], wd)
    n_asg = {r["line_id"]: r["c"] for r in conn.execute(
        "SELECT line_id, COUNT(DISTINCT employee_id) AS c FROM gio_assignments WHERE work_date=? "
        "AND COALESCE(share_pct,100) > 0 GROUP BY line_id", (wd,)).fetchall()}
    out = []
    for ln, lv in zip(lns, _live_lines(conn, lns, wd) if lns else []):
        ids = roster.get(ln["id"], [])
        out.append({"id": ln["id"], "name": ln["name"], "area": ln.get("area"), "mine": ln["id"] in mine,
                    "order_id": lv["order_id"], "order_no": lv["order_no"], "style": lv["style"],
                    "n_ops": len(lv["flow"]), "roster": len(ids), "present": sum(1 for e in ids if e in here),
                    "assigned": n_asg.get(ln["id"], 0), "scans": lv["scans"], "bottleneck": lv["bottleneck"],
                    "alert": lv["alert"]})
    out.sort(key=lambda r: (not r["mine"], not r["alert"], r["name"] or ""))
    return out
