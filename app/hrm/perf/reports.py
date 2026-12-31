"""HR lane E - the appraisal reports: who is evaluated and who is not, the bell curve, the marks of each criterion, and the people behind
any number of them (people()).

One cycle at a time, inside the user's department scope, no pay in any of them. "Evaluated" = whoever rates has sent it; a review
sent back to them is not, until it is sent again. Cancelled reviews are left out. One light query a page, grouped here.
"""
import io
from collections import Counter
from statistics import NormalDist, fmean, pstdev

from app.approvals.guide import t
from app.db import get_db
from app.hrm.core import services as S
from app.hrm.perf import services as P

WAITING = ("self_review", "manager_review")
PAGE = 100              # people on one page of the list; Excel has everybody
BAR = 5                 # how many % one bar of the curve takes
# The columns of the list of people: the words of its title. A state is ordered by its step.
SORTS = {"employee": "hrm.perf.f.employee", "dept": "hrm.perf.f.dept", "mgr": "hrm.perf.rep.rater", "pct": "hrm.perf.rep.pct",
         "rating": "hrm.perf.rep.rating", "sent": "hrm.perf.rep.sent_on", "state": "hrm.perf.rep.state"}
LEFT = ("self_review", "new", "saved", "back")
STATES = LEFT + P.STATUSES[2:-1]
OUTSIDE = "outside"     # not a state of a review: active people nobody is asked to evaluate, as they are in no open cycle
_PERSON = ("e.employee_code, e.employee_name, e.name_ar, e.department, COALESCE(e.dept_id,-1) AS dept_id, d.name_en AS dept_en, d.name_ar AS dept_ar, "
           "d.name_tr AS dept_tr, m.employee_name AS mgr_name, m.name_ar AS mgr_ar, m.employee_code AS mgr_code")
_NO_CYCLE = (f"{S.ACTIVE_SQL} AND COALESCE(e.is_deleted,0)=0 AND NOT EXISTS (SELECT 1 FROM hrm_appr_reviews r JOIN hrm_appr_cycles c ON c.id=r.cycle_id "
             "WHERE r.employee_id=e.id AND c.status='open' AND r.status!='cancelled')")
_NAMES = ("dept_id", "dept_en", "dept_ar", "dept_tr", "mgr_id", "mgr_name", "mgr_ar", "mgr_code")


