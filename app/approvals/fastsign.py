# -*- coding: utf-8 -*-
"""
TC Platform — fast-signature ("rubber stamp") report, for management only.

THE QUESTION. "Someone signs large requests in seconds without opening the
details." Nothing in the ladder could answer it: pr_steps.acted_at says WHEN a
rung was signed, but nothing said when the signer first LOOKED at the request.

WHAT IS RECORDED (pr_step_views, one row per signer per rung per round):
  * first_open — the first time the person opened the request page while a rung
    they may sign was pending (current or queued). Written once (a plain INSERT
    OR IGNORE, no read first), never moved. When a rung is put back to pending
    (send-back, withdrawn signatures, reopened request) services drops its rows,
    so the re-signature is timed from the re-open, not from round one.
  * files_at   — the first time they opened one of the request's attachments or
    quotation files (the two existing download routes stamp it).
The person sees nothing different, is never notified, and nothing here is on
/my-work: the owner asked for a management report, not an alert.

HOW A SIGNATURE IS JUDGED (at report time, from those immutable timestamps):
  * seconds = pr_steps.acted_at - first_open of THAT rung by THAT signer;
  * "not opened" — tracking was running, but the signer never opened the page
    for that rung (bulk signing from a list does exactly this). Counted as fast:
    it is the clearest form of the behaviour the report exists for;
  * "not tracked" — the rung went live before tracking existed (its activation
    is earlier than the first view ever recorded), so a reading may have
    happened that nobody could see. Never counted as fast. That cut-off is
    deliberately conservative: it only ever moves a signature towards "not
    tracked", never towards "fast".
Only signatures on requests of fastsign_min_value EGP or more (gross, the
egp_commitment() figure the ladder routes on) are considered, and "fast" means
under fastsign_max_seconds. Both are Workflow & Governance knobs.
"""
import logging
import statistics
from datetime import datetime, timedelta, timezone

from app.db import get_db
from app.approvals import constants as C
from app.approvals import services as svc
from app.services import reports
from app.timefmt import local

log = logging.getLogger("tc.procurement.fastsign")

TOP_STAGES = ("ceo", "bod")      # the owner may want these left out of the report
DEFAULT_DAYS = 90
LIST_MAX = 300                   # rows on screen; the CSV carries all of them

DDL = """
CREATE TABLE IF NOT EXISTS pr_step_views (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    step_id INTEGER NOT NULL,
    pr_id INTEGER NOT NULL,
    username TEXT NOT NULL,
    first_open TEXT,
    files_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_pr_step_views ON pr_step_views(step_id, username);
CREATE INDEX IF NOT EXISTS ix_pr_step_views_pr ON pr_step_views(pr_id);
"""


def ensure_schema(conn):
    try:
        conn.executescript(DDL)
        conn.commit()
    except Exception:                                        # noqa: BLE001
        conn.rollback()


