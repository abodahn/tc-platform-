"""
TC Platform — an item's life cycle: every time it was requested, ordered and
received, across all requests (owner 2026-12-12: "things that were requested
before, tell me; suggest them again").

One batched read, history(conn, key): a catalogue id (int) or the line text.
Matches an equal item_id OR the same text written any way (fuzzy.same: case,
spaces, word order, Arabic letter forms, a small typo) on the line's item or
description, so a free-typed line meets the older ones that were linked to the
catalogue later, and the other way round.

for_user() applies the house rules on top: a request the viewer may not open
shows date / department / qty / status only, and prices follow money_views.
"""
import json
from datetime import datetime, timedelta, timezone

from app.approvals import constants as C
from app.approvals import fuzzy as fz
from app.approvals import otw
from app.approvals import services as svc
from app.approvals import track
from app.approvals.porev import OPEN_STATUSES
from app.approvals.qtyflag import _norm
from app.timefmt import local as _local

ROW_CAP = 500          # most recent lines; an item asked for more often than this is a staple
_DEAD = ("rejected", "cancelled")


def _ph(xs):
    return ",".join("?" for _ in xs)


def _target(conn, key):
    """(catalogue id or None, normalised text, catalogue code/name) for what was asked."""
    if isinstance(key, int):
        r = conn.execute("SELECT id, code, name FROM proc_items WHERE id=?", (key,)).fetchone()
        return key, _norm(r["name"] if r else ""), (dict(r) if r else None)
    text = _norm(key)
    if not text:
        return None, "", None
    # a catalogue code typed in full, or a name that IS a catalogue item
    r = conn.execute("SELECT id, code, name FROM proc_items WHERE LOWER(code)=? OR LOWER(name)=? "
                     "ORDER BY CASE WHEN LOWER(code)=? THEN 0 ELSE 1 END, id LIMIT 1",
                     (text, text, text)).fetchone()
    if r and _norm(r["code"]) == text:
        return r["id"], _norm(r["name"]), dict(r)
    return (r["id"] if r else None), text, (dict(r) if r else None)


