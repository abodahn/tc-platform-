# -*- coding: utf-8 -*-
"""
Weekly management digest (owner request 2026-11-28), EN / AR / TR.

Sunday from 08:00 Africa/Cairo, the scheduler's pass (scheduler.py) sends one
HTML email per reader language to C.DIGEST_ROLES + every proc_admin holder,
minus the CEO / Board roles. Once per ISO week: the INSERT of the
'digest:YYYY-Www' proc_job_runs row is the claim, so many workers and many
ticks still send it exactly once.

Content: open requests, how many sit > 2 and > 4 days on their rung (by stage),
the five oldest (no signer names), average days per stage this week vs last,
approvals this week (value only for readers money_view() lets see money), and —
for the bottleneck report's readers only (proc_admin / super admin) — one line:
the slowest stage this week and its median hours (bottleneck.slowest_stage).
"""
import logging
from datetime import datetime, timedelta, timezone
from html import escape
from zoneinfo import ZoneInfo

from config import Config
from app.db import get_db
from app.accounts.emails import _shell, _i
from app.approvals import constants as C
from app.approvals import services as svc
from app.approvals import aging as AG
from app.approvals.reminder_emails import stage_name

log = logging.getLogger("tc.procurement.digest")

TZ = ZoneInfo("Africa/Cairo")
SEND_WEEKDAY, SEND_HOUR = 6, 8          # Sunday (Mon=0), 08:00 Cairo
STUCK_DAYS = (C.SLA_HOURS_PER_STAGE / 24.0, 2 * C.SLA_HOURS_PER_STAGE / 24.0)   # 2, 4
_FMT = "%Y-%m-%d %H:%M:%S"


def week_key(now=None):
    """'digest:YYYY-Www' when a digest is due at `now` (Sunday >= 08:00 Cairo), else None."""
    local = (now or datetime.now(timezone.utc)).astimezone(TZ)
    if local.weekday() != SEND_WEEKDAY or local.hour < SEND_HOUR:
        return None
    y, w, _ = local.isocalendar()
    return "digest:%d-W%02d" % (y, w)


def _ts(s):
    try:
        return datetime.strptime(str(s)[:19], _FMT).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def recipients(conn):
    """Active accounts that get the digest: DIGEST_ROLES or proc_admin, never the
    roles that sign the NO_REMINDER_STAGES rungs."""
    roles = svc.stage_roles_map(conn)
    top = set().union(*(roles.get(s, set()) for s in C.NO_REMINDER_STAGES))
    out = []
    for r in conn.execute(
            "SELECT username, role, extra_perms, email, notif_prefs, lang_pref, account_status "
            "FROM users WHERE is_active=1 AND COALESCE(account_status,'active')='active'").fetchall():
        u = dict(r)
        if u["role"] in top:
            continue
        if u["role"] in C.DIGEST_ROLES or svc.user_has_permission(u, "proc_admin"):
            out.append(u)
    return out


def _avg_by_stage(conn, start, end):
    days = {}
    for r in conn.execute(
            "SELECT stage, activated_at, acted_at FROM pr_steps WHERE status IN ('approved','rejected') "
            "AND acted_at >= ? AND acted_at < ? AND activated_at IS NOT NULL",
            (start.strftime(_FMT), end.strftime(_FMT))).fetchall():
        a, b = _ts(r["activated_at"]), _ts(r["acted_at"])
        if a and b:
            days.setdefault(r["stage"], []).append(max(0.0, (b - a).total_seconds() / 86400.0))
    return {s: sum(v) / len(v) for s, v in days.items()}


def collect(conn, now=None):
    """Language-free figures for one digest."""
    now = now or datetime.now(timezone.utc)
    rows = AG._pending_rows(conn)
    for r in rows:
        r["days"] = AG._days(r.get("activated_at") or r.get("submitted_at")) or 0.0
    stuck = {}
    for r in rows:
        if r["days"] > STUCK_DAYS[0]:
            s = stuck.setdefault(r["stage"], [0, 0])
            s[0] += 1
            s[1] += r["days"] > STUCK_DAYS[1]
    order = {s: i for i, s in enumerate(C.LADDER_RANK)}
    week, prev = now - timedelta(days=7), now - timedelta(days=14)
    approved = conn.execute(
        "SELECT * FROM pr_requests WHERE approved_at >= ? AND approved_at < ? "
        "AND COALESCE(is_active,1)=1", (week.strftime(_FMT), now.strftime(_FMT))).fetchall()
    open_n = conn.execute("SELECT COUNT(*) c FROM pr_requests WHERE status='pending' "
                          "AND COALESCE(is_active,1)=1").fetchone()["c"]
    this, last = _avg_by_stage(conn, week, now), _avg_by_stage(conn, prev, week)
    return {
        "open": open_n,
        "stuck": sorted(stuck.items(), key=lambda kv: order.get(kv[0], len(order))),
        "oldest": sorted(rows, key=lambda r: -r["days"])[:5],
        "avg": [(s, this.get(s), last.get(s))
                for s in sorted(set(this) | set(last), key=lambda s: order.get(s, len(order)))],
        "approved_n": len(approved),
        "approved_egp": round(sum(svc.egp_commitment(dict(p)) for p in approved), 2),
        "slowest": _slowest(conn, now),
    }