def _ts(s):
    try:
        return datetime.strptime(str(s)[:19], "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------
# recording (best-effort: never costs the reader the page or the file)
# --------------------------------------------------------------------------
def record_open(username, pr_id, step_ids):
    step_ids = [int(s) for s in dict.fromkeys(step_ids or ()) if s]
    if not username or not step_ids:
        return
    now = svc._now()
    conn = get_db()
    try:
        # one statement, one round trip: the unique index keeps the first open
        conn.execute(
            "INSERT OR IGNORE INTO pr_step_views (step_id, pr_id, username, first_open) "
            "VALUES " + ",".join(["(?,?,?,?)"] * len(step_ids)),
            tuple(v for sid in step_ids for v in (sid, int(pr_id), username, now)))
        conn.commit()
    except Exception:                                        # noqa: BLE001
        conn.rollback()
        log.warning("step view not recorded", exc_info=True)
    finally:
        conn.close()


def record_files(username, pr_id):
    """The reader opened one of the request's files: stamp their open rungs."""
    if not username or not pr_id:
        return
    conn = get_db()
    try:
        conn.execute("UPDATE pr_step_views SET files_at=? WHERE pr_id=? AND username=? "
                     "AND files_at IS NULL", (svc._now(), int(pr_id), username))
        conn.commit()
    except Exception:                                        # noqa: BLE001
        conn.rollback()
        log.warning("file view not recorded", exc_info=True)
    finally:
        conn.close()


# --------------------------------------------------------------------------
# the report
# --------------------------------------------------------------------------
_SQL = """
SELECT s.id AS step_id, s.seq AS seq, s.stage AS stage,
       s.approver_user AS signer, s.approver_name AS signer_name,
       s.acted_at AS acted_at, s.activated_at AS activated_at, s.created_at AS step_created,
       p.id AS pr_id, p.pr_no AS pr_no, p.title AS title, p.currency AS currency,
       p.total AS total, p.tax_rate AS tax_rate, p.fx_rate AS fx_rate,
       v.first_open AS first_open, v.files_at AS files_at
FROM pr_steps s
JOIN pr_requests p ON p.id = s.pr_id
LEFT JOIN pr_step_views v ON v.step_id = s.id AND v.username = s.approver_user
WHERE s.status = 'approved' AND s.approver_user IS NOT NULL AND s.acted_at IS NOT NULL
  AND s.acted_at >= ? AND s.acted_at < ?
"""


def _day(s, fallback):
    try:
        return datetime.strptime(str(s or "").strip(), "%Y-%m-%d").date()
    except ValueError:
        return fallback


def _judge(r, since, max_secs):
    """Fill state / secs / fast / files_seen on one signature row."""
    went_live = _ts(r.get("activated_at") or r.get("step_created"))
    acted = _ts(r["acted_at"])
    r["secs"] = None
    if since is None or went_live is None or went_live < since:
        r["state"], r["fast"] = "untracked", False
    elif not r.get("first_open"):
        r["state"], r["fast"] = "not_opened", True
    else:
        opened = _ts(r["first_open"])
        r["secs"] = max(0, int((acted - opened).total_seconds())) if (acted and opened) else None
        r["state"] = "tracked"
        r["fast"] = r["secs"] is not None and r["secs"] < max_secs
    files = _ts(r.get("files_at"))
    r["files_seen"] = bool(files and acted and files <= acted)
    # Only files that existed when they signed: quotations land at pricing,
    # after the demand rungs, and must not count against those signers.
    first_file = _ts(r.get("first_file"))
    r["has_files"] = bool(first_file and acted and first_file <= acted)
    return r


def _first_file_by_pr(conn, pr_ids):
    """{pr_id: earliest created_at} over the request's attachments and quote files.
    Line photos are left out: they show as thumbnails, and only a money viewer could
    open them through download_attachment to clear the flag."""
    out, ids = {}, sorted(set(pr_ids))
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        ph = ",".join("?" * len(chunk))
        for sql in ("SELECT pr_id, MIN(created_at) AS m FROM pr_attachments "
                    "WHERE pr_id IN (%s) AND COALESCE(item_photo, 0)=0 GROUP BY pr_id",
                    "SELECT pr_id, MIN(created_at) AS m FROM pr_quotes WHERE pr_id IN (%s) "
                    "AND content_b64 IS NOT NULL AND content_b64 <> '' GROUP BY pr_id"):
            for row in conn.execute(sql % ph, tuple(chunk)).fetchall():
                if row["m"] and (row["pr_id"] not in out or row["m"] < out[row["pr_id"]]):
                    out[row["pr_id"]] = row["m"]
    return out


def report(args=None, lang="en"):
    """Everything the page and the CSV need. `args` is request.args-like."""
    args = args or {}
    today = datetime.now(timezone.utc).date()
    d_to = _day(args.get("to"), today)
    d_from = _day(args.get("from"), d_to - timedelta(days=DEFAULT_DAYS))
    if d_from > d_to:
        d_from, d_to = d_to, d_from
    stage = (args.get("stage") or "").strip()
    signer = (args.get("signer") or "").strip()
    top_out = (args.get("top") or "") == "exclude"

    conn = get_db()
    try:
        min_value = float(svc.num_setting(conn, "fastsign_min_value"))
        max_secs = int(svc.num_setting(conn, "fastsign_max_seconds"))
        first = conn.execute("SELECT MIN(first_open) AS m FROM pr_step_views").fetchone()
        since = _ts(first["m"]) if first else None
        rows = [dict(r) for r in conn.execute(
            _SQL, (d_from.isoformat(), (d_to + timedelta(days=1)).isoformat())).fetchall()]
        rows = [r for r in rows if svc.egp_commitment(r) >= min_value]
        first_file = _first_file_by_pr(conn, [r["pr_id"] for r in rows])
    finally:
        conn.close()

    labels = svc.labels(lang if lang in ("en", "ar", "tr") else "en")["stage"]
    for r in rows:
        r["first_file"] = first_file.get(r["pr_id"])
        _judge(r, since, max_secs)
        r["value_egp"] = svc.egp_commitment(r)
        r["stage_label"] = labels.get(r["stage"], svc.stage_label(r["stage"]))

    # Signer options from everything in range, so picking one never hides the rest.
    signers = sorted({(r["signer"], r["signer_name"] or r["signer"]) for r in rows},
                     key=lambda s: s[1].lower())
    if top_out:
        rows = [r for r in rows if r["stage"] not in TOP_STAGES]
    if stage:
        rows = [r for r in rows if r["stage"] == stage]

    people = {}
    for r in rows:
        p = people.setdefault(r["signer"], {"signer": r["signer"], "name": r["signer_name"] or r["signer"],
                                            "n": 0, "fast": 0, "untracked": 0, "secs": []})
        if r["state"] == "untracked":
            p["untracked"] += 1
            continue
        p["n"] += 1
        p["fast"] += 1 if r["fast"] else 0
        if r["secs"] is not None:
            p["secs"].append(r["secs"])
    summary = []
    for p in people.values():
        if not p["fast"]:
            continue
        p["median"] = int(statistics.median(p["secs"])) if p["secs"] else None
        p["share"] = round(100.0 * p["fast"] / p["n"]) if p["n"] else 0
        summary.append(p)
    summary.sort(key=lambda p: (-p["fast"], -p["share"], p["name"].lower()))

    if signer:
        listing = [r for r in rows if r["signer"] == signer]
    else:
        listing = [r for r in rows if r["fast"]]
    listing.sort(key=lambda r: r["acted_at"], reverse=True)   # newest first...
    listing.sort(key=lambda r: not r["fast"])                  # ...fast ones on top (stable)

    order = {s: i for i, s in enumerate(C.LADDER_RANK)}
    from app.approvals import guide as G
    return {
        "from": d_from.isoformat(), "to": d_to.isoformat(), "stage": stage,
        "signer": signer, "top": "exclude" if top_out else "",
        "signer_name": dict(signers).get(signer, signer),
        "signers": [{"key": k, "name": n} for k, n in signers],
        "stages": [{"key": s, "label": labels.get(s, svc.stage_label(s))}
                   for s in sorted({r["stage"] for r in rows} | ({stage} if stage else set()),
                                   key=lambda s: order.get(s, len(order)))],
        "min_value": min_value, "max_secs": max_secs,
        "since": since.strftime("%Y-%m-%d") if since else None,
        "summary": summary, "rows": listing, "shown": listing[:LIST_MAX],
        "n_fast": sum(1 for r in rows if r["fast"]),
        "n_tracked": sum(1 for r in rows if r["state"] != "untracked"),
        "n_untracked": sum(1 for r in rows if r["state"] == "untracked"),
        "rule": G.t(lang, "fastsign.rule").format(
            secs=max_secs, value="{:,.0f}".format(min_value)),
    }


CSV_HEADERS = ["PR number", "Title", "Stage", "Signer", "Signed at",
               "Value (EGP)", "Seconds from first open", "State", "Fast",
               "Has files", "Opened files before signing"]


def csv_rows(v):
    cell = reports._cell                       # requester-typed text: no formulas in Excel
    return [[r["pr_no"], cell(r["title"] or ""), svc.stage_label(r["stage"]),
             cell(r["signer_name"] or r["signer"]),
             local(r["acted_at"]), "%.2f" % r["value_egp"],
             "" if r["secs"] is None else r["secs"], r["state"],
             "yes" if r["fast"] else "no", "yes" if r["has_files"] else "no",
             ("yes" if r["files_seen"] else "no") if r["has_files"] else ""]
            for r in v["rows"]]
