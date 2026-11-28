"""Receive-by-scan: which codes a scanned barcode may match on a receipt line.

norm() is mirrored by rcvNorm() in app/static/js/rcvscan.js; the page does the
matching, this module only says which codes belong to which line. Keep the two
identical (tests_rcvscan checks them against the same vectors).
"""
import re

_WS = re.compile(r"\s+")


def norm(code):
    """Scanner and typed codes compared without case or any whitespace."""
    return _WS.sub("", str(code or "")).upper()


def _heads(text):
    """The code at the head of a line's text, the '<code> — <name>' convention
    the warehouse matcher also reads (warehouse.services._match_material)."""
    s = str(text or "").strip()
    return (s, s.split("—")[0], s.split(" - ")[0])


def line_codes(conn, items):
    """{line id: [normalised codes]}: the catalogue item code, the maintenance
    spare code and the code at the head of the item text."""
    cat = {it.get("item_id") for it in items if it.get("item_id")}
    spr = {it.get("spare_id") for it in items if it.get("spare_id")}

    def _codes(table, ids):
        if not ids:
            return {}
        ph = ",".join("?" for _ in ids)
        try:
            return {r["id"]: r["code"] for r in conn.execute(
                f"SELECT id, code FROM {table} WHERE id IN ({ph})", tuple(ids)).fetchall()}
        except Exception:      # noqa: BLE001 - module absent: no codes from it
            return {}

    cat, spr = _codes("proc_items", cat), _codes("mnt_spare_parts", spr)
    out = {}
    for it in items:
        seen = []
        for c in (cat.get(it.get("item_id")), spr.get(it.get("spare_id")), *_heads(it.get("item"))):
            c = norm(c)
            if c and c not in seen:
                seen.append(c)
        out[it["id"]] = seen
    return out