def _slowest(conn, now):
    try:
        from app.approvals.bottleneck import slowest_stage
        return slowest_stage(conn, now)
    except Exception:                       # never cost the digest its other lines
        log.warning("digest: slowest stage skipped", exc_info=True)
        return None


_TD = 'style="padding:6px 8px;border-bottom:1px solid #e6e8ec"'
_TH = ('style="padding:6px 8px;border-bottom:1px solid #e6e8ec;font-size:12.5px;color:#6b7280;'
       'text-align:%s"')


def _table(head, rows, lang="en"):
    th = _TH % ("right" if lang == "ar" else "left")
    h = "".join(f"<th {th}>{escape(x)}</th>" for x in head)
    b = "".join("<tr>" + "".join(f"<td {_TD}>{c}</td>" for c in r) + "</tr>" for r in rows)
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            f'style="border-collapse:collapse;font-size:14px;margin:0 0 16px"><tr>{h}</tr>{b}</table>')


def _h2(t):
    return f'<h2 style="font-size:15px;margin:18px 0 8px">{escape(t)}</h2>'


def _d(v):
    return "—" if v is None else "%.1f" % v


def build(lang, data, money, url, saved=None, bottleneck=False):
    """(subject, html, text) for one reader language; `money` adds the approved value,
    `saved` (EGP, management readers only) the savings tracker's figure for the month,
    `bottleneck` (proc_admin readers) the slowest-stage line."""
    L = lambda en, ar, tr: _i(lang, en, ar, tr)    # noqa: E731
    n2, n4 = sum(s[0] for _, s in data["stuck"]), sum(s[1] for _, s in data["stuck"])
    days = L("days", "يوم", "gün")
    lines = [
        L(f"Open requests waiting for approval: {data['open']}",
          f"طلبات مفتوحة بانتظار الموافقة: {data['open']}",
          f"Onay bekleyen açık talepler: {data['open']}"),
        L(f"Stuck more than 2 days: {n2} · more than 4 days: {n4}",
          f"متوقفة أكثر من يومين: {n2} · أكثر من 4 أيام: {n4}",
          f"2 günden fazla bekleyen: {n2} · 4 günden fazla: {n4}"),
        L(f"Approved this week: {data['approved_n']}", f"تمت الموافقة هذا الأسبوع: {data['approved_n']}",
          f"Bu hafta onaylanan: {data['approved_n']}"),
    ]
    value = f"{data['approved_egp']:,.0f} EGP" if money else ""
    slow = data.get("slowest") if bottleneck else None
    if slow:
        sn, sh = stage_name(slow[0], lang), "%.0f" % slow[1] if slow[1] >= 10 else "%.1f" % slow[1]
        lines.append(L(f"Slowest stage this week: {sn}, median {sh} h",
                       f"أبطأ مرحلة هذا الأسبوع: {sn}، الوسيط {sh} ساعة",
                       f"Bu haftanın en yavaş aşaması: {sn}, medyan {sh} sa"))
    html_lines = [escape(x) for x in lines]
    if value:   # <bdi>: the figure keeps its order inside an Arabic sentence
        lines[2] += " · " + value
        html_lines[2] += f" · <bdi>{escape(value)}</bdi>"
    if saved is not None:
        sv = f"{saved:,.0f} EGP"
        lines.append(L(f"Saved this month: {sv}", f"التوفير هذا الشهر: {sv}", f"Bu ay tasarruf: {sv}"))
        html_lines.append(escape(L("Saved this month:", "التوفير هذا الشهر:", "Bu ay tasarruf:"))
                          + f" <bdi>{escape(sv)}</bdi>")
    body = "".join(f'<p style="font-size:16px;margin:0 0 6px"><b>{x}</b></p>' for x in html_lines)
    if data["stuck"]:
        body += _h2(L("Stuck by stage", "المتوقف حسب المرحلة", "Aşamaya göre bekleyen"))
        body += _table([L("Stage", "المرحلة", "Aşama"), L("> 2 days", "> يومين", "> 2 gün"),
                        L("> 4 days", "> 4 أيام", "> 4 gün")],
                       [(escape(stage_name(s, lang)), c[0], c[1]) for s, c in data["stuck"]], lang)
    if data["oldest"]:
        body += _h2(L("The 5 oldest waiting", "أقدم 5 طلبات منتظرة", "En uzun bekleyen 5 talep"))
        body += _table([L("Request", "الطلب", "Talep"), L("Stage", "المرحلة", "Aşama"),
                        L("Days", "الأيام", "Gün")],
                       [(f"<bdi>{escape(r['pr_no'] or '')}</bdi><br>"
                         f'<span style="color:#6b7280;font-size:12.5px">{escape(r["title"] or "")}</span>',
                         escape(stage_name(r["stage"], lang)), "%d" % r["days"]) for r in data["oldest"]], lang)
    if data["avg"]:
        body += _h2(L("Average days per stage", "متوسط الأيام لكل مرحلة", "Aşama başına ortalama gün"))
        body += _table([L("Stage", "المرحلة", "Aşama"), L("Last 7 days", "آخر 7 أيام", "Son 7 gün"),
                        L("Previous 7", "الـ7 السابقة", "Önceki 7")],
                       [(escape(stage_name(s, lang)), _d(a), _d(b)) for s, a, b in data["avg"]], lang)
    cta = L("Open the aging board", "افتح لوحة زمن الانتظار", "Bekleme panosunu aç")
    heading = L("Weekly procurement digest", "الملخص الأسبوعي للمشتريات", "Haftalık satın alma özeti")
    subject = heading + f" — {data['open']} " + L("open", "مفتوح", "açık") + f", {n2} " + \
        L("stuck", "متوقف", "bekleyen")
    html = _shell(lang, heading, body, cta if url else None, url or None)
    text = "\n".join(lines) + "\n\n" + "\n".join(
        f"{r['pr_no']} — {r['title'] or ''} · {stage_name(r['stage'], lang)} · {int(r['days'])} {days}"
        for r in data["oldest"]) + ((f"\n\n{cta}: {url}") if url else "") + "\n\n— TC Platform"
    return subject, html, text


