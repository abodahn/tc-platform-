"""Signed approvals for the payroll steps marked requires_signature (P2.3 payroll manager,
HR manager, FM/CEO; p23a payroll manager). Called from the lane C workflow hooks, inside
workflow.act's transaction: the approver must have a saved digital signature (users.sig_*,
/profile), and the task gets a verifiable sig_ref over who signed what."""
import hashlib


def sign_task(conn, task, decision, user, digest):
    """None, or the error code that refuses the approval."""
    if decision != "approve" or not task.get("requires_signature"):
        return None
    r = conn.execute("SELECT sig_png FROM users WHERE id=?", (user["id"],)).fetchone()
    if not r or not (r["sig_png"] or "").strip():
        return "hrm.pay.err.signature_required"
    sig = hashlib.sha256(r["sig_png"].encode("utf-8")).hexdigest()
    ref = "SIG-" + hashlib.sha256(f"{task['id']}|{user['id']}|{digest}|{sig}".encode()).hexdigest()[:24].upper()
    conn.execute("UPDATE hrm_wf_tasks SET sig_ref=? WHERE id=?", (ref, task["id"]))
    return None
