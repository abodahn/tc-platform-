# -*- coding: utf-8 -*-
"""
Who hears what when a maintenance ticket moves, so nobody waits silently.

stage_changed() is called from ONE place, services.set_ticket_status, so every path
(ticket page, machine screen, kanban board, TC Terminal) tells the same people. It only
QUEUES notices with services._notify_people; the caller's _flush_notes sends them after
its commit, so a rolled-back move tells nobody. It says only what the service functions
do not already say:
  * review_assign already tells the technician "assigned to you";
  * record_test (fail) already tells the technician; close_ticket already tells the requester.

  requester  : a technician is on it / waiting for a part / fixed - please try it /
               not accepted (with the reason) / cancelled / closed (kanban close)
  managers   : waiting for a technician / passed its test - please close / test failed
               (people.managers = holders of maint_manage, never a role name)
  technician : his ticket was reopened

Also here: comment notices (comment_added) and the background sweep run from the
procurement scheduler / POST /api/cron/tick (SLA breaches + preventive maintenance due),
so those no longer wait for somebody to open the dashboard.
"""
import logging
from urllib.parse import quote

from app.db import get_db
from app.timefmt import now_local
from app.maintenance import messages, people
from app.maintenance import services as svc

log = logging.getLogger("tc.maintenance.notify")

PRE_WORK = {"draft", "submitted", "under_review", "reopened", "rejected"}
WORK = {"assigned", "diagnosis", "repair"}
PARTS = {"spare_required", "waiting_stock", "waiting_approval", "approved_issue", "parts_issued"}
NEEDS_TECH = {"submitted", "under_review", "reopened"}

T_UPDATE = "Update on your report"
T_TRY = "Please try the machine"
T_NEED = "Ticket waiting for a technician"
T_CLOSE = "Ready to close"
T_FAILED = "Repair test failed"          # same title record_test uses (already translated)
T_REOPEN = "Ticket reopened"
T_COMMENT = "New comment on a ticket"
T_PM = "Preventive maintenance due"

# Bell text is translated by English template (messages.translate); registered here so
# this module carries its own strings. Plain words: these reach workers on phones.
TEXT = {
    T_UPDATE: {"ar": "جديد في البلاغ بتاعك", "tr": "Bildiriminizle ilgili güncelleme"},
    "%s (%s): a technician is on it": {
        "ar": "%s (%s): فني استلم البلاغ وشغال عليه", "tr": "%s (%s): bir teknisyen ilgileniyor"},
    "%s (%s): waiting for a spare part": {
        "ar": "%s (%s): مستنيين قطعة غيار", "tr": "%s (%s): yedek parça bekleniyor"},
    "%s (%s) was not accepted: %s": {
        "ar": "%s (%s) البلاغ اترفض: %s", "tr": "%s (%s) kabul edilmedi: %s"},
    "%s (%s) was not accepted": {
        "ar": "%s (%s) البلاغ اترفض", "tr": "%s (%s) kabul edilmedi"},
    "%s (%s) was cancelled": {
        "ar": "%s (%s) البلاغ اتلغى", "tr": "%s (%s) iptal edildi"},
    T_TRY: {"ar": "جرّب المكنة لو سمحت", "tr": "Lütfen makineyi deneyin"},
    "%s (%s) is fixed - please try it and confirm": {
        "ar": "%s (%s) اتصلحت - جرّبها وقول لو شغالة", "tr": "%s (%s) onarıldı - lütfen deneyip onaylayın"},
    T_NEED: {"ar": "بلاغ مستني فني", "tr": "Teknisyen bekleyen talep"},
    "%s (%s) has no technician yet": {
        "ar": "%s (%s) لسه محدش من الفنيين استلمه", "tr": "%s (%s) henüz bir teknisyene atanmadı"},
    T_CLOSE: {"ar": "جاهز للقفل", "tr": "Kapatılmaya hazır"},
    "%s (%s) passed its test - please close it": {
        "ar": "%s (%s) اتجربت وشغالة - اقفل البلاغ لو سمحت", "tr": "%s (%s) testi geçti - lütfen kapatın"},
    "%s (%s) failed its test - back to repair": {
        "ar": "%s (%s) فشلت في التجربة - رجعت للتصليح", "tr": "%s (%s) testi geçemedi - onarıma geri döndü"},
    T_REOPEN: {"ar": "البلاغ اتفتح تاني", "tr": "Talep yeniden açıldı"},
    "%s (%s) was reopened - please check it again": {
        "ar": "%s (%s) اتفتح تاني - بص عليه تاني لو سمحت", "tr": "%s (%s) yeniden açıldı - lütfen tekrar kontrol edin"},
    "%s (%s) was reopened: %s - please check it again": {
        "ar": "%s (%s) اتفتح تاني: %s - بص عليه تاني لو سمحت",
        "tr": "%s (%s) yeniden açıldı: %s - lütfen tekrar kontrol edin"},
    T_COMMENT: {"ar": "تعليق جديد على بلاغ", "tr": "Talepte yeni yorum"},
    "%s (%s): %s wrote: %s": {"ar": "%s (%s): %s كتب: %s", "tr": "%s (%s): %s yazdı: %s"},
    T_PM: {"ar": "صيانة وقائية مطلوبة", "tr": "Önleyici bakım zamanı geldi"},
    "%s preventive job(s) due: %s": {
        "ar": "%s شغلانة صيانة وقائية معادها جه: %s", "tr": "Zamanı gelen %s önleyici bakım işi: %s"},
}
for _k, _v in TEXT.items():
    messages.MESSAGES.setdefault(_k, _v)


