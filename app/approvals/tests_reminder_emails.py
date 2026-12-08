# -*- coding: utf-8 -*-
"""Overdue-approval reminder emails (owner request 2026-11-28).

Day 2 (level 1): the person whose turn it is gets ONE high-importance HTML email,
key sentence in bold, the people after him named. Day 4 (level 2): whose turn it
is gets a high-importance email, the NEXT rung's signers a heads-up (email +
bell), the admins their critical bell. Never the CEO / Board; never on hold;
never twice; nothing for steps escalated before the deploy. SMTP is stubbed:
no connection is ever opened.

    python -m app.approvals.tests_reminder_emails
"""
import os
import sys
import tempfile
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

SENT = []


class FakeSMTP:
    """Captures messages; never touches the network."""
    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self, **k):
        pass

    def login(self, *a):
        pass

    def send_message(self, msg):
        SENT.append(msg)


def _app():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    os.environ.setdefault("TC_ENV", "development")
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="remind_"), "r.db")
    config.Config.DATABASE_URL = ""  # config read DATABASE_URL/TC_DATABASE_URL at import: never a real DB
    from app import create_app
    from app.approvals import services as _whs  # noqa: E402
    _whs.wh_fields_missing = lambda items: []  # fixtures leave lines unclassified; the gate: tests_whclass
    app = create_app()
    from app.services import alerts as AL
    AL.smtplib = types.SimpleNamespace(SMTP=FakeSMTP)
    config.Config.SMTP_HOST = "smtp.example.test"
    config.Config.SMTP_USER = ""
    config.Config.PUBLIC_URL = "https://portal.example.test"
    return app


def _ago(hours):
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")


PASS = []


def ok(label, cond, info=""):
    PASS.append(bool(cond))
    print(("  PASS  " if cond else "  FAIL  ") + label + ("" if cond else "  -> %r" % (info,)))


def html_of(m):
    part = m.get_body(("html",))
    return part.get_content() if part else ""


def text_of(m):
    part = m.get_body(("plain",))
    return part.get_content() if part else ""


