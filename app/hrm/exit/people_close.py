"""What a leaver is still inside of when the exit completes: reviews, improvement plans, training, raise
proposals, policy lists, onboarding, the probation case and the roster. exit/services.complete() calls close_people_records(); every part is the owning
module's own function f(conn, employee_id, last_working_day, user, reason) -> [what it closed]."""
import logging

from app.db import utcnow
from app.hrm.core import services as S

log = logging.getLogger(__name__)


def _exit_trips(conn, emp_id, lwd, actor, reason):
    from app.hrm.travel.services import cancel_for_leaver
    n = cancel_for_leaver(conn, emp_id, lwd, actor or {"username": "system"})
    return [f"{n} trip(s) cancelled"] if n else []


def exit_onboarding(conn, emp_id, lwd, actor, reason):
    """A plan whose workflow already ended (probation passed / failed) keeps that result; any other is cancelled."""
    from app.hrm.exit.services import _cancel_instance
    out, now = [], utcnow()
    for p in conn.execute("SELECT p.id, p.wf_instance_id, i.status AS wf, i.outcome FROM hrm_onb_plans p LEFT JOIN "
                          "hrm_wf_instances i ON i.id=p.wf_instance_id WHERE p.employee_id=? AND p.status='active' ORDER BY p.id",
                          (emp_id,)).fetchall():
        if p["wf"] == "open":
            _cancel_instance(conn, p["wf_instance_id"], (actor or {}).get("username"), reason)
        to = "completed" if p["wf"] == "completed" else "cancelled"
        conn.execute("UPDATE hrm_onb_plans SET status=?, outcome=?, updated_at=? WHERE id=?",
                     (to, p["outcome"] if p["outcome"] in ("confirmed", "dismissed") else None, now, p["id"]))
        out.append(f"onboarding plan {p['id']}: active -> {to}")
    for table, note, name in (("hrm_onb_preboarding", "note", "preboarding"), ("hrm_it_handoffs", "done_note", "IT hand-over")):
        for r in conn.execute(f"SELECT id, status FROM {table} WHERE employee_id=? AND status IN ('open','in_progress','ready') "
                              "ORDER BY id", (emp_id,)).fetchall():
            conn.execute(f"UPDATE {table} SET status='cancelled', {note}=? WHERE id=?", (reason, r["id"]))
            out.append(f"{name} {r['id']}: {r['status']} -> cancelled")
    return out


def exit_probation(conn, emp_id, lwd, actor, reason):
    from app.probation.constants import ActionType, Status
    from app.probation.services import _record
    out, now, user = [], utcnow(), actor or {"username": "system"}
    for c in conn.execute(f"SELECT id, status FROM prob_cases WHERE employee_id=? AND status IN ({','.join('?' * len(Status.ACTIVE))}) "
                          "AND COALESCE(is_deleted,0)=0 ORDER BY id", (emp_id, *Status.ACTIVE)).fetchall():
        conn.execute("UPDATE prob_cases SET status=?, closed_by=?, closed_at=?, updated_at=? WHERE id=?",
                     (Status.CANCELLED, user.get("username"), now, now, c["id"]))
        conn.execute("UPDATE prob_evaluations SET status=?, updated_at=? WHERE case_id=?", (Status.CANCELLED, now, c["id"]))
        _record(conn, c["id"], None, user, ActionType.CANCEL, c["status"], Status.CANCELLED, reason)
        out.append(f"probation case {c['id']}: {c['status']} -> {Status.CANCELLED}")
    return out


def exit_roster(conn, emp_id, lwd, actor, reason):
    n = conn.execute("DELETE FROM hrm_roster WHERE employee_id=? AND work_date>? AND SUBSTR(work_date,1,7) NOT IN "
                     "(SELECT period FROM hrm_att_periods WHERE status='closed')", (emp_id, lwd)).rowcount or 0
    return [f"{n} roster day(s) after {lwd} removed"] if n else []


def _parts():
    from app.hrm.comp.services import exit_proposals
    from app.hrm.engage.services import exit_policy_acks
    from app.hrm.learn.services import exit_learning
    from app.hrm.perf.services import exit_pips, exit_reviews
    return (exit_reviews, exit_pips, exit_learning, exit_proposals, exit_policy_acks, _exit_trips,
            exit_onboarding, exit_probation, exit_roster)


def close_people_records(conn, emp_id, lwd, actor):
    """Close the leaver's open records on the caller's transaction (the caller commits). `actor` is the user
    completing the exit, None for the system. A part that fails is undone alone, logged and audited, and the
    exit goes on. -> the list of what was closed.
    shortcut: inside a web request on PostgreSQL db.py rolls the whole transaction back on a DATABASE error, so
    that one error is raised again rather than leaving half an exit; isolate it too if db.py learns savepoints."""
    closed = []
    for part in _parts():
        name = part.__name__
        conn.execute("SAVEPOINT people_close")
        try:
            done = part(conn, emp_id, lwd, actor, "Employee left the company")
        except Exception as e:                                               # noqa: BLE001
            log.exception("exit: %s failed for employee %s", name, emp_id)
            try:
                conn.execute("ROLLBACK TO SAVEPOINT people_close")
            except Exception:                                                # noqa: BLE001
                raise e                                     # the savepoint is gone: the exit itself was rolled back
            done = []
            S.audit(conn, actor, "hrm_exit_close_failed", f"employee {emp_id}: {name} ({type(e).__name__})")
        conn.execute("RELEASE SAVEPOINT people_close")
        for line in done:
            S.audit(conn, actor, "hrm_exit_close", f"employee {emp_id}: {line}")
        closed += done
    return closed