def send(users, now=None):
    """Email the digest to `users` (dict rows). One message per (language, money) group.
    Returns how many addresses it went to (0 when SMTP is off)."""
    from app.services.alerts import send_html_to
    conn = get_db()
    try:
        data = collect(conn, now)
    finally:
        conn.close()
    base = (getattr(Config, "PUBLIC_URL", "") or "").rstrip("/")
    url = (base + "/procurement/aging") if base else None
    groups = {}
    for u in users:
        # not personal: a user set to only_mine gets no digest
        if u.get("email") and svc._email_enabled(u.get("notif_prefs")):
            full = svc.money_view(u) == "full"
            # the savings line: the savings page's own gate (management, full money view)
            mgmt = full and svc.user_has_permission(u, ("proc_pay", "proc_admin"))
            key = (u.get("lang_pref") or "en", full, mgmt,
                   svc.user_has_permission(u, "proc_admin"))
            groups.setdefault(key, []).append(u["email"])
    saved = None
    if any(k[2] for k in groups):
        try:
            from app.approvals import savings
            saved = savings.month_total(now)
        except Exception:                                    # noqa: BLE001
            log.warning("savings figure left out of the digest", exc_info=True)
    n = 0
    for (lang, money, mgmt, bn), emails in groups.items():
        subject, html, text = build(lang, data, money, url, saved if mgmt else None,
                                    bottleneck=bn)
        if send_html_to(emails, subject, html, text):
            n += len(emails)
    return n


def maybe_send_weekly(now=None):
    """Send this week's digest if it is due and nobody has claimed it. Returns the
    number of addresses sent to, or None when not due / already sent."""
    key = week_key(now)
    if not key:
        return None
    conn = get_db()
    try:
        cur = conn.execute("INSERT OR IGNORE INTO proc_job_runs (job, ran_at) VALUES (?,?)",
                           (key, svc._now()))
        conn.commit()
        if (cur.rowcount or 0) != 1:
            return None
        users = recipients(conn)
    finally:
        conn.close()
    # shortcut: claimed before sending, so an SMTP outage skips that week (never doubles it)
    return send(users, now)
