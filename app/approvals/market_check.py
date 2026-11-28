# -*- coding: utf-8 -*-
"""
Silent market-price check (owner request 2026-11-28).

When Purchasing prices a request, every priced line (first MAX_LINES) is
searched online in the background, through the same garamento.price_search the
"Compare prices online" dialog uses. Nobody presses a button and nobody waits:
pricing only writes queue rows; a worker thread works them off.

When the request reaches a Finance-family rung (Financial Director, Financial
Control, CFO) and a line has a store offer cheaper than the request's own
like-for-like unit price (after discounts, VAT included — what the dialog
compares against) by at least the 'market_check_cheaper_pct' setting, the
request page shows it to every reader with a money view, prominently to the
signer whose turn it is, and that signer gets ONE bell + email per rung.
CEO / Board are never told (C.NO_REMINDER_STAGES). Nothing is ever blocked.

Queue: pr_market_checks rows (queued -> running -> done | error | offline).
One runner across workers and processes: proc_job_leases holds a DB lease;
process_queue(limit) is safe to call from anywhere (a scheduler too).
"""
import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from app.db import get_db
from app.approvals import constants as C

FIN_STAGES = ("finance", "control", "cfo")   # the Finance family; CEO / BOD never
MAX_LINES = 15           # lines searched per request (cost)
FRESH_HOURS = 24         # an identical check younger than this is not repeated
ERROR_RETRY_MIN = 30     # ...but a failed one (rate limit, timeout) is retried after this
WORKERS = 2              # searches at once, across the whole deployment (one lease holder)
LEASE_S = 600            # a runner that died frees the queue after this
MAX_ATTEMPTS = 3         # a row that keeps dying with its runner ends as 'error'
# An "offer" more than this far under the request is nearly always another item
# (a spare part for the machine, a single piece of a carton): never alerted on.
IMPLAUSIBLE_PCT = 80
MAX_OFFERS = 12
_GOOD = ("confirmed", "price_changed")
AUTO_KICK = [True]       # tests switch the background thread off and call process_queue()
_LEASE = "market_check"

DDL = """
CREATE TABLE IF NOT EXISTS pr_market_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pr_id INTEGER NOT NULL,
    line_id INTEGER NOT NULL,
    query TEXT,
    ref_unit_price REAL,            -- the request's unit price, net + VAT, when queued
    currency TEXT,
    status TEXT DEFAULT 'queued',   -- queued | running | done | error | offline
    attempts INTEGER DEFAULT 0,
    result TEXT,                    -- JSON: offers trimmed, stats
    best_price REAL, best_url TEXT, best_store TEXT,
    best_confirmed INTEGER DEFAULT 0,
    diff_pct REAL,                  -- best offer vs ref_unit_price, % (negative = cheaper)
    error TEXT,
    created_at TEXT, started_at TEXT, done_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_pr_market_checks_line ON pr_market_checks(line_id);
CREATE INDEX IF NOT EXISTS ix_pr_market_checks_pr ON pr_market_checks(pr_id);
CREATE INDEX IF NOT EXISTS ix_pr_market_checks_st ON pr_market_checks(status);
CREATE TABLE IF NOT EXISTS pr_market_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pr_id INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    stage TEXT NOT NULL,
    created_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_pr_market_alerts ON pr_market_alerts(pr_id, seq, stage);
CREATE TABLE IF NOT EXISTS proc_job_leases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,   -- app/db.py appends RETURNING id on PostgreSQL
    name TEXT UNIQUE NOT NULL,
    holder TEXT,
    expires_at TEXT
);
"""


def ensure_schema(conn):
    """Additive and idempotent (SQLite and PostgreSQL)."""
    try:
        conn.executescript(DDL)
        conn.commit()
    except Exception:                                        # noqa: BLE001
        conn.rollback()


def _ts(dt=None):
    return (dt or datetime.now(timezone.utc)).strftime("%Y-%m-%d %H:%M:%S")


def _svc():
    from app.approvals import services
    return services


# --------------------------------------------------------------------------
# What a line is searched for, and what it costs per unit (like for like)
# --------------------------------------------------------------------------
_COUNT_UNITS = {"pcs", "pc", "piece", "pieces", "ea", "each", "unit", "units", "no", "nos"}