def history(conn, key, *, me=None, exclude_pr_id=None):
    """{"target", "rows": [...newest first], } — raw, ungated. Drafts only when
    they are `me`'s own (a reorder must not be raised twice)."""
    iid, text, cat = _target(conn, key)
    if not iid and not text:
        return {"target": None, "rows": []}
    # spelling-tolerant: the distinct line texts are tokenised once per process
    # (fuzzy.cached, reloaded when pr_items changes) and compared here
    names = []
    if text:
        q = fz.sig(text)
        texts = fz.cached(
            conn, "pr_item_texts",
            "SELECT DISTINCT item AS t FROM pr_items UNION SELECT DISTINCT description AS t FROM pr_items",
            "SELECT COUNT(*), MAX(id), SUM(LENGTH(COALESCE(item,''))+LENGTH(COALESCE(description,''))) "
            "FROM pr_items", fz.text_index)
        known = fz.catalogue_words(conn)
        names = [t for t, sg in texts if sg[1] == q[1] and fz.same_sig(q, sg, known)][:300]
    by_text = (" OR i.item IN (%s) OR i.description IN (%s)" % (_ph(names), _ph(names))) if names else ""
    # the old exact-text match stays, so a cache a few minutes behind never loses one
    like = "%".join(w.replace("!", "!!").replace("%", "!%").replace("_", "!_")
                    for w in text.split()) if text else None      # typed ! % _ stay literal
    by_text += (" OR LOWER(TRIM(i.item)) LIKE ? ESCAPE '!'"
                " OR LOWER(TRIM(i.description)) LIKE ? ESCAPE '!'")
    rows = conn.execute(
        "SELECT i.id AS line_id, i.pr_id, i.item, i.description, i.unit, i.qty, i.issued_qty, "
        "i.received_qty, i.vendor AS line_vendor, i.unit_price, i.net_price, i.item_id, "
        "p.pr_no, p.requester, p.requester_name, p.department, p.request_date, p.created_at, "
        "p.status, p.current_seq, p.vendor AS head_vendor, p.po_no AS head_po, p.received_at, "
        "p.currency FROM pr_items i JOIN pr_requests p ON p.id=i.pr_id "
        "WHERE p.is_active=1 AND (p.status<>'draft' OR LOWER(p.requester)=LOWER(?)) "
        "AND p.id<>? AND (i.item_id=?" + by_text + ") "
        "ORDER BY p.created_at DESC, i.id DESC LIMIT 2000",
        [me or "", exclude_pr_id or 0, iid or -1] + names + names + [like, like]).fetchall()
    nameset = set(names)
    rows = [dict(r) for r in rows
            if (iid and r["item_id"] == iid) or r["item"] in nameset or r["description"] in nameset
            or (text and text in (_norm(r["item"]), _norm(r["description"])))][:ROW_CAP]
    ids = list(dict.fromkeys(r["pr_id"] for r in rows))
    pos, grn, ms = {}, {}, {}
    if ids:
        for p in conn.execute("SELECT pr_id, po_no, vendor, issued_at, status FROM pr_purchase_orders "
                              "WHERE pr_id IN (%s) ORDER BY id" % _ph(ids), ids).fetchall():
            pos.setdefault(p["pr_id"], []).append(dict(p))
        for g in conn.execute("SELECT pr_id, lines_json, created_at FROM pr_grn WHERE pr_id IN (%s) "
                              "ORDER BY id" % _ph(ids), ids).fetchall():
            try:
                lines = json.loads(g["lines_json"] or "[]")
            except ValueError:
                lines = []
            for ln in lines:      # lines_json item_id is the pr_items.id (the line)
                if float(ln.get("accepted") or 0) > 0 and ln.get("item_id") is not None:
                    grn[int(ln["item_id"])] = g["created_at"]
        ms = otw.milestones(conn, ids)
    for r in rows:
        r["qty_req"] = float(r["qty"] or 0) + float(r["issued_qty"] or 0)
        r["supplier"] = r["line_vendor"] or r["head_vendor"] or ""
        live = [p for p in pos.get(r["pr_id"], []) if p["status"] != "cancelled"]
        po = next((p for p in live if C.vendor_key(p["vendor"]) == C.vendor_key(r["supplier"])),
                  live[0] if len(live) == 1 else None)
        r["po_no"] = (po or {}).get("po_no") or r["head_po"] or ""
        r["po_date"] = ((po or {}).get("issued_at") or ms.get(r["pr_id"], {}).get("po_issued")) if r["po_no"] else None
        got = float(r["received_qty"] or 0)
        r["recv_date"] = (grn.get(r["line_id"]) or r["received_at"]) if got > 0 else None
        h = track._hours(r["po_date"], r["recv_date"])
        r["lead_days"] = round(h / 24.0, 1) if h is not None else None
        r["price"] = svc.net_unit_price(r)
        r["date"] = r["request_date"] or _local(r["created_at"], 10)
    return {"target": {"item_id": iid, "text": text, "code": (cat or {}).get("code"),
                       "name": (cat or {}).get("name") or (rows[0]["item"] if rows else text)},
            "rows": rows}


def for_user(conn, user, key, *, exclude_pr_id=None):
    """history() gated for `user`: masked rows, per-row money, and a summary."""
    h = history(conn, key, me=(user or {}).get("username"), exclude_pr_id=exclude_pr_id)
    rows = h["rows"]
    ids = list(dict.fromkeys(r["pr_id"] for r in rows))
    own = otw._own_only(user)
    if own is None:
        vis = set(ids)
    else:
        vis = {r["pr_id"] for r in rows if (r["requester"] or "").lower() == own.lower()}
        if ids:
            vis |= {r["pr_id"] for r in conn.execute(
                "SELECT DISTINCT pr_id FROM pr_steps WHERE status='approved' "
                "AND LOWER(approver_user)=LOWER(?) AND pr_id IN (%s)" % _ph(ids),
                [own] + ids).fetchall()}
    mv = svc.money_views(user, [{"id": r["pr_id"], "requester": r["requester"], "status": r["status"],
                                 "current_seq": r["current_seq"]} for r in rows if r["pr_id"] in vis])
    full = svc.money_view(user) == "full"
    for r in rows:
        r["visible"] = r["pr_id"] in vis
        r["money"] = mv.get(r["pr_id"], "") if r["visible"] else ""
        if not r["visible"]:
            for k in ("pr_no", "requester", "requester_name", "supplier", "po_no", "line_vendor",
                      "head_vendor", "head_po"):
                r[k] = None
        if r["money"] not in ("full", "own"):
            r["price"] = r["unit_price"] = r["net_price"] = None
    h["summary"] = _summary(rows, full)
    h["money"] = full
    return h


