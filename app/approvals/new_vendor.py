"""Control D: a first order from a NEW supplier above a value needs an extra review.

Owner (IT lead): "first time dealing with a supplier and the amount is large ->
requires an extra review."

NEW: no OTHER request with that supplier is approved or later (approved, on
order, on the way, received, closed), counting the header vendor, per-line
vendors and issued purchase orders, matched on the normalised name or on the
vendor-master id. Rejected, cancelled, draft and pending requests are not
history; a closed order retired after its retention period still is.

LARGE: that supplier's share of the request's committed EGP value (VAT and FX
included, egp_commitment, the figure approvals route on) is at least the
'newvendor_review_egp' setting (Workflow & Governance, default 50,000 EGP).

WHO: the first finance-family rung (Financial Director / Financial Control /
CFO, whichever the ladder reaches first). Never the CEO or the Board. That
signer ticks a short checklist; act_on_step refuses the signature without it.
The answers are stored in pr_newvendor_reviews and written to the trail.

RESET: the review is bound to a fingerprint of the flagged suppliers (name +
the vendor-master identity and contact fields). A supplier change on the
request withdraws the finance signatures (_withdraw_signatures_on_changed_terms)
and the stale fingerprint asks for a new review; a vendor-master edit does the
same at the next finance rung still to sign.

NOT RETROACTIVE: a request whose finance rung was signed with no review on
record (before this shipped) is left alone.
"""
import hashlib
import json

from app.approvals import constants as C

FINANCE_STAGES = ("finance", "control", "cfo")
HISTORY_STATUSES = ("approved", "po_issued", "in_transit", "partially_received",
                    "received", "closed")
# (key, English label). Every one is required; the labels are newvendor.check_<key>.
CHECKS = (("registration", "Commercial registration and tax card checked"),
          ("contact", "Supplier contact verified (person, phone, address)"),
          ("price", "Price compared with at least one other quote or the market"))
NOTE_MAX = 500
# Vendor-master fields the review vouches for: an edit to one asks for it again.
_FP_FIELDS = ("name", "tax_id", "cr_no", "phone", "email", "bank_account_no")


def _key(name):
    """C.vendor_key plus collapsed inner whitespace ('Nile  Tex' == 'nile tex')."""
    return " ".join(C.vendor_key(name).split())


def _like(word):
    """A LIKE 'contains' pattern for `word`, its wildcards escaped (ESCAPE '!')."""
    return "%" + word.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"


def known_suppliers(conn, exclude_pr_id=None, keys=None, vids=None):
    """(name keys, vendor ids) with an approved-or-later order on another request.
    keys / vids: look only for these suppliers (one request's page); None = all.
    Retired rows (is_active=0) count: dispose_pr only retires closed orders."""
    ph = ",".join("?" * len(HISTORY_STATUSES))
    live = f"r.status IN ({ph}) AND r.id<>?"
    args = [*HISTORY_STATUSES, exclude_pr_id or 0]
    cols, extra = ("r.vendor", "i.vendor", "o.vendor"), [[], [], []]
    where = ["", "", ""]
    # SQL LOWER() folds only ASCII the way Python does on SQLite: a non-ASCII
    # first word ('İpek') scans everything rather than miss its history.
    if keys is not None and not all(k.split()[0].isascii() for k in keys if k):
        keys = None
    if keys is not None:
        # Prefilter on the first word; _key() below makes the exact match, so
        # 'Nile  Tex' history still matches 'Nile Tex'.
        likes = sorted({_like(k.split()[0]) for k in keys if k})
        vids = sorted({v for v in (vids or ()) if v is not None})
        if not likes and not vids:
            return set(), set()
        for n, col in enumerate(cols):
            conds = [f"LOWER({col}) LIKE ? ESCAPE '!'"] * len(likes)
            extra[n] = list(likes)
            if n == 0 and vids:
                conds.append("r.vendor_id IN (%s)" % ",".join("?" * len(vids)))
                extra[n] += vids
            where[n] = " AND (%s)" % " OR ".join(conds) if conds else " AND 1=0"
    names, ids = set(), set()
    # One round trip: the web and database tiers are far apart in production.
    for r in conn.execute(
            f"SELECT r.vendor AS v, r.vendor_id AS vid FROM pr_requests r WHERE {live}{where[0]} "
            f"UNION SELECT i.vendor, NULL FROM pr_items i JOIN pr_requests r ON r.id=i.pr_id "
            f"WHERE {live}{where[1]} "
            f"UNION SELECT o.vendor, NULL FROM pr_purchase_orders o JOIN pr_requests r ON r.id=o.pr_id "
            f"WHERE {live} AND COALESCE(o.status,'issued')<>'cancelled'{where[2]}",
            args + extra[0] + args + extra[1] + args + extra[2]).fetchall():
        names.add(_key(r["v"]))
        ids.add(r["vid"])
    names.discard("")
    ids.discard(None)
    return names, ids