def _ticket(conn, ticket_id):
    return conn.execute(
        "SELECT ticket_no, machine_code, assigned_to FROM mnt_tickets WHERE id=?",
        (ticket_id,)).fetchone()


def _managers(conn):
    return people.usernames(people.managers(conn))


def stage_changed(conn, ticket_id, old_status, new_status, actor, comment=None):
    """Queue the notices for one status move. Never raises into the workflow: the
    savepoint keeps a failed SELECT from aborting the caller's PostgreSQL transaction.
    shortcut: a SHARED PG connection (db wrapper) rolls the whole transaction back on any
    statement error before we get here; _stage only reads known columns, so that stays
    theoretical - upgrade by giving the wrapper savepoint awareness if it ever bites."""
    conn.execute("SAVEPOINT mnt_note")
    try:
        _stage(conn, ticket_id, old_status, new_status, actor, comment)
        conn.execute("RELEASE SAVEPOINT mnt_note")
    except Exception:                                        # noqa: BLE001
        log.warning("stage notice for ticket %s failed", ticket_id, exc_info=True)
        try:
            conn.execute("ROLLBACK TO SAVEPOINT mnt_note")
            conn.execute("RELEASE SAVEPOINT mnt_note")
        except Exception:                                    # noqa: BLE001
            log.warning("stage notice savepoint already gone (ticket %s)", ticket_id)


def _stage(conn, ticket_id, old, new, actor, comment=None):
    t = _ticket(conn, ticket_id)
    if not t:
        return
    args = (t["ticket_no"] or svc.doc_no("MNT", ticket_id), t["machine_code"] or "-")
    link = f"/maintenance/tickets/{ticket_id}"
    tech = svc._usernames_for(conn, [t["assigned_to"]])

    def tell(who, title, msg, extra=(), url=link, email=True):
        svc._notify_people(conn, who, title, msg, url, args=args + tuple(extra), actor=actor,
                           email=email)

    # --- the person who reported it ---
    req = svc._requester_usernames(conn, ticket_id)
    if new in WORK and old in PRE_WORK:
        tell(req, T_UPDATE, "%s (%s): a technician is on it", email=False)
    elif new in PARTS and old not in PARTS and new != "parts_issued":   # issued = not waiting
        tell(req, T_UPDATE, "%s (%s): waiting for a spare part", email=False)
    elif new == "testing":
        # the machine screen is where "Works fine / Still has a problem" lives; a QR
        # reporter has no account, so the managers (who may record the test) are asked
        url = f"/maintenance/m/{quote(t['machine_code'])}" if t["machine_code"] else link
        tell(req or _managers(conn), T_TRY, "%s (%s) is fixed - please try it and confirm", url=url)
    elif new == "rejected":
        # the reason only from THIS move (reject_ticket passes it); the column may be stale
        reason = (comment or "").strip()
        if reason:
            tell(req, T_UPDATE, "%s (%s) was not accepted: %s", (reason,))
        else:
            tell(req, T_UPDATE, "%s (%s) was not accepted")
    elif new == "cancelled":
        tell(req, T_UPDATE, "%s (%s) was cancelled")
    elif new == "closed":   # close_ticket() tells the requester itself and never comes here
        svc._notify_people(conn, req, "Ticket closed", "%s has been closed", link,
                           args=args[:1], actor=actor)

    # --- the managers ---
    if new in NEEDS_TECH and old not in NEEDS_TECH and not (t["assigned_to"] or "").strip():
        tell(_managers(conn), T_NEED, "%s (%s) has no technician yet")
    elif new == "resolved":
        tell(_managers(conn), T_CLOSE, "%s (%s) passed its test - please close it")
    elif old == "testing" and new == "repair":   # record_test already told the technician
        tell([u for u in _managers(conn) if u not in tech], T_FAILED,
             "%s (%s) failed its test - back to repair")

    # --- the technician ---
    if new == "reopened":
        reason = (comment or "").strip()
        if reason:
            tell(tech, T_REOPEN, "%s (%s) was reopened: %s - please check it again", (reason,))
        else:
            tell(tech, T_REOPEN, "%s (%s) was reopened - please check it again")


