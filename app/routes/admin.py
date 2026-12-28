"""
TC Platform — Admin Center.

Manage users, edit integrated-system URLs/ports/launch modes, and review
audit logs. All write actions are audit-logged.
"""
import json

from flask import (Blueprint, render_template, request, redirect, url_for,
                   flash, abort, session, jsonify)
from werkzeug.security import generate_password_hash

from config import Config
from app.db import ensure_user_signatures, get_db, log_audit, utcnow
from app.timefmt import local
from app.auth import permission_required, current_user
from app.security import (all_role_choices, ROLES, validate_password,
                          has_permission, role_label, PERMISSIONS,
                          effective_roles, refresh_db_roles, permission_catalogue,
                          BUILTIN_ROLE_KEYS)
from app.accounts import services as accsvc
from app.accounts.constants import AccountStatus

bp = Blueprint("admin", __name__, url_prefix="/admin")


@bp.route("/")
@permission_required("access_admin")
def index():
    # The audit trail is the super admin's alone (owner, 2026-11-29): for anyone
    # else the rows, the action list and the count are never read.
    sees_audit = (current_user() or {}).get("role") == "super_admin"
    conn = get_db()
    try:
        users = conn.execute(
            "SELECT id, username, full_name, email, role, is_active, extra_perms, notif_prefs, "
            "(sig_png IS NOT NULL AND sig_png<>'') AS has_sig FROM users ORDER BY id").fetchall()
        systems = conn.execute("SELECT * FROM systems ORDER BY sort_order").fetchall()
        audit = (conn.execute("SELECT * FROM audit_logs ORDER BY id DESC LIMIT 300").fetchall()
                 if sees_audit else [])
        audit_actions = [r["action"] for r in conn.execute(
            "SELECT DISTINCT action FROM audit_logs ORDER BY action").fetchall()
            if r["action"]] if sees_audit else []
        counts = {
            "users": conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"],
            "systems": conn.execute("SELECT COUNT(*) c FROM systems").fetchone()["c"],
            "integrated": conn.execute("SELECT COUNT(*) c FROM systems WHERE is_integrated=1").fetchone()["c"],
            "audit": (conn.execute("SELECT COUNT(*) c FROM audit_logs").fetchone()["c"]
                      if sees_audit else 0),
        }
        user_by_role = {r["role"]: r["c"] for r in conn.execute(
            "SELECT role, COUNT(*) c FROM users GROUP BY role").fetchall()}
    finally:
        conn.close()
    # Full role list (code + admin-managed) for the Roles tab
    eff = effective_roles()
    roles_list = []
    for key in sorted(eff.keys()):
        perms = eff[key]["perms"]
        roles_list.append({
            "key": key, "label": eff[key]["label"], "perms": perms,
            "n_perms": ("all" if "*" in perms else len(perms)),
            "is_builtin": key in BUILTIN_ROLE_KEYS,
            "users": user_by_role.get(key, 0),
        })
    from app.test_cast import CAST
    have = {u["username"] for u in users}
    test_cast = [{"username": u, "role": (eff.get(r) or {}).get("label") or r,
                  "exists": u in have} for u, r, _fn, _d in CAST]
    return render_template("admin.html", users=users, systems=systems, audit=audit,
                           roles=all_role_choices(), counts=counts, active="admin",
                           roles_list=roles_list, perm_groups=permission_catalogue(),
                           audit_actions=audit_actions, test_cast=test_cast,
                           sees_audit=sees_audit)


# ==========================================================================
# Account registration management (server-side authorised via users_* perms)
# ==========================================================================
@bp.route("/registrations")
@permission_required("users_view")
def registrations():
    status = request.args.get("status") or None
    q = request.args.get("q") or None
    return render_template("admin_registrations.html", active="registrations",
                           rows=accsvc.list_registrations(status, q),
                           counts=accsvc.status_counts(), status=status or "", q=q or "",
                           AccountStatus=AccountStatus)


@bp.route("/registrations/email-log")
@permission_required("users_view")
def registration_mail_log():
    """Why a registration produced no email.

    The applicant is told nothing — deliberately, so an address cannot be
    tested to find out who has an account. This is the other half of that: an
    administrator can see the real reason, behind users_view.
    """
    if (current_user() or {}).get("role") != "super_admin":
        abort(404)      # it lists auth_events rows: the audit trail is the super admin's alone
    only_problems = request.args.get("filter", "problems") != "all"
    q = (request.args.get("q") or "").strip() or None
    rows = accsvc.registration_mail_log(only_problems=only_problems, q=q)
    return render_template("admin_registration_maillog.html", active="registrations",
                           rows=rows, only_problems=only_problems, q=q or "")