def _masters(conn):
    return {_key(r["name"]): dict(r) for r in conn.execute("SELECT * FROM proc_vendors").fetchall()}


def assess(conn, pr, items=None, known=None, masters=None, threshold=None):
    """Every supplier on the request, which are new, and which need the review.

    {"suppliers": [{name, vendor_id, egp, new, flagged}], "new": [...],
     "flagged": [...], "threshold", "fingerprint"}"""
    from app.approvals import services as svc
    pr = dict(pr)
    if items is None:
        items = conn.execute("SELECT * FROM pr_items WHERE pr_id=? ORDER BY seq, id",
                             (pr["id"],)).fetchall()
    groups = {n: g for n, g in svc.po_groups(items, pr).items() if _key(n)}
    masters = masters if masters is not None else _masters(conn)
    if known is None:
        known = known_suppliers(conn, pr["id"], keys=[_key(n) for n in groups],
                                vids=[pr.get("vendor_id")] + [
                                    (masters.get(_key(n)) or {}).get("id") for n in groups])
    names, ids = known
    if threshold is None:
        threshold = float(svc.num_setting(conn, "newvendor_review_egp"))
    total = svc.egp_commitment(pr)

    def net(lines):
        return sum(float(l.get("qty") or 0) * float(l.get("unit_price") or 0) for l in lines)
    all_net = sum(net(g) for g in groups.values())
    out = []
    for name, lines in groups.items():
        k = _key(name)
        m = masters.get(k)
        vid = (m or {}).get("id") or (pr.get("vendor_id") if k == _key(pr.get("vendor")) else None)
        # A split request is reviewed per supplier: its share of the committed value.
        egp = total if len(groups) == 1 or all_net <= 0 else total * net(lines) / all_net
        new = k not in names and vid not in ids
        out.append({"name": name, "key": k, "vendor_id": vid, "egp": round(egp, 2),
                    "new": new, "flagged": new and egp >= threshold})
    flagged = [s for s in out if s["flagged"]]
    fp = hashlib.sha256(json.dumps(
        sorted([s["key"]] + [str((masters.get(s["key"]) or {}).get(f) or "") for f in _FP_FIELDS]
               for s in flagged)).encode("utf-8")).hexdigest() if flagged else ""
    return {"suppliers": out, "new": [s for s in out if s["new"]], "flagged": flagged,
            "threshold": threshold, "fingerprint": fp}


def reviews(conn, pr_id):
    return [dict(r) for r in conn.execute(
        "SELECT * FROM pr_newvendor_reviews WHERE pr_id=? ORDER BY id", (pr_id,)).fetchall()]


def _fin_steps_sql(n):
    return ("SELECT pr_id, stage, status FROM pr_steps WHERE stage IN (%s) AND pr_id IN (%s)"
            % (",".join("?" * len(FINANCE_STAGES)), ",".join("?" * n)))