def unit_cost(it, vat):
    """What one unit of the line really costs, quoted the way a store quotes it:
    after the line's and the request's discounts (net_price, else est_cost / qty)
    and with VAT. None while the line is not priced."""
    if float(it.get("unit_price") or 0) <= 0:
        return None
    net, qty, est = it.get("net_price"), float(it.get("qty") or 0), float(it.get("est_cost") or 0)
    if net is None:
        net = est / qty if qty > 0 and est > 0 else it["unit_price"]
    net = float(net or 0)
    return round(net * (1 + vat / 100.0), 2) if net > 0 else None


def line_query(it):
    """The search text for a line, built from what the request already says:
    item + description (when it adds something) + a unit that means something."""
    name = (it.get("item") or "").strip()
    desc = (it.get("description") or "").strip()
    unit = (it.get("unit") or "").strip()
    parts = [name] + ([desc] if desc and desc != name else [])
    if unit and unit.lower().rstrip(".") not in _COUNT_UNITS:
        parts.append(unit)
    from app.services.garamento import clean_query
    return clean_query(" ".join(parts)) or name[:120]


def _vat(pr):
    try:
        return max(float(pr["tax_rate"] or 0), 0.0)
    except (TypeError, ValueError, KeyError, IndexError):
        return 0.0


def _items(conn, pr_id):
    return [dict(r) for r in conn.execute(
        "SELECT id, seq, item, description, unit, qty, unit_price, net_price, est_cost "
        "FROM pr_items WHERE pr_id=? ORDER BY seq, id", (pr_id,)).fetchall()]


def _online():
    from config import Config
    from app.services import garamento as gm
    return gm.is_enabled() or bool(getattr(Config, "SERPAPI_API_KEY", ""))


_KEYS = ("market_check_enabled", "market_check_cheaper_pct")


def _settings(conn):
    """Both knobs in one round trip: {key: stored value}."""
    try:
        return {r["key"]: r["value"] for r in conn.execute(
            "SELECT key, value FROM proc_settings WHERE key IN (?,?)", _KEYS).fetchall()}
    except Exception:                                        # noqa: BLE001
        return {}


def enabled(conn, rows=None):
    return bool(_svc().bool_setting(conn, "market_check_enabled",
                                    rows=_settings(conn) if rows is None else rows))


def threshold(conn, rows=None):
    return float(_svc().num_setting(conn, "market_check_cheaper_pct",
                                    rows=_settings(conn) if rows is None else rows))


def _checks(conn, pr_id):
    return [dict(r) for r in conn.execute(
        "SELECT * FROM pr_market_checks WHERE pr_id=? ORDER BY id", (pr_id,)).fetchall()]


# --------------------------------------------------------------------------
# Enqueue
# --------------------------------------------------------------------------
def _enqueue(conn, pr, items, checks, backfill=False):
    """Queue a background check for each priced line of the request (first
    MAX_LINES). A line is skipped when its latest check is for the same search
    text and the same unit price and is younger than FRESH_HOURS, or still
    waiting; backfill=True (the request-page safety net) never repeats a
    finished one. A waiting row whose line price moved is updated in place.
    Writes without committing; returns (how many will run, rows written)."""
    if pr["status"] not in ("draft", "pending") or (pr["pricing_status"] or "priced") != "priced":
        return 0, 0
    if backfill and pr["status"] != "pending":
        return 0, 0
    cur = (pr["currency"] or "EGP").upper()
    # shortcut: the search reads Egyptian stores in EGP, so another currency has
    # nothing like-for-like to compare; upgrade with a per-currency market.
    if cur != "EGP":
        return 0, 0
    # No search engine configured: recorded 'offline' quietly, nothing runs.
    status = "queued" if _online() else "offline"
    vat, now = _vat(pr), datetime.now(timezone.utc)
    cutoff = _ts(now - timedelta(hours=FRESH_HOURS))
    err_cut = _ts(now - timedelta(minutes=ERROR_RETRY_MIN))
    last_of = {c["line_id"]: c for c in checks}          # ordered by id: the latest wins
    n = wrote = 0
    priced = [(it, unit_cost(it, vat)) for it in items]
    for it, ref in [x for x in priced if x[1]][:MAX_LINES]:
        q, last = line_query(it), last_of.get(it["id"])
        same = bool(last) and last["query"] == q and             abs(float(last["ref_unit_price"] or 0) - ref) < 0.005
        if last and last["status"] == "queued":
            if not same:
                conn.execute("UPDATE pr_market_checks SET query=?, ref_unit_price=? "
                             "WHERE id=? AND status='queued'", (q, ref, last["id"]))
                wrote += 1
            continue
        # A finished check stays good for FRESH_HOURS; a failed one is retried
        # after ERROR_RETRY_MIN; an offline one as soon as search is configured.
        st = last["status"] if last else ""
        fresh = bool(last) and (last["created_at"] or "") >= (err_cut if st == "error" else cutoff) \
            and not (st == "offline" and status == "queued")
        if same and (st == "running" or fresh or (backfill and st == "done")):
            continue
        conn.execute(
            "INSERT INTO pr_market_checks (pr_id, line_id, query, ref_unit_price, "
            "currency, status, attempts, created_at) VALUES (?,?,?,?,?,?,0,?)",
            (pr["id"], it["id"], q, ref, cur, status, _ts(now)))
        n += status == "queued"
        wrote += 1
    if n:
        _svc().audit(conn, pr["id"], "system", "market_check",
                     "Market price check queued in the background for %d line(s)" % n)
    return n, wrote


