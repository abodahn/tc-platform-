"""Request page Next button, server fallback (/procurement/pr/<id>/next).

Opened from the bell or an email there is no list to step through, so Next goes
to the next request waiting for this user's signature: the next OLDER one in
the queue (newest first), wrapping to the newest, never the request itself.

    python app/approvals/tests_pr_nav.py
"""
import os
import sys
import tempfile
from pathlib import Path

OK = [True]


def chk(label, cond, extra=""):
    OK[0] &= bool(cond)
    print(("  PASS  " if cond else "  FAIL  ") + label + ((" | " + str(extra)) if extra else ""))


def run():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    os.environ.setdefault("TC_ENV", "development")
    os.environ.pop("DATABASE_URL", None)
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="prnav_"), "p.db")
    from app import create_app
    from app.routes import approvals as R
    app = create_app()
    raw = R.pr_next
    while hasattr(raw, "__wrapped__"):          # past login / permission decorators
        raw = raw.__wrapped__
    queue = []
    R.svc.my_queue = lambda user: [{"id": i} for i in queue]
    R._u = lambda: {"username": "cfo"}

    def go(pr_id):
        with app.test_request_context():
            return raw(pr_id).headers["Location"]

    queue[:] = [90, 71, 40, 12]                  # id DESC, as list_prs returns it
    chk("in the queue -> the next older one", go(71).endswith("/pr/40"), go(71))
    chk("just signed (left the queue) -> the next older one", go(50).endswith("/pr/40"), go(50))
    chk("the oldest -> wraps to the newest", go(12).endswith("/pr/90"), go(12))
    queue[:] = [71]
    chk("only itself waiting -> back to the procurement home",
        not go(71).rstrip("/").endswith("/pr/71") and "/pr/" not in go(71), go(71))
    queue[:] = []
    chk("nothing waiting -> back to the procurement home", "/pr/" not in go(5), go(5))
    print("\n" + ("RESULT: ALL GREEN" if OK[0] else "RESULT: FAILURES ABOVE"))
    return OK[0]


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