def comment_added(conn, ticket_id, author, body):
    """Queue 'new comment' for the other side: the requester and the assigned technician
    (never the author). The caller flushes after its commit."""
    t = _ticket(conn, ticket_id)
    if not t:
        return
    who = svc._requester_usernames(conn, ticket_id) + svc._usernames_for(conn, [t["assigned_to"]])
    text = " ".join((body or "").split())
    name = (author or {}).get("full_name") or (author or {}).get("username") or "-"
    svc._notify_people(conn, who, T_COMMENT, "%s (%s): %s wrote: %s",
                       f"/maintenance/tickets/{ticket_id}",
                       args=(t["ticket_no"] or svc.doc_no("MNT", ticket_id), t["machine_code"] or "-",
                             name, text[:140] + ("..." if len(text) > 140 else "")),
                       actor=author, email=False)


# --- background sweep (scheduler thread + /api/cron/tick) --------------------
def pm_due(conn=None):
    """Bell each active PM plan whose next_due (company day) has come, ONCE per due date:
    to its assignee when the typed name is a user, else to the managers. One grouped
    notice per person, so a backlog of overdue plans is one bell, not hundreds. The
    mnt_notifications row per (plan, due date) is both the inbox entry and the dedupe."""
    own = conn is None
    if own:
        conn = get_db()
    try:
        today = now_local().date().isoformat()
        groups = {}
        for p in conn.execute(
                "SELECT p.id, p.title, p.assigned_to, p.next_due, m.code mcode FROM mnt_pm_plans p "
                "LEFT JOIN mnt_machines m ON m.id=p.machine_id WHERE p.active=1").fetchall():
            due = svc.iso_day(p["next_due"])     # unreadable date: skipped, never a crash
            if not due or due > today:
                continue
            what = "%s (%s)" % (p["title"] or "PM", p["mcode"] or "-")
            key = "%s due %s" % (what, due)
            if conn.execute("SELECT 1 FROM mnt_notifications WHERE entity_type='pm_due' "
                            "AND entity_id=? AND message=?", (p["id"], key)).fetchone():
                continue
            svc.notify(conn, "maintenance_manager", T_PM, key, "pm_due", p["id"], "info",
                       "/maintenance/pm")
            who = tuple(svc._usernames_for(conn, [p["assigned_to"]]) or _managers(conn))
            groups.setdefault(who, []).append(what)
        for who, items in groups.items():
            svc._notify_people(conn, list(who), T_PM, "%s preventive job(s) due: %s", "/maintenance/pm",
                               args=(len(items), ", ".join(items[:5]) + (" ..." if len(items) > 5 else "")))
        if groups:
            conn.commit()
            svc._flush_notes(conn)
        return sum(len(v) for v in groups.values())
    finally:
        if own:
            conn.close()


def sweep():
    """One background pass: SLA breaches (was dashboard-load only) + PM due. Both idempotent."""
    return {"sla": svc.sync_sla_breaches(), "pm": pm_due()}