def enqueue_pr(pr_id, backfill=False, kick_now=True):
    """_enqueue on its own connection, committed, then the worker is kicked.
    Never raises; returns how many were queued."""
    n = 0
    try:
        conn = get_db()
        try:
            pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
            if pr and enabled(conn):
                n = _enqueue(conn, pr, _items(conn, pr_id), _checks(conn, pr_id), backfill)[0]
                conn.commit()
        except Exception:                                    # noqa: BLE001
            conn.rollback()
            n = 0
        finally:
            conn.close()
    except Exception:                                        # noqa: BLE001
        return 0
    if n and kick_now:
        kick()
    return n


# --------------------------------------------------------------------------
# Worker
# --------------------------------------------------------------------------
def _acquire(conn, me):
    now = datetime.now(timezone.utc)
    conn.execute("INSERT OR IGNORE INTO proc_job_leases (name, holder, expires_at) "
                 "VALUES (?, '', '')", (_LEASE,))
    cur = conn.execute(
        "UPDATE proc_job_leases SET holder=?, expires_at=? WHERE name=? AND "
        "(holder='' OR holder IS NULL OR holder=? OR expires_at<?)",
        (me, _ts(now + timedelta(seconds=LEASE_S)), _LEASE, me, _ts(now)))
    conn.commit()
    return (cur.rowcount or 0) > 0


def _release(conn, me):
    conn.execute("UPDATE proc_job_leases SET holder='', expires_at='' "
                 "WHERE name=? AND holder=?", (_LEASE, me))
    conn.commit()


def _trim(offers):
    out = []
    for o in (offers or [])[:MAX_OFFERS]:
        out.append({k: o.get(k) for k in ("store", "title", "price", "currency", "url", "status",
                                          "pack", "in_stock", "claimed_price", "lowest",
                                          "verified")})
    return out


def pick(offers, currency, ref):
    """(offer, diff_pct) to read the request against, or (None, None).
    Same currency, in stock, not implausibly cheap; the cheapest CONFIRMED one
    when the stores confirmed any, else the cheapest one found."""
    if not ref or ref <= 0:
        return None, None
    pool = [o for o in offers or []
            if (o.get("currency") or "").upper() == currency and float(o.get("price") or 0) > 0
            and o.get("in_stock") is not False
            and float(o["price"]) >= ref * (1 - IMPLAUSIBLE_PCT / 100.0)]
    if not pool:
        return None, None
    good = [o for o in pool if o.get("status") in _GOOD]
    best = min(good or pool, key=lambda o: float(o["price"]))
    return best, round((float(best["price"]) - ref) / ref * 100.0, 1)


def _search(row):
    from app.services import garamento as gm
    try:
        return gm.price_search(row["query"] or "", lang="en", currency=row["currency"] or "EGP")
    except Exception:                                        # noqa: BLE001
        return {"ok": False, "error": "exception"}