@bp.route("/registrations/<int:uid>")
@permission_required("users_view")
def registration_detail(uid):
    acc = accsvc.get_account(uid)
    if not acc:
        abort(404)
    # Security history is audit trail: the super admin's alone (owner, 2026-11-29).
    sees_audit = (current_user() or {}).get("role") == "super_admin"
    return render_template("admin_registration_detail.html", active="registrations", acc=acc,
                           history=accsvc.security_history(uid) if sees_audit else [],
                           roles=all_role_choices(),
                           org=accsvc.org_options(), AccountStatus=AccountStatus)


@bp.route("/registrations/<int:uid>/approve", methods=["POST"])
@permission_required("users_approve")
def registration_approve(uid):
    f = request.form
    ok, err = accsvc.approve(current_user(), uid, f.get("role"),
                             f.get("scope_department") or None, f.get("scope_section") or None)
    flash("Account approved and activated." if ok else f"Could not approve ({err}).",
          "success" if ok else "error")
    return redirect(url_for("admin.registration_detail", uid=uid))


_REJECT_NOT_PENDING = {
    "en": "This account is not waiting for approval, so it cannot be rejected. Nothing was changed.",
    "ar": "الحساب ده مش مستني موافقة، فمينفعش يترفض. مفيش حاجة اتغيّرت.",
    "tr": "Bu hesap onay beklemiyor, bu yüzden reddedilemez. Hiçbir şey değiştirilmedi.",
}


@bp.route("/registrations/<int:uid>/reject", methods=["POST"])
@permission_required("users_reject")
def registration_reject(uid):
    ok, err = accsvc.reject(current_user(), uid, request.form.get("reason", ""))
    if ok:
        msg = "Registration rejected."
    elif err == "not_pending":
        msg = _REJECT_NOT_PENDING.get(current_user().get("lang_pref"), _REJECT_NOT_PENDING["en"])
    elif err == "reason_required":
        msg = "A reason is required to reject."
    else:
        msg = f"Could not reject ({err})."
    flash(msg, "success" if ok else "error")
    return redirect(url_for("admin.registration_detail", uid=uid))


@bp.route("/registrations/<int:uid>/suspend", methods=["POST"])
@permission_required("users_suspend")
def registration_suspend(uid):
    accsvc.suspend(current_user(), uid)
    flash("Account suspended.", "success")
    return redirect(url_for("admin.registration_detail", uid=uid))


@bp.route("/registrations/<int:uid>/reactivate", methods=["POST"])
@permission_required("users_suspend")
def registration_reactivate(uid):
    accsvc.reactivate(current_user(), uid)
    flash("Account reactivated.", "success")
    return redirect(url_for("admin.registration_detail", uid=uid))


@bp.route("/registrations/<int:uid>/unlock", methods=["POST"])
@permission_required("users_unlock")
def registration_unlock(uid):
    accsvc.unlock(current_user(), uid)
    flash("Account unlocked.", "success")
    return redirect(url_for("admin.registration_detail", uid=uid))


@bp.route("/registrations/<int:uid>/reset", methods=["POST"])
@permission_required("users_initiate_password_reset")
def registration_reset(uid):
    accsvc.admin_initiate_reset(current_user(), uid)
    flash("Password-reset email sent to the user.", "success")
    return redirect(url_for("admin.registration_detail", uid=uid))


@bp.route("/registrations/<int:uid>/role", methods=["POST"])
@permission_required("users_assign_role")
def registration_role(uid):
    f = request.form
    ok, err = accsvc.assign_role(current_user(), uid, f.get("role"),
                                 f.get("scope_department") or None, f.get("scope_section") or None)
    flash("Role & scope updated." if ok else "Could not assign that role.",
          "success" if ok else "error")
    return redirect(url_for("admin.registration_detail", uid=uid))