def run():
    app = _app()
    with app.app_context():
        from app.db import get_db
        from app.approvals import services as svc, constants as C

        conn = get_db()
        conn.execute("UPDATE users SET is_active=0")
        def add(u, role, extra=None):
            conn.execute(
                "INSERT INTO users (username, password_hash, full_name, role, is_active, "
                "extra_perms, email, lang_pref, created_at) VALUES (?,?,?,?,1,?,?,'en','2026-01-01')",
                (u, "x", u, role, extra, u + "@example.test"))
        signer = {}
        for stage, roles in C.STAGE_ROLES.items():
            role = sorted(roles)[0]
            if stage == "warehouse":
                role = "storekeeper"
            add("rm_" + stage, role)
            signer[stage] = {"username": "rm_" + stage, "role": role}
        add("rm_admin", "super_admin")
        add("rm_req", "executive_viewer")
        for v in ("RM Vendor", "RM A", "RM B", "RM C"):
            conn.execute("INSERT INTO proc_vendors (name, is_active, created_at) "
                         "VALUES (?,1,'2026-01-01')", (v,))
        conn.commit()
        for st in signer:
            signer[st]["id"] = conn.execute("SELECT id FROM users WHERE username=?",
                                            (signer[st]["username"],)).fetchone()["id"]
        conn.close()
        reqr = {"username": "rm_req", "id": 9001}
        buyer = signer["purchasing"]

        def q(sql, args=()):
            c = get_db()
            try:
                return [dict(r) for r in c.execute(sql, args).fetchall()]
            finally:
                c.close()

        def ex(sql, args=()):
            c = get_db()
            c.execute(sql, args)
            c.commit()
            c.close()

        def cur(pid):
            return q("SELECT s.* FROM pr_steps s JOIN pr_requests p ON p.id=s.pr_id "
                     "WHERE s.pr_id=? AND s.seq=p.current_seq AND s.status='pending'", (pid,))[0]

        def new_pr(title):
            pid, _ = svc.create_pr({"title": title, "department": "IT", "currency": "EGP"},
                                   [{"item": "Toner", "unit": "Pcs", "qty": 10,
                                     "unit_price": 0}], reqr, submit=False, priced=False)
            good, msg = svc.submit_pr(pid, reqr)
            assert good, msg
            return pid

        def price(pid):
            li = q("SELECT id FROM pr_items WHERE pr_id=?", (pid,))[0]["id"]
            good, msg = svc.price_pr(pid, {li: 100}, {"vendor": "RM Vendor", "currency": "EGP",
                                                      "tax_rate": 0}, buyer)
            assert good, msg

        def sign_until(pid, stop):
            for _ in range(20):
                st = cur(pid)
                if st["stage"] == stop:
                    return
                if st["stage"] == "purchasing" and q("SELECT pricing_status FROM pr_requests "
                                                     "WHERE id=?", (pid,))[0]["pricing_status"] == "unpriced":
                    price(pid)
                good, msg = svc.act_on_step(pid, signer[st["stage"]], "approve")
                if not good and msg == "needs_quotes":
                    for v in ("RM A", "RM B", "RM C"):
                        svc.add_quote(pid, {"payment_terms": "30 days", "vendor": v, "amount": 1000},
                                      buyer, filename="q.pdf", content_type="application/pdf",
                                      content_b64="JVBERi0xLjQK")
                    continue
                assert good, (st["stage"], msg)
            raise AssertionError("ladder did not reach " + stop)

        def age(pid, hours, escalated=0, escalated2=None):
            st = cur(pid)
            ex("UPDATE pr_steps SET activated_at=?, escalated=?, escalated_at=?, escalated2_at=? "
               "WHERE id=?", (_ago(hours), escalated, _ago(hours - 48) if escalated else None,
                              escalated2, st["id"]))

        def escalate():
            SENT.clear()
            svc.run_escalations()
            return list(SENT)

        def to(m):
            return {a.strip() for a in str(m["To"]).split(",")}

        def bells(pid, title, user=None):
            sql, a = "SELECT * FROM notifications WHERE link IN (?,?) AND title=?", [svc._pr_link(pid), svc._sign_link(pid), title]
            if user:
                sql, a = sql + " AND target_user=?", a + [user]
            return q(sql, a)

        svc.set_budget("IT", 10000000)
        svc.run_escalations()          # anything the seed left pending is out of the way

        print("\n--- day 2: the person whose turn it is ---------------------")
        p1 = new_pr("Printer toner")
        pr1 = q("SELECT * FROM pr_requests WHERE id=?", (p1,))[0]
        age(p1, 50)
        sent = escalate()
        ok("exactly one email for the event", len(sent) == 1, [(m["Subject"], m["To"]) for m in sent])
        m = sent[0] if sent else {}
        ok("to the storekeeper whose turn it is", sent and to(m) == {"rm_warehouse@example.test"},
           sent and m["To"])
        ok("Importance: High / X-Priority 1 / Priority urgent",
           sent and m["Importance"] == "High" and m["X-Priority"] == "1 (Highest)"
           and m["Priority"] == "urgent")
        ok("subject says action needed + PR no", sent and "Action needed" in m["Subject"]
           and pr1["pr_no"] in m["Subject"], sent and m["Subject"])
        h = html_of(m) if sent else ""
        key = (f"{pr1['pr_no']} — Printer toner has been waiting with you for more than 2 days "
               f"at Warehouse. Every day it waits holds up the people after you: ")
        ok("bold key sentence in the HTML", "<b>" + key in h, h[:400])
        ok("next stages listed in order", "Warehouse Manager → Procurement Manager → " in h)
        ok("Sign now button with the public ?sign=1 link",
           "Sign now" in h and f"https://portal.example.test{svc._sign_link(p1)}" in h)
        ok("plain-text fallback carries the sentence", key in text_of(m))
        ok("bell still created for the signer", bells(p1, "Approval overdue", "rm_warehouse"))
        ok("requester never emailed", not any("rm_req@example.test" in to(x) for x in sent))
        ok("second run sends nothing", escalate() == [])

        print("\n--- day 2 in Arabic -----------------------------------------")
        ex("UPDATE users SET lang_pref='ar' WHERE username='rm_warehouse'")
        p2 = new_pr("Cable ties")
        age(p2, 50)
        sent = escalate()
        h = html_of(sent[0]) if sent else ""
        ok("one email, Arabic RTL", len(sent) == 1 and 'dir="rtl"' in h, len(sent))
        ok("Arabic sentence + Arabic stage names",
           "مستني عندك من أكتر من يومين" in h and "المخزن" in h and "مدير المخزن" in h, h[:600])
        ok("Arabic subject", sent and "مطلوب إجراء" in sent[0]["Subject"])
        ex("UPDATE users SET lang_pref='en' WHERE username='rm_warehouse'")

        print("\n--- day 4: signer + next rung + admins ----------------------")
        p3 = new_pr("Pallet wrap")
        pr3 = q("SELECT * FROM pr_requests WHERE id=?", (p3,))[0]
        sign_until(p3, "warehouse_manager")
        age(p3, 100, escalated=1)        # level 1 already went out
        sent = escalate()
        by_to = {frozenset(to(x)): x for x in sent}
        sig = by_to.get(frozenset({"rm_warehouse_manager@example.test"}))
        nxt = by_to.get(frozenset({"rm_purchasing@example.test"}))
        ok("signer gets a high-importance 4-day email", sig is not None
           and sig["Importance"] == "High", [(x["Subject"], x["To"]) for x in sent])
        hs = html_of(sig) if sig else ""
        ok("bold 4-day sentence names who was told",
           f"<b>{pr3['pr_no']} — Pallet wrap has now waited 4 days with you at Warehouse Manager. "
           f"The people after you in the approval cycle (Procurement Manager) have been informed" in hs,
           hs[:600])
        ok("next rung gets a normal-importance heads-up", nxt is not None
           and nxt["Importance"] is None and nxt["X-Priority"] is None)
        ok("heads-up sentence", nxt is not None and
           f"{pr3['pr_no']} — Pallet wrap is held at Warehouse Manager for 4 days; it will reach "
           f"you after that signature." in html_of(nxt))
        ok("heads-up bell for the next rung", bells(p3, f"Coming to you: {pr3['pr_no']}", "rm_purchasing"))
        ok("admin critical bell kept", bells(p3, "Approval overdue (level 2)", "rm_admin"))
        ok("admin keeps its plain email", frozenset({"rm_admin@example.test"}) in by_to)
        ok("signer gets no second (plain) email", len(sent) == 3, len(sent))
        ok("nothing approved or skipped", cur(p3)["stage"] == "warehouse_manager")
        ok("second run sends nothing", escalate() == [])

        print("\n--- day 4 on the warehouse rung: turn vs next rung ---------")
        pw = new_pr("Shrink film")
        prw = q("SELECT * FROM pr_requests WHERE id=?", (pw,))[0]
        age(pw, 100, escalated=1)
        sent = escalate()
        urgent = [x for x in sent if x["Importance"] == "High"]
        ok("urgent 4-day email only to whose turn it is (storekeeper)",
           [to(x) for x in urgent] == [{"rm_warehouse@example.test"}], [x["To"] for x in urgent])
        ok("...and it names the next rung as told", urgent and
           "(Warehouse Manager) have been informed" in html_of(urgent[0]))
        ok("Warehouse Manager gets the heads-up instead",
           any(to(x) == {"rm_warehouse_manager@example.test"} and x["Importance"] is None
               for x in sent), [x["To"] for x in sent])
        ok("...and the heads-up bell", bells(pw, f"Coming to you: {prw['pr_no']}",
                                            "rm_warehouse_manager"))
        ok("...while the critical bell still reaches every rung signer",
           bells(pw, "Approval overdue (level 2)", "rm_warehouse_manager"))

        print("\n--- send back restarts the clock ----------------------------")
        pb = new_pr("Sewing needles")
        old = cur(pb)
        sign_until(pb, "warehouse_manager")
        ex("UPDATE pr_steps SET activated_at=?, escalated=1, escalated_at=?, escalated2_at=? "
           "WHERE id=?", (_ago(100), _ago(52), _ago(4), old["id"]))
        good, msg = svc.send_back(pb, old["seq"], "recount the stock", signer["warehouse_manager"])
        assert good, msg
        ok("sent back: rung stamps cleared", cur(pb)["escalated"] == 0
           and cur(pb)["escalated2_at"] is None, cur(pb))
        ok("sent back: nothing fires right away", escalate() == [])
        age(pb, 50)
        sent = escalate()
        ok("...and the day-2 reminder works again later",
           [to(x) for x in sent] == [{"rm_warehouse@example.test"}], [x["To"] for x in sent])

        print("\n--- CEO excluded --------------------------------------------")
        p4 = new_pr("Generator overhaul")
        sign_until(p4, "ceo")
        age(p4, 50)
        sent = escalate()
        ok("CEO rung day 2: no email", not sent, [(x["Subject"], x["To"]) for x in sent])
        ok("…but the escalation is stamped", cur(p4)["escalated"] == 1)
        age(p4, 100, escalated=1)
        sent = escalate()
        ok("CEO rung day 4: CEO not emailed",
           not any("rm_ceo@example.test" in to(x) for x in sent), [x["To"] for x in sent])
        ok("…admin bell kept", bells(p4, "Approval overdue (level 2)", "rm_admin"))

        p5 = new_pr("Compressor")
        pr5 = q("SELECT * FROM pr_requests WHERE id=?", (p5,))[0]
        sign_until(p5, "cfo")
        age(p5, 100, escalated=1)
        sent = escalate()
        ok("next rung is CEO: CEO gets no heads-up email",
           not any("rm_ceo@example.test" in to(x) for x in sent), [x["To"] for x in sent])
        ok("…nor a heads-up bell", not bells(p5, f"Coming to you: {pr5['pr_no']}"))
        cfo = [x for x in sent if to(x) == {"rm_cfo@example.test"}]
        ok("CFO still gets the 4-day email (admins named as told)", cfo and
           "procurement administrators have been informed" in html_of(cfo[0]))

        print("\n--- preferences, hold, pre-escalated ------------------------")
        ex("UPDATE users SET notif_prefs='{\"email\": false}' WHERE username='rm_warehouse'")
        p6 = new_pr("Gloves")
        age(p6, 50)
        sent = escalate()
        ok("email pref off: no email", not sent, [x["To"] for x in sent])
        ok("…bell still there", bells(p6, "Approval overdue", "rm_warehouse"))
        ex("UPDATE users SET notif_prefs=NULL WHERE username='rm_warehouse'")

        p7 = new_pr("Boots")
        good, msg = svc.hold_request(p7, "waiting for the supplier sample", signer["warehouse"])
        assert good, msg
        age(p7, 50)
        sent = escalate()
        ok("held request: no reminder email", not any("rm_warehouse@example.test" in to(x)
                                                       for x in sent), [x["To"] for x in sent])
        good, msg = svc.resume_request(p7, "sample arrived", signer["warehouse"])
        assert good, msg
        ok("resume restarts the clock (stamps cleared)", cur(p7)["escalated"] == 0)
        ok("...nothing fires on the run right after", escalate() == [])
        age(p7, 50)
        sent = escalate()
        ok("...day-2 reminder fires once it is late again",
           [to(x) for x in sent] == [{"rm_warehouse@example.test"}], [x["To"] for x in sent])

        p8 = new_pr("Helmets")
        age(p8, 100, escalated=1, escalated2=_ago(2))
        sent = escalate()
        ok("pre-escalated step (deploy): nothing sent", not sent, [x["To"] for x in sent])

        ex("UPDATE users SET is_active=0 WHERE username='rm_warehouse'")
        ex("INSERT INTO users (username, password_hash, full_name, role, is_active, email, "
           "lang_pref, created_at) VALUES ('rm_store2','x','rm_store2','storekeeper',1,"
           "'rm_store2@example.test','en','2026-01-01')")
        p9 = new_pr("Masks")
        age(p9, 50)
        sent = escalate()
        ok("inactive signer skipped, active one emailed",
           [to(x) for x in sent] == [{"rm_store2@example.test"}], [x["To"] for x in sent])

    print("\n" + ("RESULT: ALL GREEN" if all(PASS) else "RESULT: FAILURES ABOVE")
          + " (%d/%d)" % (sum(PASS), len(PASS)))
    return all(PASS)


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
