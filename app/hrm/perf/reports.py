"""HR lane E - the appraisal reports: who is evaluated and who is not, the bell curve, the marks of each criterion.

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
SHOWN = 500             # people on the page; Excel has everybody
BAR = 5                 # how many % one bar of the curve takes
_NAMES = ("dept_id", "department", "dept_en", "dept_ar", "dept_tr", "mgr_id", "mgr_name", "mgr_ar", "mgr_code")


def load(user, f):
    """The cycle picked on the page (else the open one with most people) and its reviews: {cycles, cycle, top, scale, limits, depts,
    rows, dept, mgr, mean, outside}. A department or a manager with nobody in this cycle is no filter (the cycle was changed). `mean` = of
    everybody evaluated, whatever the filter; `outside` = active people in no open cycle (counted when nothing is filtered)."""
    dept, mgr, cid = (P._int(f.get(k)) for k in ("dept", "mgr", "cycle"))
    scope, args = S.dept_scope_sql(user, "e")
    conn = get_db()
    try:
        cycles = [c for c in P.cycles(conn) if c["status"] in ("open", "closed")]
        cy = next((c for c in cycles if c["id"] == cid), None) or max(cycles, key=lambda c: (c["status"] == "open", c["n"]), default=None)
        if not cy:
            return {"cycles": [], "cycle": None, "rows": [], "depts": [], "dept": None, "mgr": None}
        rows = [dict(r) for r in conn.execute(
            "SELECT r.id, r.status, r.score, r.final_rating, r.manager_submitted_at, r.manager_employee_id AS mgr_id, e.employee_code, "
            "e.employee_name, e.name_ar, e.department, e.dept_id, d.name_en AS dept_en, d.name_ar AS dept_ar, d.name_tr AS dept_tr, "
            "m.employee_name AS mgr_name, m.name_ar AS mgr_ar, m.employee_code AS mgr_code FROM hrm_appr_reviews r "
            "JOIN prob_employees e ON e.id=r.employee_id LEFT JOIN hrm_departments d ON d.id=e.dept_id "
            "LEFT JOIN prob_employees m ON m.id=r.manager_employee_id "
            f"WHERE r.cycle_id=? AND r.status!='cancelled' AND {scope} ORDER BY m.employee_name, e.employee_name", [cy["id"]] + args)]
        top = P.scale_max(cy)
        limits = P._limits(conn, {}, top)
        depts = {r["dept_id"]: {k: r[k] for k in _NAMES[:5]} for r in rows if r["dept_id"]}
        dept, mgr = dept if dept in depts else None, mgr if any(r["mgr_id"] == mgr for r in rows) else None
        outside = None if dept or mgr else conn.execute(
            f"SELECT COUNT(*) AS n FROM prob_employees e WHERE {S.ACTIVE_SQL} AND COALESCE(e.is_deleted,0)=0 AND {scope} AND NOT EXISTS "
            "(SELECT 1 FROM hrm_appr_reviews r JOIN hrm_appr_cycles c ON c.id=r.cycle_id WHERE r.employee_id=e.id AND c.status='open' "
            "AND r.status!='cancelled')", args).fetchone()["n"]
    finally:
        conn.close()
    for r in rows:
        score = P._dec(r["score"])
        r["done"] = r["status"] not in WAITING
        r["back"] = r["status"] == "manager_review" and bool(r["manager_submitted_at"])
        r["saved"] = not r["done"] and not r["back"] and score is not None
        r["pct"] = None if score is None else float(score / top * 100)
        r["rating"] = r["final_rating"] or (score and P.rating_at(score, top, limits))
    mean = stats(rows, top)["mean"]
    rows = [r for r in rows if (not dept or r["dept_id"] == dept) and (not mgr or r["mgr_id"] == mgr)]
    return {"cycles": cycles, "cycle": cy, "top": top, "scale": P.scale_of(cy), "limits": limits, "rows": rows, "dept": dept, "mgr": mgr, "mean": mean,
            "depts": sorted(depts.values(), key=lambda x: x["dept_en"] or ""), "outside": outside}


def stats(rows, top):
    sent = [r for r in rows if r["done"]]
    pcts, ratings = [r["pct"] for r in sent if r["pct"] is not None], Counter(r["rating"] for r in sent)
    return {"total": len(rows), "done": len(sent), "left": len(rows) - len(sent), "back": sum(r["back"] for r in rows),
            "saved": sum(r["saved"] for r in rows), "share": 1000 * len(sent) // len(rows) / 10 if rows else 0,       # 100% only when nobody is left
            "final": sum(bool(r["final_rating"]) for r in sent), "n": len(pcts), "mean": fmean(pcts) if pcts else None,
            "sd": pstdev(pcts) if len(pcts) > 1 else None, "counts": {v: ratings[v] for v in range(1, top + 1)}}


def groups(rows, by, top):
    """stats() of every department (by='dept_id') or of everyone who rates (by='mgr_id'), with their names."""
    out = {}
    for r in rows:
        out.setdefault(r[by] or r["department"] if by == "dept_id" else r[by], []).append(r)
    return [{**{k: g[0][k] for k in _NAMES}, **stats(g, top)} for g in out.values()]


def curve(rows, st, top):
    """The bars (how many people in each 5%) and, on them, how many a normal curve with the same mean and spread would have there."""
    low = 100 // top // BAR             # nobody can score less than 1 of the top
    seen = Counter(min(int(r["pct"] // BAR), 100 // BAR - 1) for r in rows if r["done"] and r["pct"] is not None)
    bell = NormalDist(st["mean"], st["sd"]) if st["sd"] else None
    return [{"from": i * BAR, "to": (i + 1) * BAR, "n": seen[i],
             "bell": round(st["n"] * (bell.cdf((i + 1) * BAR) - bell.cdf(i * BAR)), 1) if bell else None} for i in range(low, 100 // BAR)]


def criteria(user, d):
    """Every criterion of the cycle's form with the marks it got in the evaluated reviews: {items, depts}, both with means."""
    scope, args = S.dept_scope_sql(user, "e")
    more, extra = "", []
    for col, v in (("e.dept_id", d["dept"]), ("r.manager_employee_id", d["mgr"])):
        if v:
            more, extra = more + f" AND {col}=?", extra + [v]
    conn = get_db()
    try:
        items = P.criteria(conn, d["cycle"]["template_id"])
        got = [dict(r) for r in conn.execute(
            "SELECT s.criterion_id, e.dept_id, s.manager_rating AS v, COUNT(*) AS n FROM hrm_appr_scores s JOIN hrm_appr_reviews r ON r.id=s.review_id "
            "JOIN prob_employees e ON e.id=r.employee_id WHERE r.cycle_id=? AND r.status NOT IN ('self_review','manager_review','cancelled') AND "
            f"s.manager_rating IS NOT NULL AND {scope}{more} GROUP BY s.criterion_id, e.dept_id, s.manager_rating", [d["cycle"]["id"]] + args + extra)]
    finally:
        conn.close()

    def mean(marks):
        n = sum(x["n"] for x in marks)
        return sum(x["v"] * x["n"] for x in marks) / n if n else None

    for c in items:
        marks = [x for x in got if x["criterion_id"] == c["id"]]
        c.update(n=sum(x["n"] for x in marks), mean=mean(marks),
                 counts={v: sum(x["n"] for x in marks if x["v"] == v) for v in range(1, d["top"] + 1)})
    seen = {x["dept_id"] for x in got}
    return {"items": items, "depts": [dict(x, means=[mean([g for g in got if g["dept_id"] == x["dept_id"] and g["criterion_id"] == c["id"]]) for c in items])
                                      for x in d["depts"] if x["dept_id"] in seen]}


