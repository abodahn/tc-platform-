# -*- coding: utf-8 -*-
""""I'm on leave" self-service (owner request 2026-11-28).

A signer sets their OWN leave (deputy + dates + note) from /my-work or /profile.
It is an ordinary proc_delegations row, so the deputy signs the signer's rungs
inside the window and not outside it, and the day-2 reminder goes to the deputy.
Validation, early end, "not for someone else", audit, bell + email to the
deputy. SMTP is stubbed: no connection is ever opened.

    python -m app.approvals.tests_leave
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
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="leave_"), "l.db")
    os.environ.pop("DATABASE_URL", None)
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


def _day(n):
    from app.timefmt import now_local          # leave dates count in the Cairo day
    return (now_local().date() + timedelta(days=n)).isoformat()


PASS = []


def ok(label, cond, info=""):
    PASS.append(bool(cond))
    print(("  PASS  " if cond else "  FAIL  ") + label + ("" if cond else "  -> %r" % (info,)))


def run():
    app = _app()
    with app.app_context():
        from flask import g
        from app.db import get_db
        from app.approvals import services as svc, constants as C

        conn = get_db()
        conn.execute("UPDATE users SET is_active=0")

        def add(u, role, active=1):
            conn.execute(
                "INSERT INTO users (username, password_hash, full_name, role, is_active, "
                "email, lang_pref, created_at) VALUES (?,?,?,?,?,?,'en','2026-01-01')",
                (u, "x", "Name " + u, role, active, u + "@example.test"))
        signer = {}
        for stage, roles in C.STAGE_ROLES.items():
            role = "storekeeper" if stage == "warehouse" else sorted(roles)[0]
            add("lv_" + stage, role)
            signer[stage] = {"username": "lv_" + stage, "role": role}
        add("lv_dep", "purchasing_manager")      # the deputy: signs, but not the store rung
        add("lv_dep2", "purchasing_manager")
        add("lv_gone", "purchasing_manager", active=0)
        add("lv_req", "executive_viewer")        # a requester who signs nothing
        for v in ("LV Vendor", "LV A", "LV B", "LV C"):
            conn.execute("INSERT INTO proc_vendors (name, is_active, created_at) "
                         "VALUES (?,1,'2026-01-01')", (v,))
        conn.commit()

        def user(u):
            c = get_db()
            try:
                return dict(c.execute("SELECT * FROM users WHERE username=?", (u,)).fetchone())
            finally:
                c.close()
        conn.close()
        for st in signer:
            signer[st] = user(signer[st]["username"])
        store, dep, dep2, req = signer["warehouse"], user("lv_dep"), user("lv_dep2"), user("lv_req")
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
                                     "unit_price": 0}], req, submit=False, priced=False)
            good, msg = svc.submit_pr(pid, req)
            assert good, msg
            return pid

        def client(u):
            cl = app.test_client()
            with cl.session_transaction() as s:
                s["uid"] = u["id"]
                s["ep"] = 0
                s["_csrf_token"] = "tok"
            return cl

        def post(cl, path, data):
            g.pop("user", None)          # drop the per-context current_user cache
            r = cl.post(path, data=dict(data, _csrf="tok"))
            with cl.session_transaction() as s:
                fl = [m for _c, m in s.pop("_flashes", [])]
            return r, fl

        def get(cl, path):
            g.pop("user", None)
            return cl.get(path).get_data(as_text=True)

        def to(m):
            return {a.strip() for a in str(m["To"]).split(",")}

        svc.set_budget("IT", 10000000)
        svc.run_escalations()            # anything the seed left pending is out of the way

        print("\n--- who sees the card / who can be a deputy -----------------")
        st = svc.leave_state(store)
        names = {d["username"] for d in st["deputies"]}
        ok("signer is eligible", st["eligible"] and st["leave"] is None)
        ok("deputy list: active signers only, never me",
           "lv_dep" in names and "lv_warehouse" not in names and "lv_req" not in names
           and "lv_gone" not in names, sorted(names))
        ok("requester who signs nothing is not eligible", not svc.leave_state(req)["eligible"])
        for u in ("lv_twin1", "lv_twin2"):          # same name + role: picker must tell them apart
            ex("INSERT INTO users (username, password_hash, full_name, role, is_active, email, "
               "lang_pref, created_at) VALUES (?,?,?,?,1,?,'en','2026-01-01')",
               (u, "x", "Twin Name", "purchasing_manager", u + "@example.test"))
        tw = [d for d in svc.leave_state(store)["deputies"] if d["label"] == "Twin Name"]
        ok("namesakes get distinct picker text",
           len(tw) == 2 and len({d["label"] + d["hint"] for d in tw}) == 2
           and all(d["username"] in d["hint"] for d in tw), tw)
        ex("UPDATE users SET is_active=0 WHERE username LIKE 'lv_twin%'")

        print("\n--- validation ---------------------------------------------")
        cases = [
            ("not a signer", (req, "lv_dep", _day(0), _day(3)), "not_signer"),
            ("no deputy", (store, "", _day(0), _day(3)), "no_deputy"),
            ("self deputy", (store, "lv_warehouse", _day(0), _day(3)), "self_deputy"),
            ("garbage date", (store, "lv_dep", "tomorrow", _day(3)), "bad_dates"),
            ("end before start", (store, "lv_dep", _day(3), _day(1)), "bad_dates"),
            ("start in the past", (store, "lv_dep", _day(-1), _day(3)), "past_start"),
            ("61 days", (store, "lv_dep", _day(0), _day(60)), "too_long"),
            ("deputy cannot sign", (store, "lv_req", _day(0), _day(3)), "deputy_cannot_sign"),
            ("deputy inactive", (store, "lv_gone", _day(0), _day(3)), "deputy_cannot_sign"),
            ("deputy unknown", (store, "nobody", _day(0), _day(3)), "deputy_cannot_sign"),
        ]
        for label, args, code in cases:
            res = svc.start_leave(*args)
            ok("refused: %s -> %s" % (label, code), res == (False, code), res)
        ok("60 days exactly is the limit, not refused as too long",
           svc.start_leave(store, "lv_req", _day(0), _day(59))[1] != "too_long")
        ok("nothing was saved", not q("SELECT 1 FROM proc_delegations"))

        print("\n--- admin-made open-ended delegation does not break the pages ---")
        cl_dep2 = client(dep2)
        for f_, t_, label in (("", "", "no dates"), (_day(0), "", "no end date")):
            ok("admin adds %s" % label, svc.add_delegation("lv_dep2", "lv_dep", f_, t_, "admin")[0])
            for page in ("/my-work", "/profile"):
                g.pop("user", None)
                r = cl_dep2.get(page)
                h = r.get_data(as_text=True)
                ok("%s renders with %s (banner, no 'None')" % (page, label),
                   r.status_code == 200 and "leave.active" in h and "leave.banner_until" not in h
                   and ">None<" not in h, r.status_code)
            ex("DELETE FROM proc_delegations")
        SENT.clear()
        ex("DELETE FROM notifications")

        print("\n--- before the leave: the deputy cannot sign the store rung ---")
        p1 = new_pr("Printer toner")
        ok("rung is the store", cur(p1)["stage"] == "warehouse")
        ok("deputy may not sign it", not svc.can_act(dep, "warehouse"))
        good, _m = svc.act_on_step(p1, dep, "approve")
        ok("deputy approval refused", not good and cur(p1)["stage"] == "warehouse")

        print("\n--- self-service create (route) -----------------------------")
        cl = client(store)
        SENT.clear()
        r, fl = post(cl, "/procurement/leave", {
            "deputy": "lv_dep", "from_date": _day(0), "to_date": _day(5),
            "note": "Back on the 6th", "next": "/my-work",
            "from_user": "lv_purchasing"})       # a forged owner field is ignored
        ok("redirect back to /my-work", r.status_code == 302 and r.headers["Location"].endswith("/my-work"),
           (r.status_code, r.headers.get("Location")))
        ok("success flash", fl == ["leave.flash_started"], fl)
        d = q("SELECT * FROM proc_delegations WHERE is_active=1")
        ok("one delegation, mine, to the deputy, dated",
           len(d) == 1 and d[0]["from_user"] == "lv_warehouse" and d[0]["to_user"] == "lv_dep"
           and d[0]["from_date"] == _day(0) and d[0]["to_date"] == _day(5), d)
        lid = d[0]["id"] if d else 0
        ok("audited", q("SELECT 1 FROM audit_logs WHERE username='lv_warehouse' "
                        "AND action='proc_leave_start'"))
        ok("deputy bell", q("SELECT 1 FROM notifications WHERE target_user='lv_dep' "
                            "AND title='You can now sign for Name lv_warehouse'"))
        ok("my own bell", q("SELECT 1 FROM notifications WHERE target_user='lv_warehouse' "
                            "AND title='Signing delegated to Name lv_dep'"))
        dm = [m for m in SENT if to(m) == {"lv_dep@example.test"}]
        ok("deputy gets one email", len(dm) == 1, [(m["Subject"], m["To"]) for m in SENT])
        ok("email says who, until when, with the note",
           dm and "Name lv_warehouse" in dm[0]["Subject"] and _day(5) in dm[0]["Subject"]
           and "Back on the 6th" in dm[0].get_body(("html",)).get_content())
        ok("deputy email is normal importance", dm and dm[0]["Importance"] is None)
        ok("nobody else emailed", all(to(m) == {"lv_dep@example.test"} for m in SENT),
           [m["To"] for m in SENT])

        print("\n--- banner + pages ------------------------------------------")
        h = get(cl, "/my-work")
        ok("/my-work shows the banner with deputy + end date + End early",
           "leave.end_early" in h and "Name lv_dep" in h and _day(5) in h, h[:200])
        h = get(cl, "/profile")
        ok("/profile shows the banner too", "leave.end_early" in h and "Name lv_dep" in h)
        h = get(client(dep2), "/my-work")
        ok("another signer sees the 'Going on leave?' form", "leave.title" in h and 'list="lvDeputies"' in h)
        h = get(client(req), "/my-work")
        ok("a non-signer sees no card", 'id="leave"' not in h)

        print("\n--- clashes: one leave at a time, no chains, no cycles -------")
        ok("second leave for me refused",
           svc.start_leave(store, "lv_dep2", _day(1), _day(2)) == (False, "already_away"))
        ok("deputy cannot hand it back to me (cycle)",
           svc.start_leave(dep, "lv_warehouse", _day(1), _day(2)) == (False, "deputy_away"))
        ok("deputy cannot pass it on while covering (chain)",
           svc.start_leave(dep, "lv_dep2", _day(1), _day(2)) == (False, "covering"))
        ok("deputy may go away after my window ends",
           svc.start_leave(dep, "lv_dep2", _day(6), _day(7))[0])
        ex("DELETE FROM proc_delegations WHERE from_user='lv_dep'")
        ok("someone else cannot pick an away person as deputy",
           svc.start_leave(dep2, "lv_warehouse", _day(1), _day(2)) == (False, "deputy_away"))

        # double tap: the second request slipped past the clash check before the
        # first one committed (simulated by blinding that one SELECT)
        class Blind:
            def __init__(self, c):
                self._c = c

            def __getattr__(self, k):
                return getattr(self._c, k)

            def execute(self, sql, args=()):
                if sql.startswith("SELECT 1 FROM proc_delegations") and "d.from_user=?" in sql:
                    return types.SimpleNamespace(fetchone=lambda: None)
                return self._c.execute(sql, args)
        bells = len(q("SELECT 1 FROM notifications WHERE target_user='lv_dep2'"))
        real = svc.get_db
        svc.get_db = lambda: Blind(real())
        try:
            res = svc.start_leave(store, "lv_dep2", _day(1), _day(2))
        finally:
            svc.get_db = real
        ok("racing duplicate refused as already_away", res == (False, "already_away"), res)
        act = q("SELECT id FROM proc_delegations WHERE from_user='lv_warehouse' AND is_active=1")
        ok("only the first leave stays active", [a["id"] for a in act] == [lid], act)
        ok("racing duplicate told nobody",
           len(q("SELECT 1 FROM notifications WHERE target_user='lv_dep2'")) == bells)

        print("\n--- during the window: the deputy signs, and is reminded ----")
        ok("deputy may sign the store rung now", svc.can_act(dep, "warehouse"))
        c = get_db()
        told = svc._step_notify(c, q("SELECT * FROM pr_requests WHERE id=?", (p1,))[0], cur(p1))
        c.close()
        ok("the rung is announced to the deputy, not to me", "lv_dep" in told
           and "lv_warehouse" not in told, told)
        st_id = cur(p1)["id"]
        ex("UPDATE pr_steps SET activated_at=? WHERE id=?", (_ago(50), st_id))
        SENT.clear()
        svc.run_escalations()
        ok("day-2 reminder email goes to the deputy",
           [to(m) for m in SENT] == [{"lv_dep@example.test"}], [m["To"] for m in SENT])
        good, msg = svc.act_on_step(p1, dep, "approve")
        ok("deputy approves the store rung", good and cur(p1)["stage"] != "warehouse", msg)

        print("\n--- someone else cannot end my leave ------------------------")
        r, fl = post(client(dep), "/procurement/leave/%d/end" % lid, {"next": "/profile"})
        ok("refused with a flash, back to /profile",
           fl == ["leave.err_not_yours"] and r.headers["Location"].endswith("/profile"), fl)
        ok("still active", q("SELECT is_active FROM proc_delegations WHERE id=?", (lid,))[0]["is_active"] == 1)
        r, _fl = post(cl, "/procurement/leave/%d/end" % lid, {"next": "https://evil.example.test/"})
        ok("open redirect refused (falls back to /my-work)",
           r.headers["Location"].endswith("/my-work"), r.headers.get("Location"))

        print("\n--- after an early end the deputy cannot sign ---------------")
        ok("leave ended", q("SELECT is_active FROM proc_delegations WHERE id=?", (lid,))[0]["is_active"] == 0)
        ok("end audited", q("SELECT 1 FROM audit_logs WHERE username='lv_warehouse' "
                            "AND action='proc_leave_end'"))
        ok("deputy told it was revoked", q("SELECT 1 FROM notifications WHERE target_user='lv_dep' "
                                           "AND title='Delegation revoked'"))
        p2 = new_pr("Cable ties")
        ok("deputy may not sign any more", not svc.can_act(dep, "warehouse"))
        good, _m = svc.act_on_step(p2, dep, "approve")
        ok("deputy approval refused after the end", not good and cur(p2)["stage"] == "warehouse")
        ok("card is back to the form", svc.leave_state(store)["leave"] is None)

        print("\n--- after the window has passed the deputy cannot sign -------")
        good, lid2 = svc.start_leave(store, "lv_dep", _day(0), _day(2))
        ok("new leave saved", good)
        ok("deputy signs inside the window", svc.can_act(dep, "warehouse"))
        ex("UPDATE proc_delegations SET from_date=?, to_date=? WHERE id=?", (_day(-5), _day(-1), lid2))
        ok("window over -> deputy may not sign", not svc.can_act(dep, "warehouse"))
        ok("an expired leave is not shown as a banner", svc.leave_state(store)["leave"] is None)
        SENT.clear()
        ex("DELETE FROM notifications")
        good, _ = svc.start_leave(store, "lv_dep", _day(3), _day(4))
        ok("future leave shows as scheduled, not yet signing",
           good and svc.leave_state(store)["leave"]["from_date"] == _day(3)
           and not svc.can_act(dep, "warehouse"))
        bell = q("SELECT message FROM notifications WHERE target_user='lv_dep'")
        ok("scheduled leave: deputy bell says 'from <date>', no 'waiting now'",
           len(bell) == 1 and ("from %s." % _day(3)) in bell[0]["message"]
           and "now" not in bell[0]["message"], bell)
        dm = [m for m in SENT if to(m) == {"lv_dep@example.test"}]
        body = dm[0].get_body(("plain",)).get_content() if dm else ""
        ok("scheduled leave: deputy email says 'From <date>', no count",
           len(dm) == 1 and ("From " + _day(3)) in body and "Waiting now" not in body, body[:300])
        h = get(cl, "/my-work")
        ok("/my-work shows 'Leave scheduled' with Cancel", "leave.scheduled" in h and "leave.cancel" in h)

        print("\n--- leave dates are Cairo days: a deputy covers from Cairo midnight ---")
        from app import timefmt
        from app.approvals import item_control as ic
        ex("UPDATE proc_delegations SET is_active=0")
        ex("INSERT INTO proc_delegations (from_user,to_user,from_date,to_date,is_active) "
           "VALUES ('lv_warehouse','lv_dep','2026-01-16','2026-01-16',1)")
        real = (svc.now_local, ic.now_local)
        try:
            for utc, on, shown in (("2026-01-15 21:30", False, True),    # 23:30 Cairo the day before (leave still scheduled)
                            ("2026-01-15 23:30", True, True),     # 01:30 Cairo on the day (UTC still the 15th)
                            ("2026-01-16 22:30", False, False)):  # 00:30 Cairo the day after (UTC still the 16th)
                at = datetime.strptime(utc, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
                svc.now_local = ic.now_local = lambda at=at: at.astimezone(timefmt.TZ)
                c2 = get_db()
                try:
                    got = ("lv_dep" in ic.delegates(c2, "lv_warehouse"),
                           "lv_warehouse" in ic.delegators("lv_dep"),
                           bool(svc.active_delegator_roles("lv_dep")),
                           bool(svc.my_leave("lv_warehouse")))
                finally:
                    c2.close()
                ok("%s UTC: deputy covering = %s" % (utc, on), got == (on, on, on, shown), got)
        finally:
            svc.now_local, ic.now_local = real
            ex("DELETE FROM proc_delegations WHERE from_date='2026-01-16'")

        print("\n--- i18n: every leave.* key in en / ar / tr -----------------")
        import json, re
        root = Path(__file__).resolve().parents[1]
        tpl = (root / "templates" / "approvals" / "_leave.html").read_text(encoding="utf-8")
        used = set(re.findall(r'"(leave\.[a-z_]+)"', tpl))
        used |= {"leave.flash_started", "leave.flash_ended"} | {"leave.err_" + c for _l, _a, c in cases}
        used |= {"leave.err_" + c for c in ("already_away", "covering", "deputy_away", "not_yours")}
        for lg in ("en", "ar", "tr"):
            dct = json.loads((root / "static" / "i18n" / (lg + ".json")).read_text(encoding="utf-8"))
            miss = sorted(k for k in used if not dct.get(k))
            ok("%s.json has all %d keys" % (lg, len(used)), not miss, miss)

    print("\n" + ("RESULT: ALL GREEN" if all(PASS) else "RESULT: FAILURES ABOVE")
          + " (%d/%d)" % (sum(PASS), len(PASS)))
    return all(PASS)


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
