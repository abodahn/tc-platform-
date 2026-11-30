"""Account lockout after wrong passwords (owner, 2026-11-30) — throwaway DB.

    python -m app.accounts.tests_lockout

LOCK_AFTER wrong passwords in a row lock the account in the DB for LOCK_MINUTES
(survives a restart, unlike the in-memory limiter); while locked even the right
password is refused; the lock ends by itself, or an admin unlocks it; a good
sign-in restarts the count.
"""
import os
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TMP = Path(tempfile.mkdtemp(prefix="lockout_"))
os.chdir(TMP)
sys.path.insert(0, str(REPO))
os.environ["TC_ENV"] = "development"
os.environ.pop("DATABASE_URL", None)
os.environ["TC_HEALTH_TIMEOUT"] = "1"
os.environ["TC_AUTO_TICKET_ENABLED"] = "false"
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import config                                               # noqa: E402
config.Config.DB_PATH = TMP / "platform.db"

from werkzeug.security import generate_password_hash        # noqa: E402

from app import create_app                                  # noqa: E402
from app.db import get_db, utcnow                           # noqa: E402
from app.routes import auth as A                            # noqa: E402
from app.accounts import services as svc                    # noqa: E402

app = create_app()
app.testing = True
PASS, FAIL = [], []
PW = "Right-Passw0rd!x9"


def ok(label, cond, extra=""):
    PASS.append(bool(cond))
    if not cond:
        FAIL.append(label + ((" | " + str(extra)) if extra else ""))
    print(("  PASS  " if cond else "  FAIL  ") + label + ((" | " + str(extra)) if extra else ""))


def user_row(name):
    conn = get_db()
    try:
        return conn.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone()
    finally:
        conn.close()


def attempt(name, pw):
    """One sign-in POST; returns (signed_in, flashed keys)."""
    c = app.test_client()
    with c.session_transaction() as s:
        s["_csrf_token"] = "tok"
    r = c.post("/login", data={"username": name, "password": pw, "_csrf": "tok"})
    keys = ("invalid_credentials", "acc.login.locked_tries", "too_many_attempts")
    with c.session_transaction() as s:   # the login page renders (and so consumes) its flashes
        return "uid" in s, [k for k in keys if ('msg:"%s"' % k).encode() in r.data]


def main():
    with app.app_context():
        conn = get_db()
        conn.execute("INSERT INTO users (username, password_hash, full_name, role, lang_pref, created_at) "
                     "VALUES (?,?,?,?,?,?)", ("lockme", generate_password_hash(PW), "Lock Test", "viewer", "en",
                                              utcnow()))
        conn.commit()
        conn.close()

        print("--- 1. wrong passwords up to the limit -----------------------------")
        for i in range(svc.LOCK_AFTER - 1):
            A._fails.clear()
            ins, fl = attempt("lockme", "wrong-%d" % i)
            ok("wrong password #%d -> invalid credentials, not locked" % (i + 1),
               not ins and fl == ["invalid_credentials"] and not svc.is_login_locked(user_row("lockme")), fl)
        ok("the count is kept in the DB", user_row("lockme")["failed_login_count"] == svc.LOCK_AFTER - 1,
           user_row("lockme")["failed_login_count"])
        A._fails.clear()
        ins, fl = attempt("lockme", "wrong-last")
        u = user_row("lockme")
        ok("wrong password #%d locks the account and says so" % svc.LOCK_AFTER,
           not ins and fl == ["acc.login.locked_tries"] and svc.is_login_locked(u), (fl, u["locked_until"]))
        ok("the lock restarts the count", u["failed_login_count"] == 0, u["failed_login_count"])

        print("--- 2. while locked -------------------------------------------------")
        A._fails.clear()   # prove the DB lock alone holds (a restart empties the in-memory one)
        ins, fl = attempt("lockme", PW)
        ok("the right password is refused while locked", not ins and fl == ["acc.login.locked_tries"], fl)
        A._fails.clear()
        ins, fl = attempt("lockme", "another-guess")
        ok("a guess while locked gets the same answer and does not extend the count",
           not ins and fl == ["acc.login.locked_tries"] and user_row("lockme")["failed_login_count"] == 0, fl)

        print("--- 3. the lock ends --------------------------------------------------")
        conn = get_db()
        conn.execute("UPDATE users SET locked_until='2000-01-01 00:00:00' WHERE username='lockme'")
        conn.commit()
        conn.close()
        A._fails.clear()
        ins, fl = attempt("lockme", PW)
        ok("after the lock time the right password signs in", ins, fl)
        u = user_row("lockme")
        ok("a good sign-in clears the lock and the count", not u["locked_until"] and u["failed_login_count"] == 0,
           (u["locked_until"], u["failed_login_count"]))

        print("--- 4. a good sign-in restarts the count -----------------------------")
        for i in range(svc.LOCK_AFTER - 1):
            A._fails.clear()
            attempt("lockme", "typo-%d" % i)
        A._fails.clear()
        attempt("lockme", PW)
        for i in range(svc.LOCK_AFTER - 1):
            A._fails.clear()
            attempt("lockme", "typo2-%d" % i)
        ok("mistakes split by a good sign-in never lock", not svc.is_login_locked(user_row("lockme")),
           user_row("lockme")["locked_until"])

        print("--- 5. admin unlock + unknown users ----------------------------------")
        A._fails.clear()
        attempt("lockme", "final-typo")
        ok("...the next mistake locks it", svc.is_login_locked(user_row("lockme")))
        okk, err = svc.unlock({"id": 0, "username": "test-admin"}, user_row("lockme")["id"])
        A._fails.clear()
        ins, fl = attempt("lockme", PW)
        ok("an admin unlock lets the right password in at once", okk and ins, (okk, err, fl))
        for i in range(svc.LOCK_AFTER + 1):
            A._fails.clear()
            ins, fl = attempt("nobody-here", "x")
        ok("an unknown username only ever gets invalid credentials", not ins and fl == ["invalid_credentials"], fl)
        A._fails.clear()
        for i in range(A.MAX_FAILS):
            attempt("lockme", "burst-%d" % i)
        ins, fl = attempt("lockme", PW)
        ok("the in-memory limiter also stops after %d tries from one place" % A.MAX_FAILS,
           not ins and fl and fl[-1] in ("too_many_attempts", "acc.login.locked_tries"), fl)

    print("\n%d/%d passed" % (sum(PASS), len(PASS)))
    if FAIL:
        print("FAILED:\n  " + "\n  ".join(FAIL))
        sys.exit(1)


if __name__ == "__main__":
    main()
