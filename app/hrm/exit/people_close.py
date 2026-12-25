"""What a leaver is still inside of when the exit completes: reviews, improvement plans, training, raise
proposals and policy lists. exit/services.complete() calls close_people_records(); every part is the owning
module's own function f(conn, employee_id, last_working_day, user, reason) -> [what it closed]."""
import logging

from app.hrm.core import services as S

log = logging.getLogger(__name__)


def _exit_trips(conn, emp_id, lwd, actor, reason):
    from app.hrm.travel.services import cancel_for_leaver
    n = cancel_for_leaver(conn, emp_id, lwd, actor or {"username": "system"})
    return [f"{n} trip(s) cancelled"] if n else []


def _parts():
    from app.hrm.comp.services import exit_proposals
    from app.hrm.engage.services import exit_policy_acks
    from app.hrm.learn.services import exit_learning
    from app.hrm.perf.services import exit_pips, exit_reviews
    return (exit_reviews, exit_pips, exit_learning, exit_proposals, exit_policy_acks, _exit_trips)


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