def _store(conn, row, res, limit_pct):
    """Write one finished search. Returns True when it found a cheaper offer."""
    now = _ts()
    if not (res or {}).get("ok"):
        status = "offline" if (res or {}).get("offline") else "error"
        conn.execute("UPDATE pr_market_checks SET status=?, error=?, done_at=? WHERE id=?",
                     (status, str((res or {}).get("error") or "")[:60], now, row["id"]))
        return False
    offers = _trim(res.get("offers"))
    cur = row["currency"] or "EGP"
    best, diff = pick(offers, cur, float(row["ref_unit_price"] or 0))
    result = {"query": res.get("query") or row["query"], "currency": cur, "offers": offers,
              "stats": res.get("stats") or {}, "summary": str(res.get("summary") or "")[:300]}
    conn.execute(
        "UPDATE pr_market_checks SET status='done', result=?, best_price=?, best_url=?, "
        "best_store=?, best_confirmed=?, diff_pct=?, error=NULL, done_at=? WHERE id=?",
        (json.dumps(result, ensure_ascii=False),
         best["price"] if best else None, (best or {}).get("url"), (best or {}).get("store"),
         1 if best and best.get("status") in _GOOD else 0, diff, now, row["id"]))
    if best and diff is not None and diff <= -limit_pct:
        item = conn.execute("SELECT item FROM pr_items WHERE id=?", (row["line_id"],)).fetchone()
        _svc().audit(conn, row["pr_id"], "system", "market_check",
                     "%s: online %s %s at %s (%s%% vs the request's %s, %s)" % (
                         (item["item"] if item else "line %s" % row["line_id"])[:80],
                         "{:,.2f}".format(float(best["price"])), cur,
                         (best.get("store") or "")[:60], "{:g}".format(diff),
                         "{:,.2f}".format(float(row["ref_unit_price"] or 0)),
                         "confirmed on the store page" if best.get("status") in _GOOD
                         else "not confirmed"))
        return True
    return False


def process_queue(limit=10):
    """Work off up to `limit` queued checks, WORKERS at a time, while holding
    the DB lease. Returns how many were processed (0 when another runner holds
    the lease or nothing waits). Never raises."""
    me = uuid.uuid4().hex
    done = 0
    try:
        conn = get_db()
    except Exception:                                        # noqa: BLE001
        return 0
    try:
        # the common case, nothing waiting: one cheap read, no lease writes
        if not conn.execute("SELECT id FROM pr_market_checks WHERE status IN "
                            "('queued','running') LIMIT 1").fetchone():
            return 0
        if not _acquire(conn, me):
            return 0
        try:
            # Holding the lease, a 'running' row can only be a dead runner's.
            conn.execute("UPDATE pr_market_checks SET status='error', error='died', done_at=? "
                         "WHERE status='running' AND attempts>=?", (_ts(), MAX_ATTEMPTS))
            conn.execute("UPDATE pr_market_checks SET status='queued' WHERE status='running'")
            conn.commit()
            limit_pct = threshold(conn)
            while done < limit:
                rows = [dict(r) for r in conn.execute(
                    "SELECT * FROM pr_market_checks WHERE status='queued' ORDER BY id LIMIT ?",
                    (min(WORKERS, limit - done),)).fetchall()]
                if not rows:
                    break
                for r in rows:
                    conn.execute("UPDATE pr_market_checks SET status='running', "
                                 "attempts=COALESCE(attempts,0)+1, started_at=? WHERE id=?",
                                 (_ts(), r["id"]))
                conn.commit()
                with ThreadPoolExecutor(max_workers=WORKERS) as pool:
                    results = list(pool.map(_search, rows))
                prs = set()
                for r, res in zip(rows, results):
                    try:
                        _store(conn, r, res, limit_pct)
                        prs.add(r["pr_id"])
                        conn.commit()
                    except Exception:                        # noqa: BLE001
                        conn.rollback()
                for pid in prs:
                    try:
                        maybe_alert(conn, pid)
                        conn.commit()
                    except Exception:                        # noqa: BLE001
                        conn.rollback()
                done += len(rows)
                _acquire(conn, me)                            # renew
        finally:
            try:
                _release(conn, me)
            except Exception:                                # noqa: BLE001
                conn.rollback()
    except Exception:                                        # noqa: BLE001
        try:
            conn.rollback()
        except Exception:                                    # noqa: BLE001
            pass
    finally:
        conn.close()
    return done


_KICK = threading.Lock()


def kick():
    """Drain the queue in a daemon thread (one per process at a time)."""
    if not AUTO_KICK[0] or not _KICK.acquire(blocking=False):
        return

    def run():
        try:
            while process_queue(limit=20):
                pass
        except Exception:                                    # noqa: BLE001
            pass
        finally:
            _KICK.release()
    try:
        threading.Thread(target=run, name="tc-market-check", daemon=True).start()
    except Exception:                                        # noqa: BLE001
        _KICK.release()