def load(user, f):
    """The cycle picked on the page (else the open one with most people) and its reviews: {cycles, cycle, top, scale, limits, depts,
    raters, rows, dept, mgr, mean, outside, mine}. No department or no manager on the file = -1, picked like the others. A department or a manager
    with nobody in this cycle is no filter (the cycle was changed). `mean` = of everybody evaluated, whatever the filter; `outside` = active
    people in no open cycle (counted when nothing is filtered). `mine` = the reader's own appraisal while its result is not shared with them:
    it counts as evaluated or not, but its result is in no number and no list, as on the appraisal itself (P.view_for)."""
    dept, mgr, cid = (P._int(f.get(k)) for k in ("dept", "mgr", "cycle"))
    scope, args = S.dept_scope_sql(user, "e")
    conn = get_db()
    try:
        cycles = [c for c in P.cycles(conn) if c["status"] in ("open", "closed")]
        cy = next((c for c in cycles if c["id"] == cid), None) or max(cycles, key=lambda c: (c["status"] == "open", c["n"]), default=None)
        if not cy:
            return {"cycles": [], "cycle": None, "rows": [], "depts": [], "raters": [], "dept": None, "mgr": None}
        rows = [dict(r) for r in conn.execute(
            "SELECT r.id, r.employee_id, r.status, r.score, r.final_rating, r.manager_submitted_at, COALESCE(r.manager_employee_id,-1) AS mgr_id, "
            f"{_PERSON} FROM hrm_appr_reviews r "
            "JOIN prob_employees e ON e.id=r.employee_id LEFT JOIN hrm_departments d ON d.id=e.dept_id "
            "LEFT JOIN prob_employees m ON m.id=r.manager_employee_id "
            f"WHERE r.cycle_id=? AND r.status!='cancelled' AND {scope} ORDER BY m.employee_name, e.employee_name", [cy["id"]] + args)]
        me, top = P.my_emp(conn, user), P.scale_max(cy)
        limits = P._limits(conn, {}, top)
        depts = {r["dept_id"]: {k: r[k] for k in _NAMES[:4]} for r in rows}
        dept = dept if dept in depts else None
        mgr = mgr if any(r["mgr_id"] == mgr and (not dept or r["dept_id"] == dept) for r in rows) else None
        outside = None if dept or mgr else conn.execute(
            f"SELECT COUNT(*) AS n FROM prob_employees e WHERE {_NO_CYCLE} AND {scope}", args).fetchone()["n"]
    finally:
        conn.close()
    mine = next((r["id"] for r in rows if r["employee_id"] == me and r["status"] not in ("shared", "appealed", "completed")), None)
    for r in rows:
        if r["id"] == mine:
            r["score"] = r["final_rating"] = None
        if r["status"] == "calibration":            # sent back to HR: the rating they gave before waits to be confirmed again
            r["final_rating"] = None
        score = P._dec(r["score"])
        r["done"] = r["status"] not in WAITING
        r["state"] = r["status"] if r["status"] != "manager_review" else "back" if r["manager_submitted_at"] else "new" if score is None else "saved"
        r["pct"] = None if score is None else float(score / top * 100)
        r["rating"] = r["final_rating"] or (score and P.rating_at(score, top, limits))
    mean = stats(rows, top)["mean"]
    raters = {r["mgr_id"]: {k: r[k] for k in _NAMES[4:]} for r in rows if not dept or r["dept_id"] == dept}
    rows = [r for r in rows if (not dept or r["dept_id"] == dept) and (not mgr or r["mgr_id"] == mgr)]
    return {"cycles": cycles, "cycle": cy, "top": top, "scale": P.scale_of(cy), "limits": limits, "rows": rows, "dept": dept, "mgr": mgr, "mean": mean,
            "depts": sorted(depts.values(), key=lambda x: x["dept_en"] or ""), "raters": list(raters.values()), "outside": outside, "mine": mine}


