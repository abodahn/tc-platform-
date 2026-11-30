"""HR lane G — labour relations: unions / worker committees, collective agreements, consultations.
The HR package was read-only in its UI; here HR (hrm_er_manage) creates and edits every record.
Employees (hrm_self) see the active bodies and their agreement in force; consultations are HR only.
An agreement's clauses are entered by HR from the signed document, never generated."""
from datetime import date, timedelta

from app.db import get_db, utcnow
from app.hrm.core import services as S
from app.security import user_has_permission

KINDS = ("trade_union", "worker_committee", "safety_committee", "other")
HR = ("hrm_er_view", "hrm_er_manage", "hrm_er_approve")


def can_see(user):
    return user_has_permission(user, HR + ("hrm_self",))


def is_hr(user):
    return user_has_permission(user, HR)


def bodies(user):
    conn = get_db()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT b.*, (SELECT COUNT(*) FROM hrm_labour_agreements a WHERE a.body_id=b.id AND a.status='active' "
            "AND (a.effective_to IS NULL OR a.effective_to>=?)) AS agreements FROM hrm_labour_bodies b "
            + ("" if is_hr(user) else "WHERE b.active=1 ") + "ORDER BY b.active DESC, b.name", (S.today().isoformat(),))]
        return rows
    finally:
        conn.close()


def body(user, bid):
    conn = get_db()
    try:
        b = conn.execute("SELECT * FROM hrm_labour_bodies WHERE id=?", (bid,)).fetchone()
        if not b or (not b["active"] and not is_hr(user)):
            return None
        hr = is_hr(user)
        t = S.today().isoformat()
        # superseded / ended is read from the dates: the old agreement stays in force until its successor starts
        agr = [dict(r) for r in conn.execute(
            "SELECT * FROM hrm_labour_agreements WHERE body_id=? "
            + ("" if hr else "AND status='active' AND (effective_to IS NULL OR effective_to>=?) ")
            + "ORDER BY effective_from DESC, id DESC", (bid,) if hr else (bid, t))]
        for a in agr:
            if a["effective_to"] and a["effective_to"] < t:
                a["status"] = "superseded"
            a["in_force"] = a["status"] == "active" and (a["effective_from"] or "") <= t \
                and (not a["effective_to"] or a["effective_to"] >= t)
        cons = [dict(r) for r in conn.execute("SELECT * FROM hrm_labour_consults WHERE body_id=? "
                                              "ORDER BY met_on DESC, id DESC", (bid,))] if hr else []
        return {"b": dict(b), "agreements": agr, "consults": cons}
    finally:
        conn.close()


def _txt(form, k, n=300):
    return (form.get(k) or "").strip()[:n] or None