def _summary(rows, full):
    done = [r for r in rows if r["status"] != "draft"]
    live = [r for r in done if r["status"] not in _DEAD]
    leads = [r["lead_days"] for r in live if r["lead_days"] is not None]
    s = {"times": len(done), "total_qty": round(sum(r["qty_req"] for r in live), 3),
         "last": done[0] if done else None,
         "lead_avg": round(sum(leads) / len(leads), 1) if leads else None,
         "lead_min": min(leads) if leads else None, "lead_max": max(leads) if leads else None,
         "suppliers": list(dict.fromkeys(r["supplier"] for r in live if r["supplier"])),
         "open": [{"pr_id": r["pr_id"], "pr_no": r["pr_no"], "status": r["status"]} for r in rows
                  if r["status"] in OPEN_STATUSES
                  and float(r["qty"] or 0) - float(r["received_qty"] or 0) > 0]}
    priced = [r for r in live if r["price"]] if full else []   # cross-request money: full view only
    if priced:
        a = priced[0]
        s["last_price"], s["last_currency"], s["last_supplier"] = a["price"], a["currency"], a["supplier"]
        b = next((r for r in priced[1:] if r["currency"] == a["currency"]), None)
        if b and b["price"]:
            s["price_change_pct"] = round((a["price"] - b["price"]) * 100.0 / b["price"], 1)
    return s


def my_items(conn, username, limit=12):
    """The user's own distinct lines of the last 12 months, most asked-for first."""
    since = (datetime.now(timezone.utc) - timedelta(days=365)).strftime("%Y-%m-%d %H:%M:%S")
    seen, known = {}, fz.catalogue_words(conn)
    for r in conn.execute(
            "SELECT i.item, i.description, i.unit, i.item_id, i.spare_id, i.qty, i.issued_qty "
            "FROM pr_items i JOIN pr_requests p ON p.id=i.pr_id WHERE p.is_active=1 "
            "AND LOWER(p.requester)=LOWER(?) AND p.created_at>=? AND p.status<>'draft' "
            "ORDER BY p.created_at DESC, i.id DESC LIMIT 1000", (username or "", since)).fetchall():
        # the item text, or the description when the item is only symbols ("-", "...")
        text = r["item"] if fz.key(r["item"]) else (r["description"] or r["item"])
        k = ("id", r["item_id"]) if r["item_id"] else ("t", fz.key(text))
        if not k[1]:                          # no letters or digits anywhere: plain text key
            k = ("n", _norm(text))
        if not k[1]:
            continue
        if k[0] == "t" and k not in seen:     # a typing slip of a text already seen joins it
            sg = fz.sig(text)
            k = next((x for x, v in seen.items() if x[0] == "t" and v["_sig"][1] == sg[1]
                      and fz.same_sig(v["_sig"], sg, known)), k)
        if k not in seen:    # newest first: the first one seen carries the last qty
            seen[k] = {"item": r["item"] or "", "description": r["description"] or r["item"] or "",
                       "unit": r["unit"] or "", "item_id": r["item_id"], "spare_id": r["spare_id"],
                       "qty": float(r["qty"] or 0) + float(r["issued_qty"] or 0), "n": 0,
                       "_sig": fz.sig(text)}
        seen[k]["n"] += 1
    out = sorted(seen.values(), key=lambda x: -x["n"])[:limit]
    for x in out:
        x.pop("_sig", None)
    return out