def _bar(pct):
    """Where the bar of the curve that a result stands in starts; 100% stands in the last one."""
    return min(int(pct // BAR), 100 // BAR - 1) * BAR


def people(user, f):
    """The names behind a number: load() narrowed by ?show= (done, left, one of STATES, or OUTSIDE = those instead), rating=, final= (1 = confirmed by HR, 0 = not yet), at= (a bar of the curve), crit= with mark=,
    and q= (name or code), in the order of ?sort=. Adds {people, items, crit, states, keep}: `states` = the choices of ?show= somebody is in, `keep` = what was really applied, for the links. A value
    that means nothing narrows nothing. The marks of a criterion, the % and the rating are those of evaluated people, as in the reports."""
    d = load(user, f)
    if not d["cycle"]:
        return d
    show, rating, final, at, crit, mark = f.get("show"), *(P._int(f.get(k)) for k in ("rating", "final", "at", "crit", "mark"))
    there = {r["state"] for r in d["rows"]} | {show, OUTSIDE}
    top, words = d["top"], (f.get("q") or "").casefold().split()
    conn = get_db()
    try:
        items = P.criteria(conn, d["cycle"]["template_id"])
        crit = next((c for c in items if c["id"] == crit), None)
        marks = {r["review_id"]: r["manager_rating"] for r in conn.execute(
            "SELECT s.review_id, s.manager_rating FROM hrm_appr_scores s JOIN hrm_appr_reviews r ON r.id=s.review_id WHERE r.cycle_id=? AND s.criterion_id=? AND r.id!=?",
            (d["cycle"]["id"], crit["id"], d["mine"] or 0))} if crit else {}
        if show == OUTSIDE:
            scope, args = S.dept_scope_sql(user, "e")
            d["rows"] = [dict(r, id=None, done=False, state=OUTSIDE, pct=None, rating=None, final_rating=None, manager_submitted_at=None) for r in conn.execute(
                f"SELECT COALESCE(e.manager_employee_id,-1) AS mgr_id, {_PERSON} FROM prob_employees e LEFT JOIN hrm_departments d ON d.id=e.dept_id "
                f"LEFT JOIN prob_employees m ON m.id=e.manager_employee_id WHERE {_NO_CYCLE} AND {scope} ORDER BY m.employee_name, e.employee_name", args)]
            d["rows"] = [r for r in d["rows"] if d["dept"] in (None, r["dept_id"]) and d["mgr"] in (None, r["mgr_id"])]
    finally:
        conn.close()
    for r in d["rows"]:
        r["mark"] = marks.get(r["id"]) if r["done"] else None
    tests = {"show": (show in ("done", "left", OUTSIDE) + STATES, lambda r: r["done"] == (show == "done") if show in ("done", "left") else r["state"] == show),
             "rating": (rating in range(1, top + 1), lambda r: r["done"] and r["rating"] == rating),
             "final": (final in (0, 1), lambda r: r["done"] and bool(r["final_rating"]) == bool(final)),
             "at": (at in range(0, 100, BAR), lambda r: r["done"] and r["pct"] is not None and _bar(r["pct"]) == at),
             "crit": (crit, lambda r: r["mark"] is not None),
             "mark": (crit and mark in range(1, top + 1), lambda r: r["mark"] == mark),
             "q": (words, lambda r: all(w in f"{r['employee_code']} {r['employee_name']} {r['name_ar'] or ''}".casefold() for w in words))}
    on = {k: test for k, (ok, test) in tests.items() if ok}
    rows = [r for r in d["rows"] if all(test(r) for test in on.values())]
    col, way = P.sort_of(f, (*SORTS, "mark") if crit else SORTS)
    if col:
        key = {"employee": lambda r: r["employee_name"].casefold(), "dept": lambda r: r["dept_en"] or r["department"], "mgr": lambda r: (r["mgr_name"] or "").casefold(),
               "pct": lambda r: r["pct"] if r["done"] else None, "rating": lambda r: r["rating"] if r["done"] else None, "mark": lambda r: r["mark"],
               "sent": lambda r: r["done"] and r["manager_submitted_at"], "state": lambda r: (*STATES, OUTSIDE).index(r["state"]) + 1}[col]
        rows = sorted((r for r in rows if key(r)), key=key, reverse=way == "desc") + [r for r in rows if not key(r)]         # the empty ones last, whichever way
    return {**d, "people": rows, "items": items, "crit": crit, "sort": (col, way), "states": [s for s in (*STATES, OUTSIDE) if s in there],
            "keep": {"cycle": d["cycle"]["id"], "dept": d["dept"], "mgr": d["mgr"], **{k: f.get(k) for k in on}, **({"sort": f"{col}_{way}"} if col else {})}}


def stats(rows, top):
    sent = [r for r in rows if r["done"]]
    pcts, ratings, states = [r["pct"] for r in sent if r["pct"] is not None], Counter(r["rating"] for r in sent), Counter(r["state"] for r in rows)
    return {"total": len(rows), "done": len(sent), "left": len(rows) - len(sent), "states": {s: states[s] for s in STATES if states[s]}, "share": 1000 * len(sent) // len(rows) / 10 if rows else 0,       # 100% only when nobody is left
            "final": sum(bool(r["final_rating"]) for r in sent), "n": len(pcts), "mean": fmean(pcts) if pcts else None,
            "sd": pstdev(pcts) if len(pcts) > 1 else None, "counts": {v: ratings[v] for v in range(1, top + 1)}}


def groups(rows, by, top):
    """stats() of every department (by='dept_id') or of everyone who rates (by='mgr_id'), with their names."""
    out = {}
    for r in rows:
        out.setdefault(r[by], []).append(r)
    return [{**{k: g[0][k] for k in _NAMES}, **stats(g, top)} for g in out.values()]


def curve(rows, st, top):
    """The bars (how many people in each 5%) and, on them, how many a normal curve with the same mean and spread would have there."""
    low = 100 // top // BAR             # nobody can score less than 1 of the top
    seen = Counter(_bar(r["pct"]) for r in rows if r["done"] and r["pct"] is not None)
    bell = NormalDist(st["mean"], st["sd"]) if st["sd"] else None
    return [{"from": i * BAR, "to": (i + 1) * BAR, "n": seen[i * BAR],
             "bell": round(st["n"] * (bell.cdf((i + 1) * BAR) - bell.cdf(i * BAR)), 1) if bell else None} for i in range(low, 100 // BAR)]


def criteria(user, d):
    """Every criterion of the cycle's form with the marks it got in the evaluated reviews the page is about, `every` = its average for
    everybody (whatever the filter), and `depts` = its average in each department: {items, depts}."""
    scope, args = S.dept_scope_sql(user, "e")
    conn = get_db()
    try:
        items = P.criteria(conn, d["cycle"]["template_id"])
        got = [dict(r) for r in conn.execute(
            "SELECT s.criterion_id, COALESCE(e.dept_id,-1) AS dept_id, COALESCE(r.manager_employee_id,-1) AS mgr_id, s.manager_rating AS v, COUNT(*) AS n FROM hrm_appr_scores s "
            "JOIN hrm_appr_reviews r ON r.id=s.review_id JOIN prob_employees e ON e.id=r.employee_id "
            "WHERE r.cycle_id=? AND r.id!=? AND r.status NOT IN ('self_review','manager_review','cancelled') AND s.manager_rating IS NOT NULL AND "
            f"{scope} GROUP BY s.criterion_id, e.dept_id, r.manager_employee_id, s.manager_rating", [d["cycle"]["id"], d["mine"] or 0] + args)]
    finally:
        conn.close()

    def mean(marks):
        n = sum(x["n"] for x in marks)
        return sum(x["v"] * x["n"] for x in marks) / n if n else None

    here = [x for x in got if all(not d[k] or x[col] == d[k] for k, col in (("dept", "dept_id"), ("mgr", "mgr_id")))]
    seen = {x["dept_id"] for x in here}
    depts = [x for x in d["depts"] if x["dept_id"] in seen]
    for c in items:
        marks = [x for x in here if x["criterion_id"] == c["id"]]
        c.update(n=sum(x["n"] for x in marks), mean=mean(marks), every=mean([x for x in got if x["criterion_id"] == c["id"]]),
                 counts={v: sum(x["n"] for x in marks if x["v"] == v) for v in range(1, d["top"] + 1)},
                 depts=[mean([x for x in marks if x["dept_id"] == g["dept_id"]]) for g in depts])
    return {"items": items, "depts": depts}


def xlsx(user, f):
    """The people of the page's filters as Excel, in the same order: evaluated or not, by whom, the % and the rating. Audited."""
    from app.services.reports import export
    d, lang = people(user, f), P._lang(user)
    if not d["cycle"]:
        return None
    w = lambda k: t(lang, k)
    yes, no = w("hrm.perf.rep.yes"), w("hrm.perf.rep.no")
    label = lambda v: v and f"{v} - {P.rating_label(d['cycle'], v, lang)}"
    rows = [dict(r, dept=S.label(r, "dept", lang) or r["department"], done=yes if r["done"] else no,
                 status=w("hrm.perf.rep.st." + r["state"]),
                 pct=r["pct"] and round(r["pct"], 1) if r["done"] else None, sent=(r["manager_submitted_at"] or "")[:10] if r["done"] else "",
                 final=label(r["final_rating"]) if r["done"] else None, expected=label(r["rating"]) if r["done"] and not r["final_rating"] else None)
            for r in d["people"]]
    cols = [("employee_code", "hrm.perf.rep.code"), ("employee_name", "hrm.perf.f.employee"), ("name_ar", "hrm.perf.f.name_ar"), ("dept", "hrm.perf.f.dept"),
            ("mgr_code", "hrm.perf.rep.rater_code"), ("mgr_name", "hrm.perf.rep.rater"), ("done", "hrm.perf.rep.done"), ("status", "hrm.perf.rep.state"),
            ("sent", "hrm.perf.rep.sent_on"), ("pct", "hrm.perf.rep.pct"), ("final", "hrm.perf.f.final"), ("expected", "hrm.perf.rep.expected")]
    if d["crit"]:
        cols.append(("mark", None))
    payload, mime, _ext = export({"label": w("hrm.perf.rep.sheet"), "columns": [(k, w(h) if h else S.label(d["crit"], "name", lang)) for k, h in cols]}, rows, "xlsx")
    conn = get_db()
    try:
        S.audit(conn, user, "hrm_data_export", f"perf report xlsx: cycle {d['cycle']['ref']}, dept={d['dept'] or '*'}, rows={len(rows)}")
        conn.commit()
    finally:
        conn.close()
    return io.BytesIO(payload), mime