# --------------------------------------------------------------------------
# Reading the results: request page + Finance notice
# --------------------------------------------------------------------------
def _latest(checks):
    """{line_id: latest FINISHED check}, plus how many still wait."""
    by_line, waiting = {}, 0
    for r in checks:
        if r["status"] in ("queued", "running"):
            waiting += 1
        elif r["status"] == "done":
            by_line[r["line_id"]] = r
    return by_line, waiting


def alerts(conn, pr, items=None, limit_pct=None, checks=None):
    """(alerts, results, waiting) for this request, read against TODAY's unit
    prices and threshold. alerts: one per line whose latest finished check (for
    the line's current search text) has an offer >= limit_pct cheaper, biggest
    drop first. results: {line_id: stored result} for those lines."""
    pr = dict(pr)
    cur = (pr.get("currency") or "EGP").upper()
    items = items if items is not None else _items(conn, pr["id"])
    limit_pct = threshold(conn) if limit_pct is None else limit_pct
    by_line, waiting = _latest(_checks(conn, pr["id"]) if checks is None else checks)
    vat, out, results = _vat(pr), [], {}
    for it in items:
        chk = by_line.get(it["id"])
        if not chk or chk["query"] != line_query(it):
            continue
        ref = unit_cost(it, vat)
        try:
            res = json.loads(chk["result"] or "{}")
        except ValueError:
            continue
        best, diff = pick(res.get("offers"), cur, ref)
        if not best or diff is None or diff > -limit_pct:
            continue
        out.append({"line_id": it["id"], "item": it.get("item") or "", "ref": ref,
                    "currency": cur, "price": float(best["price"]),
                    "store": best.get("store") or "", "url": best.get("url") or "",
                    "title": best.get("title") or "",
                    "confirmed": best.get("status") in _GOOD, "diff_pct": diff,
                    "pct": abs(diff), "checked_at": chk["done_at"]})
        # for the compare dialog: the stored search, read as a saved result
        try:
            age = (datetime.now(timezone.utc) - datetime.strptime(
                chk["done_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)).total_seconds()
        except (TypeError, ValueError):
            age = 0
        results[it["id"]] = dict(res, ok=True, cached=True, age_s=max(int(age), 0), sources=[],
                                 ref={"unit_price": ref, "currency": cur, "vat": vat})
    out.sort(key=lambda a: a["diff_pct"])
    return out, results, waiting


def page_view(pr, items, actionable, show):
    """The request page's part: queues any priced line of a pending request whose
    current price was never checked (safety net for price changes made outside
    the pricing screen), then — only when `show` (the caller's _shows_commercial
    verdict for this reader) — what to display. Two queries when nothing to queue."""
    try:
        conn = get_db()
    except Exception:                                        # noqa: BLE001
        return None
    try:
        rows = _settings(conn)
        if not enabled(conn, rows):
            return None
        checks = _checks(conn, pr["id"])
        try:
            queued, wrote = _enqueue(conn, pr, items, checks, backfill=True)
            if wrote:
                conn.commit()
                checks = _checks(conn, pr["id"])
            if queued:
                kick()
        except Exception:                                    # noqa: BLE001
            conn.rollback()
        if not show:
            return None
        limit_pct = threshold(conn, rows)
        found, results, waiting = alerts(conn, pr, items, limit_pct, checks)
    except Exception:                                        # noqa: BLE001
        return None
    finally:
        conn.close()
    stage = (actionable or {}).get("stage")
    return {"alerts": found, "by_line": {a["line_id"]: a for a in found},
            "results": results, "waiting": waiting, "threshold": limit_pct,
            "prominent": bool(found) and stage in FIN_STAGES}


def on_rung(conn, pr, rows):
    """_prompt_rung hook: a Finance-family rung just became current."""
    if any((r["stage"] if hasattr(r, "keys") else r.get("stage")) in FIN_STAGES for r in rows):
        maybe_alert(conn, pr["id"])


def maybe_alert(conn, pr_id):
    """Bell + email to whose turn it is, once per request per Finance-family
    rung, when a line is >= the threshold cheaper online. Uses `conn` without
    committing (the caller does). Returns how many people were told."""
    pr = conn.execute("SELECT * FROM pr_requests WHERE id=?", (pr_id,)).fetchone()
    if not pr or pr["status"] != "pending" or not enabled(conn):
        return 0
    svc = _svc()
    # A Finance rung escalated to the CEO / Board (esc_role) is theirs: never told.
    rmap = svc.stage_roles_map(conn)
    top_roles = set(C.NO_REMINDER_STAGES).union(*(rmap.get(st) or () for st in C.NO_REMINDER_STAGES))
    steps = [s for s in conn.execute(
        "SELECT * FROM pr_steps WHERE pr_id=? AND seq=? AND status='pending'",
        (pr_id, pr["current_seq"])).fetchall()
        if s["stage"] in FIN_STAGES and s["stage"] not in C.NO_REMINDER_STAGES
        and not (svc._csv_set(s["esc_role"]) & top_roles)]
    if not steps:
        return 0
    found = alerts(conn, pr)[0]
    if not found:
        return 0
    told = 0
    link = svc._pr_link(pr_id)
    top = max(a["pct"] for a in found)
    for s in steps:
        cur = conn.execute("INSERT OR IGNORE INTO pr_market_alerts (pr_id, seq, stage, created_at) "
                           "VALUES (?,?,?,?)", (pr_id, s["seq"], s["stage"], _ts()))
        if not (cur.rowcount or 0) > 0:
            continue
        people = svc._step_notify(conn, pr, s)
        if people:
            svc.notify_users(conn, people, "warning", "Cheaper in the market: %s" % pr["pr_no"],
                             "%s: %d line(s) cheaper online by up to %s%%. Check the offers "
                             "before you sign." % (pr["pr_no"], len(found), _pct(top)),
                             link=link, email=False)
            svc._remind_email(conn, people, lambda lang, url, st=s["stage"]: email(
                lang, pr["pr_no"], pr["title"] or "", st, found, url), link=link)
            told += len(people)
        svc.audit(conn, pr_id, "system", "market_check",
                  "%s told (%s): %d line(s) cheaper online by up to %s%%" % (
                      svc.stage_label(s["stage"]), ", ".join(sorted(people)) or "nobody can sign",
                      len(found), _pct(top)))
    return told


def _pct(x):
    x = abs(float(x))
    return "{:.0f}".format(x) if x >= 1 else "{:g}".format(round(x, 1))


def email(lang, pr_no, title, stage, found, url):
    """(subject, html, text). Percentages and stores only: no amounts leave the
    platform by email."""
    from app.accounts.emails import _i
    from app.approvals import reminder_emails as RE
    st, who, n = RE.stage_name(stage, lang), "%s — %s" % (pr_no, title), len(found)
    top = _pct(max(a["pct"] for a in found))
    sentence = _i(lang,
        f"{who} is waiting for your {st} signature. An online search found {n} line(s) "
        f"cheaper than the request price, by up to {top}%.",
        f"{who} مستني توقيعك في مرحلة {st}. البحث أونلاين لقى {n} بند أرخص من سعر الطلب، "
        f"لحد {top}%.",
        f"{who}, {st} aşamasında imzanızı bekliyor. Çevrimiçi arama, talep fiyatından "
        f"%{top} kadar daha ucuz {n} kalem buldu.")
    sure = {"en": ("confirmed on the store page", "not confirmed"),
            "ar": ("السعر متأكد على صفحة المتجر", "مش متأكد"),
            "tr": ("mağaza sayfasında doğrulandı", "doğrulanmadı")}.get(lang) or \
        ("confirmed on the store page", "not confirmed")
    rows = "; ".join("%s −%s%% (%s, %s)" % (a["item"][:60], _pct(a["pct"]), a["store"][:40],
                                            sure[0] if a["confirmed"] else sure[1])
                     for a in found[:5])
    extra = rows + ". " + _i(lang, "Open the request to see each offer before you sign.",
                             "افتح الطلب وشوف كل عرض قبل ما توقّع.",
                             "İmzalamadan önce her teklifi görmek için talebi açın.")
    subject = _i(lang, f"Cheaper in the market: {pr_no} (up to {top}% less)",
                 f"أرخص في السوق: {pr_no} (لحد {top}% أقل)",
                 f"Piyasada daha ucuz: {pr_no} (%{top} kadar daha az)")
    heading = _i(lang, "Cheaper in the market", "أرخص في السوق", "Piyasada daha ucuz")
    return RE._build(lang, subject, heading, sentence, url, extra)