def xlsx(user, f):
    """Everybody of the cycle (and the page's filters) as Excel: evaluated or not, by whom, the % and the rating. Audited."""
    from app.services.reports import export
    d, lang = load(user, f), P._lang(user)
    if not d["cycle"]:
        return None
    w = lambda k: t(lang, k)
    yes, no = w("hrm.perf.rep.yes"), w("hrm.perf.rep.no")
    label = lambda v: v and f"{v} - {P.rating_label(d['cycle'], v, lang)}"
    rows = [dict(r, dept=S.label(r, "dept", lang) or r["department"], done=yes if r["done"] else no,
                 status=w("hrm.perf.rep." + ("back" if r["back"] else "saved")) if r["back"] or r["saved"] else w("hrm.perf.st." + r["status"]),
                 pct=r["pct"] and round(r["pct"], 1) if r["done"] else None, sent=(r["manager_submitted_at"] or "")[:10] if r["done"] else "",
                 final=label(r["final_rating"]) if r["done"] else None, expected=label(r["rating"]) if r["done"] and not r["final_rating"] else None)
            for r in d["rows"]]
    cols = [("employee_code", "hrm.perf.rep.code"), ("employee_name", "hrm.perf.f.employee"), ("name_ar", "hrm.perf.f.name_ar"), ("dept", "hrm.perf.f.dept"),
            ("mgr_code", "hrm.perf.rep.rater_code"), ("mgr_name", "hrm.perf.rep.rater"), ("done", "hrm.perf.rep.done"), ("status", "hrm.perf.f.status"),
            ("sent", "hrm.perf.rep.sent_on"), ("pct", "hrm.perf.rep.pct"), ("final", "hrm.perf.f.final"), ("expected", "hrm.perf.rep.expected")]
    payload, mime, _ext = export({"label": w("hrm.perf.rep.sheet"), "columns": [(k, w(h)) for k, h in cols]}, rows, "xlsx")
    conn = get_db()
    try:
        S.audit(conn, user, "hrm_data_export", f"perf report xlsx: cycle {d['cycle']['ref']}, dept={d['dept'] or '*'}, rows={len(rows)}")
        conn.commit()
    finally:
        conn.close()
    return io.BytesIO(payload), mime