@bp.route("/registrations/export.csv")
@permission_required("users_view")
def registrations_export():
    import io
    import csv
    from flask import Response
    rows = accsvc.list_registrations(request.args.get("status") or None,
                                     request.args.get("q") or None, 100000)

    def cell(v):
        s = "" if v is None else str(v)
        return "'" + s if s[:1] in ("=", "+", "-", "@") else s

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Name", "Email", "Employee ID", "Company", "Department", "Job Title",
                "Status", "Role", "Registered"])
    for r in rows:
        w.writerow([cell(r.get("full_name")), cell(r.get("email")), cell(r.get("employee_id")),
                    cell(r.get("company")), cell(r.get("department")), cell(r.get("job_title")),
                    cell(r.get("account_status")), cell(r.get("role")), cell(local(r.get("created_at")))])
    return Response(buf.getvalue().encode("utf-8-sig"), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=registrations.csv"})


@bp.route("/roles/save", methods=["POST"])
@permission_required("manage_users")
def save_role():
    """Create or update an admin-managed role from the Roles editor."""
    f = request.form
    key = (f.get("role_key") or "").strip().lower().replace(" ", "_")[:40]
    label = (f.get("label") or "").strip()[:80]
    perms = [p for p in f.getlist("perms[]") if p in PERMISSIONS]
    if not key or not label:
        flash("role_invalid", "error")
        return redirect(url_for("admin.index") + "#roles")
    if key == "super_admin":
        flash("role_reserved", "error")
        return redirect(url_for("admin.index") + "#roles")
    conn = get_db()
    try:
        row = conn.execute("SELECT id FROM custom_roles WHERE role_key=?", (key,)).fetchone()
        is_builtin = 1 if key in BUILTIN_ROLE_KEYS else 0
        pj = json.dumps(perms)
        from app.hrm.admin.services import role_perms_changed
        role_perms_changed(conn, current_user(), key, (effective_roles().get(key) or {}).get("perms") or (), perms)
        if row:
            conn.execute("UPDATE custom_roles SET label=?, perms_json=?, updated_at=? WHERE role_key=?",
                         (label, pj, utcnow(), key))
        else:
            conn.execute(
                "INSERT INTO custom_roles (role_key,label,perms_json,is_builtin,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?)", (key, label, pj, is_builtin, utcnow(), utcnow()))
        conn.commit()
    finally:
        conn.close()
    refresh_db_roles()
    log_audit(current_user()["username"], "role_save",
              f"{key}: {len(perms)} perms", request.remote_addr or "")
    flash("role_saved", "success")
    return redirect(url_for("admin.index") + "#roles")


@bp.route("/roles/<role_key>/delete", methods=["POST"])
@permission_required("manage_users")
def delete_role(role_key):
    """Delete an admin-managed role. If it overrides a code role, this reverts to
    the code default. Blocked while users are still assigned to it."""
    conn = get_db()
    try:
        in_use = conn.execute("SELECT COUNT(*) c FROM users WHERE role=?", (role_key,)).fetchone()["c"]
        is_code_only = role_key in BUILTIN_ROLE_KEYS and not conn.execute(
            "SELECT 1 FROM custom_roles WHERE role_key=?", (role_key,)).fetchone()
        if is_code_only:
            flash("role_builtin_locked", "error")
        elif in_use and role_key not in BUILTIN_ROLE_KEYS:
            flash("role_in_use", "error")   # custom role still assigned -> reassign first
        else:
            was = (effective_roles().get(role_key) or {}).get("perms") or ()
            conn.execute("DELETE FROM custom_roles WHERE role_key=?", (role_key,))
            from app.hrm.admin.services import role_perms_changed
            role_perms_changed(conn, current_user(), role_key, was, (ROLES.get(role_key) or {}).get("perms") or ())
            conn.commit()
            refresh_db_roles()
            log_audit(current_user()["username"], "role_delete", role_key, request.remote_addr or "")
            flash("role_deleted", "success")
    finally:
        conn.close()
    return redirect(url_for("admin.index") + "#roles")


@bp.route("/users/add", methods=["POST"])
@permission_required("manage_users")
def add_user():
    f = request.form
    username = (f.get("username") or "").strip()
    password = f.get("password") or ""
    full_name = (f.get("full_name") or "").strip()
    email = (f.get("email") or "").strip()
    role = f.get("role") or "normal_user"
    from app.security import effective_roles as _eff
    # same check as Edit User: the form offers Admin-created roles too
    if not username or not password or role not in _eff():
        flash("user_invalid", "error")
        return redirect(url_for("admin.index") + "#users")
    ok, msg = validate_password(password)
    if not ok:
        flash(msg, "error")
        return redirect(url_for("admin.index") + "#users")
    conn = get_db()
    try:
        exists = conn.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone()
        if exists:
            flash("user_exists", "error")
        else:
            uid = conn.execute(
                """INSERT INTO users (username,password_hash,full_name,email,role,created_at)
                   VALUES (?,?,?,?,?,?)""",
                (username, generate_password_hash(password), full_name, email, role, utcnow())).lastrowid
            from app.hrm.admin.services import role_changed
            role_changed(conn, current_user(), uid, username, {"role": None}, {"role": role})
            conn.commit()
            ensure_user_signatures(conn)          # can sign today, not only after the next restart
            log_audit(current_user()["username"], "user_create",
                      f"Created user {username} ({role})", request.remote_addr or "")
            flash("user_added", "success")
    finally:
        conn.close()
    return redirect(url_for("admin.index") + "#users")


@bp.route("/users/test-cast", methods=["POST"])
@permission_required("manage_users")
def create_test_cast():
    """Create the whole test cast (app/test_cast.py) in one go.

    Same permission as Add user, which can already create every one of these
    roles one form at a time — so this adds no authority, it only saves
    thirteen forms. Existing accounts are never touched, the password must pass
    the same policy as any other account, and it is typed twice because a typo
    here would lock thirteen accounts at once."""
    from app.test_cast import seed
    f = request.form
    password = f.get("password") or ""
    if password != (f.get("password2") or ""):
        flash("test_cast_mismatch", "error")
        return redirect(url_for("admin.index") + "#users")
    ok, msg = validate_password(password)
    if not ok:
        flash(msg, "error")
        return redirect(url_for("admin.index") + "#users")
    conn = get_db()
    try:
        created, _updated, skipped = seed(conn, password)
    finally:
        conn.close()
    log_audit(current_user()["username"], "test_cast_create",
              "Created %d test account(s): %s. Left %d existing untouched."
              % (len(created), ", ".join(created) or "none", len(skipped)),
              request.remote_addr or "")
    flash("test_cast_done" if created else "test_cast_none", "success")
    return redirect(url_for("admin.index") + "#users")


def _parse_user_rows(fs):
    """Parse an uploaded address list into [{username, full_name, email}].

    The parsing itself lives in app/user_roster.py, shared with
    scripts/seed_users_from_excel.py — the same file must not import differently
    through the two doors. This function only turns a failure into a message.

    Returns None when NOTHING could be parsed, having flashed why. This route
    creates real accounts: an empty result rendered as a green 0/0/0/0 panel
    tells the admin their roster imported when it did not.

    Two flashes, not one interpolated sentence: the toast layer translates a
    flash by exact key lookup, so the column list the admin needs to see has to
    travel as its own fragment or the whole message stays English.
    """
    from app.user_roster import parse_roster, safe_fragment, TableError
    try:
        rows, reason, columns = parse_roster(fs)
    except TableError as exc:
        flash("m_import_unreadable", "error")
        flash(safe_fragment(exc), "error")  # the reader's own reason for refusing
        return None
    if reason == "no_header":
        flash("m_import_no_header", "error")
        if columns:
            flash(columns, "error")        # what the file actually had, verbatim
        return None
    if reason == "no_rows":
        flash("m_import_no_rows", "error")
        return None
    return rows


@bp.route("/users/import", methods=["GET", "POST"])
@permission_required("manage_users")
def import_users():
    """Bulk-create users from an uploaded Excel/CSV (default role: itsm_user)."""
    roles = all_role_choices()
    valid_roles = {r[0] for r in roles} | set(ROLES.keys())
    if request.method == "GET":
        return render_template("admin_users_import.html", roles=roles, result=None, active="admin")

    fs = request.files.get("file")
    role = (request.form.get("role") or "itsm_user").strip()
    mode = request.form.get("pw_mode") or "random"
    shared = request.form.get("shared_password") or ""
    lang = request.form.get("lang") if request.form.get("lang") in ("ar", "tr") else "en"
    if role not in valid_roles:
        role = "itsm_user"
    if not (fs and fs.filename):
        flash("m_import_choose_file", "error")
        return redirect(url_for("admin.import_users"))
    rows = _parse_user_rows(fs)
    if rows is None:                       # the parser flashed the specific reason
        return redirect(url_for("admin.import_users"))
    if mode == "shared":
        ok, msg = validate_password(shared)
        if not ok:
            flash(msg, "error")
            return redirect(url_for("admin.import_users"))

    import secrets as _secrets
    import io as _io
    import csv as _csv
    import base64 as _b64
    from app.hrm.admin.services import role_changed
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"      # handed out on paper, typed on a phone: no l/1/I, o/0/O, capitals or signs
    now = utcnow()
    created = skipped = errors = renewed = 0
    creds, seen = [], set()
    conn = get_db()
    try:
        for r in rows:
            u = r["username"]
            if u in seen:
                continue
            seen.add(u)
            try:
                pw = shared if mode == "shared" else "".join(_secrets.choice(alphabet) for _ in range(12))
                if conn.execute("SELECT 1 FROM users WHERE username=?", (u,)).fetchone():
                    # the sheet was lost: a new password, only while nobody has used the account
                    if request.form.get("renew") and mode != "shared" and conn.execute(
                            "UPDATE users SET password_hash=? WHERE username=? AND must_change_password=1 AND last_login_at IS NULL",
                            (generate_password_hash(pw), u)).rowcount:
                        renewed += 1
                        creds.append((u, r["full_name"], r["email"], pw))
                    else:
                        skipped += 1
                    continue
                uid = conn.execute(
                    "INSERT INTO users (username,password_hash,full_name,email,role,lang_pref,must_change_password,created_at) "
                    "VALUES (?,?,?,?,?,?,1,?)",
                    (u, generate_password_hash(pw), r["full_name"] or u, r["email"], role, lang, now)).lastrowid
                role_changed(conn, current_user(), uid, u, {"role": None}, {"role": role})    # HR hears of HR roles
                created += 1
                if mode != "shared":
                    creds.append((u, r["full_name"], r["email"], pw))
            except Exception:  # noqa: BLE001
                errors += 1
        conn.commit()
        ensure_user_signatures(conn)
    finally:
        conn.close()
    log_audit(current_user()["username"], "users_import",
              f"Imported {created} users as {role} (new passwords {renewed}, skipped {skipped}, errors {errors})",
              request.remote_addr or "")
    cred_b64 = None
    if creds:
        buf = _io.StringIO()
        w = _csv.writer(buf)
        w.writerow(["username", "full_name", "email", "temp_password"])
        w.writerows(creds)
        cred_b64 = _b64.b64encode(buf.getvalue().encode("utf-8-sig")).decode("ascii")
    result = {"total": len(rows), "created": created, "renewed": renewed, "skipped": skipped, "errors": errors,
              "role": role, "cred_b64": cred_b64, "n_creds": len(creds), "shared": mode == "shared"}
    return render_template("admin_users_import.html", roles=roles, result=result, active="admin")


@bp.route("/users/<int:uid>/edit", methods=["POST"])
@permission_required("manage_users")
def edit_user(uid):
    """Update an existing user's name, email and role, and optionally reset their
    password. Guards against an admin accidentally removing their own admin access."""
    f = request.form
    full_name = (f.get("full_name") or "").strip()
    email = (f.get("email") or "").strip()
    role = f.get("role") or "normal_user"
    new_password = f.get("password") or ""
    # extra per-user permissions (granted on top of the role)
    extra = [p for p in f.getlist("perms[]") if p in PERMISSIONS]
    extra_json = json.dumps(extra)
    only_mine = f.get("only_mine") == "1"
    email_off = f.get("email_off") == "1"
    from app.security import effective_roles as _eff
    if role not in _eff():
        flash("user_invalid", "error")
        return redirect(url_for("admin.index") + "#users")
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        if not row:
            abort(404)
        # Don't let the current admin strip their own admin access and get locked out
        # (consider both the role and any extra per-user grants).
        grants_admin = (has_permission(role, "access_admin")
                        or "access_admin" in extra or "*" in extra)
        if row["username"] == current_user()["username"] and not grants_admin:
            flash("cannot_demote_self", "error")
            return redirect(url_for("admin.index") + "#users")
        from app.hrm.admin.services import _extra, role_changed
        if (row["username"] == current_user()["username"] and current_user().get("role") != "super_admin"
                and (role != row["role"] or set(extra) != _extra(dict(row)))):
            flash("hrm.adm.err.own_role", "error")          # nobody but a super admin edits their own rights
            return redirect(url_for("admin.index") + "#users")
        if new_password:
            ok, msg = validate_password(new_password)
            if not ok:
                flash(msg, "error")
                return redirect(url_for("admin.index") + "#users")
            conn.execute(
                "UPDATE users SET full_name=?, email=?, role=?, extra_perms=?, password_hash=?, "
                "session_epoch=COALESCE(session_epoch,0)+1 WHERE id=?",
                (full_name, email, role, extra_json, generate_password_hash(new_password), uid))
            # the reset ends that user's live sessions and removes their fingerprint sign-ins;
            # keep the admin's own session if they reset themselves
            from app.services import passkey as _pk
            _pk.revoke_all(uid)
            if row["username"] == current_user()["username"]:
                session["ep"] = conn.execute("SELECT session_epoch FROM users WHERE id=?",
                                             (uid,)).fetchone()["session_epoch"]
        else:
            conn.execute("UPDATE users SET full_name=?, email=?, role=?, extra_perms=? WHERE id=?",
                         (full_name, email, role, extra_json, uid))
        # merged, so the user's own email on/off choice is kept
        try:
            prefs = json.loads(row["notif_prefs"] or "{}")
        except ValueError:
            prefs = {}
        if not isinstance(prefs, dict):
            prefs = {}
        prefs["only_mine"] = only_mine
        if f.get("email_off_shown") == "1":     # a form without the box keeps the user's choice
            prefs["email"] = not email_off      # same switch as the user's own profile toggle
        conn.execute("UPDATE users SET notif_prefs=? WHERE id=?", (json.dumps(prefs), uid))
        role_changed(conn, current_user(), uid, row["username"], dict(row), {"role": role, "extra_perms": extra_json})
        conn.commit()
        log_audit(current_user()["username"], "user_edit",
                  f"Edited {row['username']}: name={full_name}, role={role}, "
                  f"+{len(extra)} extra perms, email only mine={'on' if only_mine else 'off'}, "
                  f"emails={'off' if email_off else 'on'}" 
                  + (", password reset" if new_password else ""),
                  request.remote_addr or "")
        flash("user_saved", "success")
    finally:
        conn.close()
    return redirect(url_for("admin.index") + "#users")


@bp.route("/users/<int:uid>/toggle", methods=["POST"])
@permission_required("manage_users")
def toggle_user(uid):
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        if not row:
            abort(404)
        if row["username"] == current_user()["username"]:
            flash("cannot_disable_self", "error")
        else:
            newval = 0 if row["is_active"] else 1
            conn.execute("UPDATE users SET is_active=? WHERE id=?", (newval, uid))
            if not newval:                      # HR steps waiting on this person go to the HR manager
                from app.hrm.workflow import reassign_tasks
                reassign_tasks(conn, uid, "account switched off", current_user())
            conn.commit()
            log_audit(current_user()["username"], "user_toggle",
                      f"Set {row['username']} active={newval}", request.remote_addr or "")
    finally:
        conn.close()
    return redirect(url_for("admin.index") + "#users")


@bp.route("/systems/<int:sid>/edit", methods=["POST"])
@permission_required("manage_integrations")
def edit_system(sid):
    f = request.form
    base_url = (f.get("base_url") or "").strip()
    health_url = (f.get("health_url") or "").strip()
    port = f.get("port")
    launch_mode = f.get("launch_mode") or "new_tab"
    enabled = 1 if f.get("enabled") == "on" else 0
    owner = (f.get("owner") or "").strip()
    try:
        port = int(port) if port else None
    except ValueError:
        port = None
    if launch_mode not in ("new_tab", "same_tab", "embed"):
        launch_mode = "new_tab"
    conn = get_db()
    try:
        row = conn.execute("SELECT key FROM systems WHERE id=?", (sid,)).fetchone()
        if not row:
            abort(404)
        # Convenience: if only the Base URL is provided, auto-derive the Health URL
        # from the known endpoint path for this system, so an admin can paste just
        # one address per system (e.g. a Cloudflare tunnel URL).
        if base_url and not health_url:
            from app.db import _INTEGRATION_ENDPOINTS
            ep = _INTEGRATION_ENDPOINTS.get(row["key"])
            if ep:
                _p, hpath = ep
                health_url = base_url.rstrip("/") + ("/" if hpath in ("", "/") else hpath)
        conn.execute(
            """UPDATE systems SET base_url=?, health_url=?, port=?, launch_mode=?,
               enabled=?, owner=? WHERE id=?""",
            (base_url or None, health_url or None, port, launch_mode, enabled, owner, sid))
        conn.commit()
        log_audit(current_user()["username"], "system_edit",
                  f"Edited integration {row['key']} -> {base_url}", request.remote_addr or "")
        flash("system_saved", "success")
    finally:
        conn.close()
    return redirect(url_for("admin.index") + "#integrations")


# ---------------------------------------------------------------------------
# Garamento knowledge base — edit the assistant's built-in how-to manual.
# ---------------------------------------------------------------------------
@bp.route("/garamento")
@permission_required("access_admin")
def garamento():
    from app.services import garamento_kb as kb
    topics = kb.list_all()
    edit = None
    ekey = (request.args.get("edit") or "").strip()
    if ekey:
        edit = kb.get_one(ekey)
    return render_template("admin_garamento.html", topics=topics, edit=edit, active="garamento_kb")


@bp.route("/garamento/save", methods=["POST"])
@permission_required("access_admin")
def garamento_save():
    from app.services import garamento_kb as kb
    f = request.form
    try:
        key = kb.save(
            topic_key=f.get("topic_key", ""),
            title=f.get("title", ""),
            keywords=f.get("keywords", ""),
            body=f.get("body", ""),
            active=1 if f.get("active") else 0,
            seq=int(f.get("seq") or 100),
        )
    except ValueError:
        flash("Title and body are required.", "error")
        return redirect(url_for("admin.garamento"))
    except Exception:  # noqa: BLE001
        flash("Could not save the topic.", "error")
        return redirect(url_for("admin.garamento"))
    log_audit(current_user()["username"], "garamento_topic_save", key, request.remote_addr or "")
    flash("Guidance saved — Garamento is up to date.", "success")
    return redirect(url_for("admin.garamento"))


@bp.route("/garamento/<topic_key>/toggle", methods=["POST"])
@permission_required("access_admin")
def garamento_toggle(topic_key):
    from app.services import garamento_kb as kb
    row = kb.get_one(topic_key)
    if row:
        kb.set_active(topic_key, 0 if row.get("active") else 1)
        log_audit(current_user()["username"], "garamento_topic_toggle", topic_key, request.remote_addr or "")
    return redirect(url_for("admin.garamento"))


@bp.route("/garamento/<topic_key>/delete", methods=["POST"])
@permission_required("access_admin")
def garamento_delete(topic_key):
    from app.services import garamento_kb as kb
    kb.delete(topic_key)
    log_audit(current_user()["username"], "garamento_topic_delete", topic_key, request.remote_addr or "")
    flash("Topic deleted.", "success")
    return redirect(url_for("admin.garamento"))


@bp.route("/garamento/reset", methods=["POST"])
@permission_required("access_admin")
def garamento_reset():
    from app.services import garamento_kb as kb
    kb.reset_defaults()
    log_audit(current_user()["username"], "garamento_topic_reset", "", request.remote_addr or "")
    flash("Restored the default guidance topics.", "success")
    return redirect(url_for("admin.garamento"))


# ==========================================================================
# Error codes (owner, 2026-12-10): every 500 is kept under a code the person
# reads off the error page; this lists them with the cause and the fix.
# ==========================================================================
def _super_admin_only():
    if (current_user() or {}).get("role") != "super_admin":
        abort(404)      # tracebacks carry request data: the super admin's alone


@bp.route("/maintenance-mode", methods=["POST"])
@permission_required("access_admin")
def maintenance_mode():
    """Shut the system to everybody but super admins, or open it again."""
    _super_admin_only()
    from app import maint_mode
    on = request.form.get("on") == "1"
    maint_mode.switch(on, request.form.get("note"), current_user(), request.remote_addr or "")
    flash("maint.on_done" if on else "maint.off_done", "success")
    return redirect(url_for("admin.index"))


# ==========================================================================
# Live monitor (owner, 2026-12-26): who is on, where, doing what (app/livemon.py)
# ==========================================================================
def _live(view, *args):
    _super_admin_only()
    conn = get_db()
    try:
        out = view(conn, *args)
    finally:
        conn.close()
    if out is None:
        abort(404)
    resp = jsonify(out)
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _live_days():
    n = request.args.get("days", 1, type=int)
    return n if n in (1, 7, 30) else 1


@bp.route("/live")
@permission_required("access_admin")
def live():
    _super_admin_only()
    from app import livemon
    return render_template("admin_live.html", active="admin", rooms=livemon.ROOMS, tz=Config.TC_TZ)


@bp.route("/live/poll")
@permission_required("access_admin")
def live_poll():
    from app import livemon
    return _live(livemon.poll, request.args.get("since", 0, type=int), request.args.get("beat", 0, type=int))


@bp.route("/live/overview")
@permission_required("access_admin")
def live_overview():
    from app import livemon
    return _live(livemon.overview, _live_days())


@bp.route("/live/person/<path:username>")
@permission_required("access_admin")
def live_person(username):
    from app import livemon
    return _live(livemon.person, username)


@bp.route("/live.xlsx")
@permission_required("access_admin")
def live_xlsx():
    """The people table as a sheet, for the days picked on the screen."""
    _super_admin_only()
    import io
    import openpyxl
    from datetime import datetime, timezone
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter
    from app import livemon
    from app.services.file_view import file_response
    from app.services.reports import _cell
    days = _live_days()
    conn = get_db()
    try:
        rows = livemon.people_table(conn, days)
        part = livemon.partial(conn, days)
        part = part and " (from %s)" % part         # nobody counted these before
    finally:
        conn.close()
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Today" if days == 1 else "Last %d days" % days
    ws.append(["Name", "Username", "Role", "Sign-ins", "Visits", "Minutes online" + part,
               "Pages opened" + part, "Actions", "Refused" + part, "Last seen"])
    for r in rows:
        ws.append([_cell(r["name"]), _cell(r["u"]), _cell(r["role"]), r["logins"], r["visits"], r["minutes"], r["views"],
                   r["actions"], r["refused"],
                   local(datetime.fromtimestamp(r["last"], timezone.utc), 16) if r["last"] else "never"])
    for c in ws[1]:
        c.font = Font(bold=True)
    ws.freeze_panes = "B2"
    ws.auto_filter.ref = ws.dimensions
    for i, col in enumerate(ws.iter_cols(), start=1):
        ws.column_dimensions[get_column_letter(i)].width = min(max(len(str(c.value or "")) for c in col) + 3, 40)
    buf = io.BytesIO()
    wb.save(buf)
    return file_response(buf.getvalue(),
                         "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                         "users_activity_%dd.xlsx" % days)


@bp.route("/errors")
@permission_required("access_admin")
def errors():
    _super_admin_only()
    from app.services import errlog
    import traceback
    want = (request.args.get("code") or "").strip().upper()
    try:
        rows = errlog.summary()
        return render_template("admin_errors.html", active="admin", rows=rows, want=want,
                               statuses=errlog.STATUSES)
    except Exception:  # noqa: BLE001 - this page must still show what broke
        from markupsafe import escape
        try:
            conn = get_db()
            conn.rollback()
            raw = [dict(r) for r in conn.execute(
                "SELECT id, code, created_at, path, username, traceback FROM app_errors "
                "ORDER BY id DESC LIMIT 20").fetchall()]
        except Exception:  # noqa: BLE001
            raw = []
        return ("<pre dir='ltr' style='white-space:pre-wrap'>%s\n\n%s</pre>" % (
            escape(traceback.format_exc()),
            escape("\n\n".join("%(code)s  %(created_at)s  %(username)s  %(path)s\n%(traceback)s" % r
                               for r in raw)))), 500


@bp.route("/errors/<code>", methods=["POST"])
@permission_required("access_admin")
def error_fix(code):
    _super_admin_only()
    from app.services import errlog
    f = request.form
    errlog.save_fix(code.strip().upper()[:12], f.get("status", "open"),
                    f.get("cause", "").strip(), f.get("fix", "").strip(),
                    (current_user() or {}).get("username") or "")
    flash("Saved.", "success")
    return redirect(url_for("admin.errors", code=code) + "#" + code)


@bp.route("/errors.xlsx")
@permission_required("access_admin")
def errors_xlsx():
    """The problems sheet: one row per code, with its cause and how it was fixed."""
    _super_admin_only()
    import io
    import openpyxl
    from openpyxl.styles import Font, Alignment
    from openpyxl.utils import get_column_letter
    from app.services import errlog
    from app.services.file_view import file_response
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Error codes"
    ws.append(["Code", "Status", "What happened", "Cause", "How it is solved", "Times",
               "First seen (CLT)", "Last seen (CLT)", "Page", "Users", "Where in the code"])
    for r in errlog.summary():
        ws.append([r["code"], r["status"], "%s: %s" % (r["exc_type"], r["message"]),
                   r["cause"], r["fix"], r["n"], local(r["first_at"]), local(r["last_at"]),
                   "%s %s" % (r["method"] or "", r["path"] or ""), r["users"], r["where_at"]])
    for c in ws[1]:
        c.font = Font(bold=True)
    ws.freeze_panes = "B2"
    for i, col in enumerate(ws.iter_cols(), start=1):
        longest = max(len(str(c.value or "")) for c in col)
        ws.column_dimensions[get_column_letter(i)].width = min(max(longest + 2, 10), 60)
        for c in col[1:]:
            c.alignment = Alignment(wrap_text=True, vertical="top")
    ws.auto_filter.ref = ws.dimensions
    buf = io.BytesIO()
    wb.save(buf)
    return file_response(buf.getvalue(),
                         "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                         "error_codes.xlsx")
