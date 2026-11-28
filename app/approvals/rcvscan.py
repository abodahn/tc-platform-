"""Receive-by-scan: which codes a scanned barcode may match on a receipt line,
and which delivery-note photos the receive form may attach.

norm() is mirrored by rcvNorm() in app/static/js/rcvscan.js; the page does the
matching, this module only says which codes belong to which line. Keep the two
identical (tests_rcvscan checks them against the same vectors).
"""
import re

# Spaces, control characters (a GS1 scanner sends GS = 0x1D between fields),
# no-break space, zero-width space and BOM. Spelt out rather than \s so the
# JavaScript mirror strips exactly the same set.
_GAP = re.compile("[\x00-\x20\x7f ​﻿]+")
# Arabic-Indic and Persian digits typed on an Arabic keyboard -> ASCII.
_DIGITS = {**{0x0660 + i: str(i) for i in range(10)},
           **{0x06F0 + i: str(i) for i in range(10)}}


def norm(code):
    """Scanner and typed codes compared without case, gaps or digit script."""
    return _GAP.sub("", str(code or "").translate(_DIGITS)).upper()


def _heads(text):
    """The code at the head of a line's text, the '<code> — <name>' convention
    the warehouse matcher also reads (warehouse.services._match_material)."""
    s = str(text or "").strip()
    return (s, s.split("—")[0], s.split(" - ")[0], s.split(" ")[0])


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


def photo_kind(raw):
    """(extension, content type) when the bytes ARE a JPEG / PNG / WebP image,
    else None. The file name and the browser's content type are not trusted."""
    raw = raw or b""
    if raw[:3] == b"\xff\xd8\xff":
        return ".jpg", "image/jpeg"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png", "image/png"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return ".webp", "image/webp"
    return None