def save_body(user, form, bid=None):
    """Returns (id, error)."""
    if not user_has_permission(user, "hrm_er_manage"):
        return None, "hrm.er.err.forbidden"
    name, kind = _txt(form, "name", 160), form.get("kind") or "trade_union"
    if not name or kind not in KINDS:
        return None, "hrm.er.err.required"
    try:
        rec = S.iso(form.get("recognized_date"))
    except S.Err:
        return None, "hrm.er.err.date"
    members = S.to_int(form.get("members_count"))
    vals = (name, kind, rec, _txt(form, "contact"), members, _txt(form, "notes", 2000),
            0 if form.get("active") == "0" else 1)
    conn = get_db()
    try:
        now = utcnow()
        if bid:
            if not conn.execute("SELECT 1 FROM hrm_labour_bodies WHERE id=?", (bid,)).fetchone():
                return None, "hrm.er.err.not_found"
            conn.execute("UPDATE hrm_labour_bodies SET name=?, kind=?, recognized_date=?, contact=?, members_count=?, "
                         "notes=?, active=?, updated_at=? WHERE id=?", vals + (now, bid))
        else:
            bid = conn.execute("INSERT INTO hrm_labour_bodies (name, kind, recognized_date, contact, members_count, "
                               "notes, active, created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                               vals + (user["username"], now, now)).lastrowid
        S.audit(conn, user, "hrm_labour_body", f"{bid}: {name}")
        conn.commit()
        return bid, None
    finally:
        conn.close()


def save_agreement(user, bid, form, aid=None):
    """A new agreement supersedes the one in force: its open end is closed the day before the new one
    starts, and it stays 'active' (in force) until then."""
    if not user_has_permission(user, "hrm_er_manage"):
        return "hrm.er.err.forbidden"
    try:
        f, t = S.iso(form.get("effective_from"), required=True), S.iso(form.get("effective_to"))
    except S.Err:
        return "hrm.er.err.date"
    ref = _txt(form, "reference", 80)
    if not ref or (t and t < f):
        return "hrm.er.err.required" if not ref else "hrm.er.err.date"
    vals = (ref, _txt(form, "title", 200), f, t, _txt(form, "summary", 4000), _txt(form, "doc_ref", 200))
    conn = get_db()
    try:
        if not conn.execute("SELECT 1 FROM hrm_labour_bodies WHERE id=?", (bid,)).fetchone():
            return "hrm.er.err.not_found"
        now = utcnow()
        if aid:
            if not conn.execute("SELECT 1 FROM hrm_labour_agreements WHERE id=? AND body_id=?", (aid, bid)).fetchone():
                return "hrm.er.err.not_found"
            status = "superseded" if form.get("status") == "superseded" else "active"
            conn.execute("UPDATE hrm_labour_agreements SET reference=?, title=?, effective_from=?, effective_to=?, "
                         "summary=?, doc_ref=?, status=?, updated_at=? WHERE id=?", vals + (status, now, aid))
        else:
            prev = (date.fromisoformat(f) - timedelta(days=1)).isoformat()
            for a in conn.execute("SELECT id, effective_from, effective_to FROM hrm_labour_agreements WHERE body_id=? "
                                  "AND status='active'", (bid,)).fetchall():
                if (a["effective_from"] or "") < f:
                    end = a["effective_to"] if a["effective_to"] and a["effective_to"] < f else prev
                    conn.execute("UPDATE hrm_labour_agreements SET effective_to=?, updated_at=? WHERE id=?",
                                 (end, now, a["id"]))
            conn.execute("INSERT INTO hrm_labour_agreements (body_id, reference, title, effective_from, effective_to, "
                         "summary, doc_ref, status, created_by, created_at, updated_at) "
                         "VALUES (?,?,?,?,?,?,?,'active',?,?,?)", (bid,) + vals + (user["username"], now, now))
        S.audit(conn, user, "hrm_labour_agreement", f"body {bid}: {ref}")
        conn.commit()
        return None
    finally:
        conn.close()


def save_consult(user, bid, form, cid=None):
    if not user_has_permission(user, "hrm_er_manage"):
        return "hrm.er.err.forbidden"
    try:
        met = S.iso(form.get("met_on"), required=True)
    except S.Err:
        return "hrm.er.err.date"
    topic = _txt(form, "topic", 200)
    if not topic:
        return "hrm.er.err.required"
    vals = (met, topic, _txt(form, "attendees", 500), _txt(form, "outcome", 4000))
    conn = get_db()
    try:
        if not conn.execute("SELECT 1 FROM hrm_labour_bodies WHERE id=?", (bid,)).fetchone():
            return "hrm.er.err.not_found"
        now = utcnow()
        if cid:
            if not conn.execute("SELECT 1 FROM hrm_labour_consults WHERE id=? AND body_id=?", (cid, bid)).fetchone():
                return "hrm.er.err.not_found"
            conn.execute("UPDATE hrm_labour_consults SET met_on=?, topic=?, attendees=?, outcome=?, updated_at=? "
                         "WHERE id=?", vals + (now, cid))
        else:
            conn.execute("INSERT INTO hrm_labour_consults (body_id, met_on, topic, attendees, outcome, created_by, "
                         "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)", (bid,) + vals + (user["username"], now, now))
        S.audit(conn, user, "hrm_labour_consult", f"body {bid}: {met}")
        conn.commit()
        return None
    finally:
        conn.close()