def open_review(conn, pr, a=None, done=None, steps=None):
    """The assessment while this request still owes the review, else None.
    done: prefetched review fingerprints; steps: prefetched steps of this
    request (stage + status; only the finance rungs are read)."""
    if dict(pr).get("status") != "pending":
        return None
    a = a or assess(conn, pr)
    if not a["flagged"]:
        return None
    if done is None:
        done = {r["fingerprint"] for r in reviews(conn, pr["id"])}
    if a["fingerprint"] in done:
        return None
    if steps is None:
        steps = conn.execute(_fin_steps_sql(1), (*FINANCE_STAGES, pr["id"])).fetchall()
    fin = [s["status"] for s in steps if s["stage"] in FINANCE_STAGES]
    # No finance rung left to sign: nobody could give the review any more.
    if "pending" not in fin:
        return None
    # Not retroactive: a finance rung already signed with no review on record.
    if not done and "approved" in fin:
        return None
    return a


def required_at(conn, pr, step, a=None):
    """The assessment when signing `step` needs the review, else None."""
    if step["stage"] not in FINANCE_STAGES:
        return None
    return open_review(conn, pr, a)


def parse_answers(answers):
    """(ok, checks, note). Every check ticked; the note is optional and capped."""
    answers = answers or {}
    got = {str(c).strip() for c in (answers.get("checks") or [])}
    keys = [k for k, _ in CHECKS]
    note = " ".join(str(answers.get("note") or "").split())[:NOTE_MAX]
    return all(k in got for k in keys), keys, note


def record(conn, pr, step, a, uname, signer_name, note, now, ip=None):
    """Store the review and write it to the trail. Called inside act_on_step's
    transaction, after the signature row is written, so a refused or raced
    signature leaves no review behind."""
    from app.approvals import services as svc
    names = ", ".join(s["name"] for s in a["flagged"])
    conn.execute(
        "INSERT INTO pr_newvendor_reviews (pr_id, step_id, stage, suppliers, fingerprint, checks, "
        "note, reviewer, reviewer_name, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (pr["id"], step["id"], step["stage"], names, a["fingerprint"],
         json.dumps([k for k, _ in CHECKS]), note or None, uname, signer_name, now))
    value = "; ".join("%s %s EGP" % (s["name"], "{:,.2f}".format(s["egp"])) for s in a["flagged"])
    svc.audit(conn, pr["id"], uname, "newvendor_review",
              "First order from a new supplier (%s; review from %s EGP), reviewed at %s: %s%s" % (
                  value, "{:,.0f}".format(a["threshold"]), C.stage_label(step["stage"]),
                  "; ".join("[x] " + label for _, label in CHECKS),
                  (". Note: " + note) if note else ""), ip)


def pending_first_orders(conn):
    """{vendor name key: [pr_no]} for pending requests whose new-supplier review
    is still to be done. For the Vendors page; no amounts."""
    if not C.NEWVENDOR_REVIEW_REQUIRED:     # Control D off (owner 2026-12-04)
        return {}
    from app.approvals import services as svc
    known, masters, out = known_suppliers(conn), _masters(conn), {}
    threshold = float(svc.num_setting(conn, "newvendor_review_egp"))
    prs = conn.execute("SELECT * FROM pr_requests WHERE status='pending' "
                       "AND COALESCE(is_active,1)<>0").fetchall()
    if not prs:
        return out
    ids = [p["id"] for p in prs]
    ph = ",".join("?" * len(ids))
    items, done = {}, {}
    for r in conn.execute("SELECT * FROM pr_items WHERE pr_id IN (%s) ORDER BY seq, id" % ph,
                          ids).fetchall():
        items.setdefault(r["pr_id"], []).append(dict(r))
    for r in conn.execute("SELECT pr_id, fingerprint FROM pr_newvendor_reviews WHERE pr_id IN (%s)"
                          % ph, ids).fetchall():
        done.setdefault(r["pr_id"], set()).add(r["fingerprint"])
    fin = {}
    for r in conn.execute(_fin_steps_sql(len(ids)), (*FINANCE_STAGES, *ids)).fetchall():
        fin.setdefault(r["pr_id"], []).append(r)
    for pr in prs:
        a = open_review(conn, pr, assess(conn, pr, items=items.get(pr["id"], []), known=known,
                                         masters=masters, threshold=threshold),
                        done=done.get(pr["id"], set()), steps=fin.get(pr["id"], []))
        for s in (a or {}).get("flagged", []):
            out.setdefault(s["key"], []).append(pr["pr_no"])
    return out
