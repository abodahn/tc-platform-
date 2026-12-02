"""The PURCHASE REQUEST print: ONE landscape A4 page, readable at any length.

Same paper form as before (P._PR_COLS order and headings), but instead of
drawing it at full size and shrinking the WHOLE page uniformly (a 27-line
request printed at ~2.6 pt), this:
  - omits columns empty on every line (and money columns that are 0.00 on
    every line: not quoted yet / no VAT),
  - moves request-level constants (CUR., P.O#, PAY. COND., DEL. COND., and
    VENDOR / ETA / LEAD Time when identical on every line) into the header,
  - gives the freed width to ITEM / Description / VENDOR,
  - picks the largest line-item font + row height that fits ONE page.
Two shapes: "strip" (totals + signatures under the table, the form staff
know) and "side" (signatures in a column right of the table, only when the
strip would print the lines small). Anything that fits neither falls back to
the old uniform shrink (pdf._pr_pdf_uniform), so it is still one page.
"""
import io

from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.units import cm
from reportlab.pdfbase.pdfmetrics import stringWidth as SW
from reportlab.pdfgen import canvas

from app.approvals import constants as C
from app.approvals import pdf as P
from app.timefmt import local

MX = 1.5 * cm                 # house side margin (header rule + logo use it too)
FOOT = 1.2 * cm               # footer rule; nothing body-side goes below it
INK = (0.08, 0.08, 0.10)
GREY = (0.33, 0.33, 0.37)     # labels only, never data
HDR_BAND = (0.11, 0.12, 0.16)
ZEBRA = (0.955, 0.955, 0.965)
RULE = (0.78, 0.78, 0.81)
HOIST_ALWAYS = {"CUR.": "CUR.", "P.O#": "P.O#", "PAY. COND.": "PAY. COND.",
                "DEL. COND.": "DEL. COND."}
HOIST_SAME = {"VENDOR": "VENDOR (all lines)", "ETA": "ETA (all lines)",
              "LEAD Time": "LEAD Time (all lines)"}
WRAP_MAX = {"ITEM": 3, "Description": 2, "VENDOR": 3}   # lines per cell
BOLD_COLS = {"ITEM"}


# --------------------------------------------------------------------------
# data: the form's rows, exactly as P._pr_body builds them
# --------------------------------------------------------------------------
def _form_rows(bundle, money):
    pr, items = bundle["pr"], bundle["items"]
    cur = pr.get("currency") or ""
    lead = P._chosen_lead_time(bundle)
    vat_rate = P._vat_rate(pr)

    def _vat(it, after=False):
        est = P._line_net(it)
        v = round(est * vat_rate / 100.0, 2)
        return P._fmt(est + v if after else v)

    disc = money and P._has_disc(pr, items)
    cols = [(lab, al) for _, lab, al in (P._PR_COLS_DISC if disc else P._PR_COLS)]
    rows = [[str(i), it.get("item") or "", P._desc_with_class(it),
             it.get("unit") or "", P._qty_cell(it),
             P._fmt(it.get("current_stock"), 0),
             "" if it.get("stock_days") is None else P._fmt(it["stock_days"], 0),
             P._fmt(it.get("pending_qty"), 0) if it.get("pending_qty") else "",
             P._fmt(it.get("last_order_qty"), 0), it.get("last_order_date") or "",
             it.get("vendor") or pr.get("vendor") or "",
             (P._fmt(it.get("unit_price")) if money else ""),
             ] + ([P._disc_cell(it)] if disc else []) + [
             (P._fmt(it.get("est_cost")) if money else ""),
             (_vat(it) if money else ""), (_vat(it, True) if money else ""),
             cur, (P._fmt(it.get("last_order_price")) if money else ""),
             pr.get("po_no") or "",
             "" if it.get("last_stock") is None else P._fmt(it.get("last_stock"), 0),
             pr.get("payment_condition") or "",
             pr.get("delivery_condition") or "",
             it.get("eta") or pr.get("req_del_date") or "",
             ("%g days" % float(it["lead_time_days"])
              if it.get("lead_time_days") is not None else lead),
             "" if it.get("safety_stock") is None else P._fmt(it.get("safety_stock"), 0)]
            for i, it in enumerate(items, 1)]
    return cols, rows


ZERO_IS_EMPTY = {"UNIT PRICE", "EST. COST", "VAT", "AFTER VAT", "LAST ORDER PRICE", "DISC."}


def _is_zero(v):
    try:
        return float(str(v).replace(",", "").split()[0]) == 0
    except (ValueError, IndexError):
        return False


def _slim(cols, rows):
    """Drop columns empty on every line; hoist request-level constants.
    Returns (cols, rows, hoisted [(label, value)])."""
    keep, hoisted = [], []
    for j, (lab, al) in enumerate(cols):
        vals = [str(r[j] or "").strip() for r in rows]
        filled = [v for v in vals if v]
        if not filled:
            continue                                   # empty on every line
        # a money column that is 0.00 on every line (not quoted yet / no VAT) says nothing
        if lab in ZERO_IS_EMPTY and all(_is_zero(v) for v in filled):
            continue
        if lab in HOIST_ALWAYS:
            # request-level by construction (one PR field copied onto each line)
            hoisted.append((HOIST_ALWAYS[lab], filled[0]))
            continue
        if lab in HOIST_SAME and len(filled) == len(vals) and len(set(vals)) == 1:
            hoisted.append((HOIST_SAME[lab], vals[0]))
            continue
        keep.append(j)
    order = ["CUR.", "VENDOR (all lines)", "PAY. COND.", "DEL. COND.",
             "ETA (all lines)", "LEAD Time (all lines)", "P.O#"]
    hoisted.sort(key=lambda p: order.index(p[0]))
    return ([cols[j] for j in keep], [[r[j] for j in keep] for r in rows], hoisted)


# --------------------------------------------------------------------------
# header grid: label/value cells packed into rows across the full width
# --------------------------------------------------------------------------
def _meta(c, y, W, pairs, wide, draw=True):
    """pairs: [(label, value)]; `wide` = labels that may take half the width
    and wrap to two lines. Returns the y under the box."""
    LS, VS, VMIN, padx = 6.5, 9.0, 8.0, 0.18 * cm
    cells = []
    for lab, val in pairs:
        val = str(val or "—")
        nat = max(SW(lab, "Helvetica", LS), SW(val, "Helvetica-Bold", VS)) + 2 * padx
        cap = W * (0.5 if lab in wide else 0.25)
        cells.append([lab, val, max(2.3 * cm, min(nat, cap))])
    rows, cur, used = [], [], 0
    for cell in cells:
        if cur and used + cell[2] > W:
            rows.append(cur)
            cur, used = [], 0
        cur.append(cell)
        used += cell[2]
    if cur:
        rows.append(cur)
    lh = 0.34 * cm
    layout = []
    for row in rows:
        k = W / sum(cl[2] for cl in row)               # stretch the row to the width
        out, nl = [], 1
        for lab, val, wd in row:
            wd *= k
            avail = wd - 2 * padx
            vs, txt = P._fit(val, "Helvetica-Bold", VS, avail, VMIN)
            lines = [txt]
            if SW(val, "Helvetica-Bold", vs) > avail:  # still too long: wrap, don't cut
                lines = P._wrap_lines(c, val, "Helvetica-Bold", VMIN, avail, 2, break_words=True)
                vs = VMIN
            nl = max(nl, len(lines))
            out.append((lab, lines, vs, wd))
        layout.append((out, 0.27 * cm + nl * lh + 0.06 * cm))
    box_h = sum(rh for _, rh in layout) + 0.12 * cm
    if draw:
        c.setStrokeColorRGB(0.80, 0.80, 0.83)
        c.setLineWidth(0.6)
        c.roundRect(MX, y - box_h, W, box_h, 3, stroke=1, fill=0)
        yy = y - 0.06 * cm
        for r, (out, rh) in enumerate(layout):
            if r:
                c.setStrokeColorRGB(0.88, 0.88, 0.90)
                c.line(MX, yy, MX + W, yy)
            xx = MX
            for k, (lab, lines, vs, wd) in enumerate(out):
                if k:
                    c.setStrokeColorRGB(0.88, 0.88, 0.90)
                    c.line(xx, yy - 0.06 * cm, xx, yy - rh + 0.06 * cm)
                c.setFont("Helvetica", LS)
                c.setFillColorRGB(*GREY)
                c.drawString(xx + padx, yy - 0.24 * cm, lab)
                c.setFont("Helvetica-Bold", vs)
                c.setFillColorRGB(*INK)
                for i, ln in enumerate(lines):
                    c.drawString(xx + padx, yy - 0.27 * cm - (i + 1) * lh + 0.08 * cm, ln)
                xx += wd
            yy -= rh
    c.setFillColorRGB(0, 0, 0)
    return y - box_h - 0.2 * cm


# --------------------------------------------------------------------------
# line table: adaptive font, width to the columns that wrap
# --------------------------------------------------------------------------
def _font(lab):
    return "Helvetica-Bold" if lab in BOLD_COLS else "Helvetica"


def _plan(c, cols, rows, W, f, desc_lines, tight=False):
    """Layout at font f in width W, or None when the columns cannot fit."""
    pad = max(1.4, f * 0.3)
    hs = max(min(f, 5.5), min(7.0, f - 0.5))
    # tight: long requests trade row air for type size
    lh, vpad = (f * 1.06, f * 0.07) if tight else (f * 1.14, max(0.8, f * 0.2))
    widths, wraps = [], []
    for j, (lab, al) in enumerate(cols):
        head = max(SW(word, "Helvetica-Bold", hs) for word in lab.split()) + 2 * pad
        body = max([SW(str(r[j]), _font(lab), f) for r in rows] + [0]) + 2 * pad
        if lab in WRAP_MAX:
            wraps.append(j)
            widths.append([head, body])                # [min, desired]
        else:
            widths.append(max(head, body))
    fixed = sum(wd for j, wd in enumerate(widths) if j not in wraps)
    left = W - fixed
    mins = {j: max(widths[j][0], min(widths[j][1], 1.4 * cm)) for j in wraps}
    if left < sum(mins.values()):
        return None
    # water-fill the wrapping columns: short ones get all they want, the rest share
    got, todo, cap = {}, sorted(wraps, key=lambda j: widths[j][1]), left
    while todo:
        share = cap / len(todo)
        j = todo[0]
        if widths[j][1] <= share:
            got[j] = widths[j][1]
            cap -= got[j]
            todo.pop(0)
        else:
            for j in todo:
                got[j] = max(mins[j], share)
            cap, todo = 0, []
    tgt = next((j for j in wraps if cols[j][0] == "Description"), None)
    if cap > 0 and tgt is not None:                    # spare width: to Description
        got[tgt] += cap
    widths = [got[j] if j in wraps else wd for j, wd in enumerate(widths)]
    if sum(widths) < W:                                # no Description: spread it
        widths = [wd * W / sum(widths) for wd in widths]
    over = sum(widths) - W
    if over > 0.5:                                     # water-fill floor pushed us over
        return None
    cells, heights = [], []
    for r in rows:
        line_cells, n = {}, 1
        for j in wraps:
            lab = cols[j][0]
            ml = desc_lines if lab == "Description" else WRAP_MAX[lab]
            lines = P._wrap_lines(c, r[j], _font(lab), f, widths[j] - 2 * pad, ml,
                                  break_words=True)
            line_cells[j] = lines
            n = max(n, len(lines))
        cells.append(line_cells)
        heights.append(n * lh + 2 * vpad)
    hdr = [P._wrap_lines(c, lab, "Helvetica-Bold", hs, wd - 2 * pad, 3)
           for (lab, _), wd in zip(cols, widths)]
    hh = max(len(x) for x in hdr) * hs * 1.06 + 3.5
    return dict(f=f, hs=hs, pad=pad, lh=lh, vpad=vpad, widths=widths, cells=cells,
                heights=heights, hdr=hdr, hh=hh, total=hh + sum(heights))


def _fit_table(c, cols, rows, W, H):
    """Largest font whose table fits H; descriptions drop to one line only when
    two lines cannot fit at the floor. None if nothing fits."""
    # airy rows first; then tight rows; a description gives up its 2nd line
    # only once 2-line rows cannot fit even at the 5.5 pt floor
    for tight, desc_lines, floor in ((False, 2, 6.5), (True, 2, 5.5), (True, 1, 2.5)):
        f = 9.0
        while f >= floor:
            lay = _plan(c, cols, rows, W, f, desc_lines, tight)
            if lay and lay["total"] <= H:
                # spend the leftover height as row air, so the page ends full
                lay["extra"] = min((H - lay["total"]) / max(1, len(rows)), f * 0.35)
                lay["heights"] = [rh + lay["extra"] for rh in lay["heights"]]
                return lay
            f = round(f - 0.25, 2)
    return None


def _draw_table(c, x0, y, cols, rows, lay):
    W, f, pad, lh, vpad = sum(lay["widths"]), lay["f"], lay["pad"], lay["lh"], lay["vpad"]
    hs, hh = lay["hs"], lay["hh"]
    c.setFillColorRGB(*HDR_BAND)
    c.rect(x0, y - hh, W, hh, fill=1, stroke=0)
    c.setFillColorRGB(1, 1, 1)
    c.setFont("Helvetica-Bold", hs)
    xx = x0
    for (lab, al), wd, lines in zip(cols, lay["widths"], lay["hdr"]):
        for k, ln in enumerate(lines):
            by = y - hh + 2.3 + (len(lines) - 1 - k) * hs * 1.06
            if al == "r":
                c.drawRightString(xx + wd - pad, by, ln)
            else:
                c.drawString(xx + pad, by, ln)
        xx += wd
    top = y = y - hh
    for i, (r, cells, rh) in enumerate(zip(rows, lay["cells"], lay["heights"])):
        if i % 2:
            c.setFillColorRGB(*ZEBRA)
            c.rect(x0, y - rh, W, rh, fill=1, stroke=0)
        c.setFillColorRGB(*INK)
        xx = x0
        first = y - vpad - lay["extra"] / 2 - f * 0.86                    # baseline of line 1
        for j, ((lab, al), wd) in enumerate(zip(cols, lay["widths"])):
            if j in cells:
                c.setFont(_font(lab), f)
                for k, ln in enumerate(cells[j]):
                    c.drawString(xx + pad, first - k * lh, ln)
            else:
                # numbers shrink, never clip (a cut number is a wrong number)
                s, txt = P._fit(r[j], "Helvetica", f, wd - 2 * pad, 3.0)
                c.setFont("Helvetica", s)
                if al == "r":
                    c.drawRightString(xx + wd - pad, first, txt)
                else:
                    c.drawString(xx + pad, first, txt)
            xx += wd
        y -= rh
    c.setStrokeColorRGB(*RULE)
    c.setLineWidth(0.5)
    c.rect(x0, y, W, top - y + hh, stroke=1, fill=0)
    xx = x0
    for wd in lay["widths"][:-1]:
        xx += wd
        c.line(xx, y, xx, top)
    c.setFillColorRGB(0, 0, 0)
    return y


# --------------------------------------------------------------------------
# signatures
# --------------------------------------------------------------------------
def _blocks(pr, steps):
    out = [{"rung": "Requester", "letter": "P",
            "name": pr.get("requester_name") or pr.get("requester"), "sig": None,
            "date": local(pr.get("submitted_at") or pr.get("request_date"), 10, clt=False),
            "status": "originator", "esc": False, "code": None}]
    for s in steps:
        out.append({"rung": C.stage_label(s.get("stage") or "") or s.get("stage") or "",
                    "letter": C.STEP_ACTION_CODE[P._step_action(s)],
                    "name": s.get("approver_name"), "sig": s.get("sig_png"),
                    "date": local(s.get("acted_at"), 10, clt=False), "status": s.get("status"),
                    "code": s.get("verify_code"), "esc": bool(s.get("esc_from"))})
    return out


def _band(bw):
    # narrow strip boxes get room for a two-line rung name: never clip "Warehouse Manager"
    return 0.52 * cm if bw < 110 else 0.36 * cm


def _box_h(bw):
    """Narrow boxes stack name / date / code; wide ones put date + code on one line."""
    return _band(bw) + (0.42 * cm + 3 * 0.26 * cm if bw < 110 else 2 * 0.27 * cm) + 0.1 * cm


def _status_text(c, b, x, y, wd, centre=True):
    txt = {"originator": "signed by submitting", "pending": "awaiting signature",
           "rejected": "REJECTED"}.get(b["status"])
    if not txt:
        return
    if b["status"] == "rejected":
        c.setFont("Helvetica-Bold", 7)
        c.setFillColorRGB(0.70, 0.07, 0.12)
    else:
        c.setFont("Helvetica-Oblique", 6.2)
        c.setFillColorRGB(0.30, 0.30, 0.34)
    (c.drawCentredString(x + wd / 2, y, txt) if centre else c.drawRightString(x + wd, y, txt))


def _draw_box(c, x, ytop, bw, b):
    bh, BAND = _box_h(bw), _band(bw)
    y = ytop - bh
    c.setFillColorRGB(0.92, 0.925, 0.935)
    c.rect(x, ytop - BAND, bw, BAND, stroke=0, fill=1)
    chip = 0.30 * cm
    c.setFillColorRGB(*P._LETTER_FILL.get(b["letter"], P._INK))
    c.roundRect(x + bw - chip - 0.08 * cm, ytop - BAND + (BAND - chip) / 2, chip, chip, 1.5,
                stroke=0, fill=1)
    c.setFillColorRGB(1, 1, 1)
    c.setFont("Helvetica-Bold", 6.3)
    c.drawCentredString(x + bw - chip / 2 - 0.08 * cm, ytop - BAND + (BAND - chip) / 2 + 0.08 * cm,
                        b["letter"])
    label = b["rung"] + (" (escalated)" if b["esc"] else "")
    room = bw - chip - 0.3 * cm
    ls, one = P._fit(label, "Helvetica-Bold", 7, room, 6.0)
    lines = [one] if SW(label, "Helvetica-Bold", ls) <= room else \
        P._wrap_lines(c, label, "Helvetica-Bold", 6.0, room, 2)
    c.setFillColorRGB(*INK)
    c.setFont("Helvetica-Bold", ls if len(lines) == 1 else 6.0)
    by = ytop - BAND / 2 - 2.2 + (len(lines) - 1) * 3.3
    for ln in lines:
        c.drawString(x + 0.1 * cm, by, ln)
        by -= 6.6
    c.setStrokeColorRGB(*RULE)
    c.setLineWidth(0.5)
    c.rect(x, y, bw, bh, stroke=1, fill=0)
    inner = bw - 0.2 * cm
    img = P._img_reader(b["sig"])
    narrow = bw < 110
    name_y = y + (0.06 * cm + 2 * 0.26 * cm + 0.08 * cm if narrow else 0.06 * cm + 0.27 * cm + 0.08 * cm)
    if narrow:                                         # signature zone above the name
        zone_y, zone_h = name_y + 0.26 * cm, 0.42 * cm
        if img:
            try:
                c.drawImage(img, x + 0.1 * cm, zone_y, width=inner, height=zone_h - 0.04 * cm,
                            mask="auto", preserveAspectRatio=True)
            except Exception:
                pass
        else:
            _status_text(c, b, x, zone_y + 0.1 * cm, bw)
    name_room = inner
    if not narrow:                                     # status / signature right of the name
        if img:
            try:
                c.drawImage(img, x + bw * 0.5, name_y - 0.08 * cm, width=bw * 0.5 - 0.1 * cm,
                            height=0.34 * cm, mask="auto", preserveAspectRatio=True, anchor="e")
            except Exception:
                pass
            name_room = bw * 0.5 - 0.15 * cm
        elif b["status"] in ("originator", "pending", "rejected"):
            _status_text(c, b, x, name_y, inner + 0.1 * cm, centre=False)
            name_room = inner - SW("awaiting signature", "Helvetica-Oblique", 6.2) - 0.15 * cm
    ns, name = P._fit(b["name"] or "—", "Helvetica-Bold", 7, name_room, 5.2)
    c.setFont("Helvetica-Bold", ns)
    c.setFillColorRGB(*INK)
    c.drawString(x + 0.1 * cm, name_y, name)
    c.setFont("Helvetica", 6)
    dy = name_y - (0.26 * cm if narrow else 0.27 * cm)
    if b["date"]:
        c.drawString(x + 0.1 * cm, dy, b["date"])
    if b.get("code"):
        # shrunk, never clipped — a partial code verifies nothing
        room = inner if narrow else inner - SW((b["date"] or "") + "  ", "Helvetica", 6)
        cs = 6.0
        while cs > 3.0 and SW(b["code"], "Courier-Bold", cs) > room:
            cs -= 0.2
        c.setFont("Courier-Bold", cs)
        if narrow:
            c.drawString(x + 0.1 * cm, dy - 0.26 * cm, b["code"])
        else:
            c.drawRightString(x + bw - 0.1 * cm, dy, b["code"])
    c.setFillColorRGB(0, 0, 0)
    return y


def _sig_title(c, x, y, right_edge, with_verify=True):
    c.setFont("Helvetica-Bold", 8.5)
    c.setFillColorRGB(*INK)
    c.drawString(x, y, "Approval signatures")
    c.setFont("Helvetica", 6.8)
    c.setFillColorRGB(*GREY)
    c.drawString(x + SW("Approval signatures", "Helvetica-Bold", 8.5) + 0.22 * cm, y,
                 "DOAM Table 5:  P prepare · R review · A approve · E endorse")
    if with_verify:
        c.drawRightString(right_edge, y, _verify_line())
    c.setFillColorRGB(0, 0, 0)


def _verify_line():
    return "Verify a signature: " + P._verify_base() + "/procurement/verify/<code>"


def _notes(steps):
    """Joint-approval sentence + escalation lines, as (text, rgb)."""
    out = []
    if sum(1 for s in (steps or []) if P._step_action(s) == "approve") > 1:
        out.append((P.JOINT_APPROVAL_NOTE, (0.22, 0.22, 0.26)))
    out += [(ln, (0.62, 0.18, 0.08)) for ln in P._esc_lines(steps)]
    return out


# --------------------------------------------------------------------------
# totals: one strip — words on the left, Subtotal / VAT / GRAND TOTAL right
# --------------------------------------------------------------------------
def _totals_parts(pr, items):
    lines, grand = P._totals_lines(pr, P._discount_of(pr, items))
    cur = pr.get("currency") or ""
    return [(lab, "%s %s" % (P._fmt(v), cur)) for lab, v in lines], \
        ("GRAND TOTAL", "%s %s" % (P._fmt(grand), cur)), \
        "Amount in words: " + P._amount_words(grand, pr.get("currency"))


def _totals_strip(c, x, y, W, pr, items, draw=True):
    """Returns the y under the strip."""
    parts, (glab, gval), words = _totals_parts(pr, items)
    gw = SW(glab, "Helvetica-Bold", 9) + SW(gval, "Helvetica-Bold", 9) + 0.9 * cm
    pw = [SW(l, "Helvetica", 7.5) + SW(v, "Helvetica-Bold", 8) + 0.55 * cm for l, v in parts]
    right = gw + sum(pw)
    room = W - right - 0.3 * cm
    ws, wtxt = P._fit(words, "Helvetica-Oblique", 8, room, 7.0)
    wl = [wtxt] if SW(words, "Helvetica-Oblique", ws) <= room else \
        P._wrap_lines(c, words, "Helvetica-Oblique", 7.0, room, 3, break_words=True)
    h = max(0.55 * cm, len(wl) * 0.3 * cm + 0.1 * cm)
    if not draw:
        return y - h - 0.12 * cm
    mid = y - h / 2 - 3
    c.setFillColorRGB(0.80, 0.06, 0.14)
    c.roundRect(x + W - gw, y - h, gw, h, 3, stroke=0, fill=1)
    c.setFillColorRGB(1, 1, 1)
    c.setFont("Helvetica-Bold", 9)
    c.drawString(x + W - gw + 0.3 * cm, mid, glab)
    c.drawRightString(x + W - 0.3 * cm, mid, gval)
    xx = x + W - gw
    for (l, v), wd in zip(reversed(parts), reversed(pw)):
        xx -= wd
        c.setFont("Helvetica", 7.5)
        c.setFillColorRGB(*GREY)
        c.drawString(xx + 0.2 * cm, mid, l)
        c.setFont("Helvetica-Bold", 8)
        c.setFillColorRGB(*INK)
        c.drawRightString(xx + wd - 0.25 * cm, mid, v)
    c.setStrokeColorRGB(0.80, 0.80, 0.83)
    c.setLineWidth(0.5)
    c.roundRect(x + W - right, y - h, right - gw + 3, h, 3, stroke=1, fill=0)
    c.setFont("Helvetica-Oblique", ws if len(wl) == 1 else 7.0)
    c.setFillColorRGB(*INK)
    ly = y - (h - len(wl) * 0.3 * cm) / 2 - 0.24 * cm
    for ln in wl:
        c.drawString(x, ly, ln)
        ly -= 0.3 * cm
    c.setFillColorRGB(0, 0, 0)
    return y - h - 0.12 * cm


def _totals_side(c, x, y, W, pr, items, draw=True):
    """Stacked totals for the side column. Returns the y under it."""
    parts, (glab, gval), words = _totals_parts(pr, items)
    wl = P._wrap_lines(c, words, "Helvetica-Oblique", 7, W, 4, break_words=True)
    h = len(parts) * 0.32 * cm + 0.5 * cm + len(wl) * 0.28 * cm + 0.1 * cm
    if not draw:
        return y - h
    yy = y - 0.25 * cm
    for l, v in parts:
        c.setFont("Helvetica", 7.5)
        c.setFillColorRGB(*GREY)
        c.drawString(x + 0.1 * cm, yy, l)
        vs, v = P._fit(v, "Helvetica-Bold", 8, W * 0.62, 5.5)
        c.setFont("Helvetica-Bold", vs)
        c.setFillColorRGB(*INK)
        c.drawRightString(x + W - 0.1 * cm, yy, v)
        yy -= 0.32 * cm
    c.setFillColorRGB(0.80, 0.06, 0.14)
    c.roundRect(x, yy - 0.2 * cm, W, 0.48 * cm, 3, stroke=0, fill=1)
    c.setFillColorRGB(1, 1, 1)
    gs, gval = P._fit(gval, "Helvetica-Bold", 8.5, W * 0.62, 5.5)
    c.setFont("Helvetica-Bold", 7.5)
    c.drawString(x + 0.1 * cm, yy - 0.04 * cm, glab)
    c.setFont("Helvetica-Bold", gs)
    c.drawRightString(x + W - 0.1 * cm, yy - 0.04 * cm, gval)
    yy -= 0.52 * cm
    c.setFont("Helvetica-Oblique", 7)
    c.setFillColorRGB(*INK)
    for ln in wl:
        c.drawString(x, yy, ln)
        yy -= 0.28 * cm
    c.setFillColorRGB(0, 0, 0)
    return y - h


# --------------------------------------------------------------------------
# page
# --------------------------------------------------------------------------
def _footer(c, w):
    c.setStrokeColorRGB(0.80, 0.80, 0.82)
    c.setLineWidth(0.5)
    c.line(MX, FOOT, w - MX, FOOT)
    c.setFont("Helvetica", 6.5)
    c.setFillColorRGB(0.30, 0.30, 0.33)
    y = FOOT - 0.27 * cm
    for line in P._PR_NOTES:
        c.drawString(MX, y, line)
        y -= 0.25 * cm
    c.drawRightString(w - MX, FOOT - 0.27 * cm, "TC Platform · page 1")
    c.setFillColorRGB(0, 0, 0)


def _strip_need(c, W, pr, items, blocks, notes, money):
    per_row = -(-len(blocks) // -(-len(blocks) // 11))
    bw = (W - (per_row - 1) * 0.12 * cm) / per_row
    n_rows = -(-len(blocks) // per_row)
    h = 0.15 * cm
    if money:
        h += 0.15 * cm + (_totals_strip(c, MX, 0, W, pr, items, draw=False) * -1)
    h += 0.36 * cm + len(notes) * 0.28 * cm + 0.08 * cm
    h += n_rows * _box_h(bw) + (n_rows - 1) * 0.1 * cm
    return h, per_row, bw


def _body(c, w, h, bundle, money, probe):
    """Draw (or, on a probe, plan) the page. Returns the chosen line-item font."""
    pr, items, steps = bundle["pr"], bundle["items"], bundle["steps"]
    W = w - 2 * MX
    y = P._draw_header(c, w, h, cm, "PURCHASE REQUEST", pr.get("pr_no") or "PR", "",
                       form_code=C.FORM_CODES["capex"] if pr.get("expenditure_kind") == "capex"
                       else C.FORM_CODES["pr"], compact=True, status=pr.get("status") or "")
    cols, rows = _form_rows(bundle, money)
    cols, rows, hoisted = _slim(cols, rows)
    base = P.pr_meta_pairs(pr)
    pairs = base[:-2] + hoisted + base[-2:]
    y = _meta(c, y + 0.1 * cm, W, pairs, {"REQUEST FOR", "Reason"})
    bottom = FOOT + 0.15 * cm
    blocks, notes = _blocks(pr, steps), _notes(steps)

    # ---- shape 1: strip under the table ---------------------------------
    need, per_row, bw = _strip_need(c, W, pr, items, blocks, notes, money)
    strip = _fit_table(c, cols, rows, W, y - bottom - need)
    # ---- shape 2: signatures in a side column ---------------------------
    SWD = 4.6 * cm
    TW = W - SWD - 0.3 * cm
    under = (0.3 * cm + len(notes) * 0.28 * cm) if notes else 0.0
    side = _fit_table(c, cols, rows, TW, y - bottom - 0.3 * cm - under - 0.15 * cm)
    sbh = _box_h(SWD)
    side_need = 0.95 * cm + len(blocks) * (sbh + 0.08 * cm) + \
        ((-_totals_side(c, 0, 0, SWD, pr, items, draw=False) + 0.2 * cm) if money else 0)
    if side_need > y - bottom:
        side = None
    # the strip is the paper form staff know: leave it only when its type gets small
    use_side = side is not None and (strip is None or (
        strip["f"] < 7.5 and side["f"] > strip["f"] + 0.25))
    lay = side if use_side else strip
    if lay is None:
        return None
    if probe:
        return lay["f"]

    if not use_side:
        ty = _draw_table(c, MX, y, cols, rows, lay)
        sy = ty - 0.15 * cm
        if money:
            sy = _totals_strip(c, MX, sy - 0.15 * cm, W, pr, items)
        _sig_title(c, MX, sy - 0.3 * cm, w - MX)
        sy -= 0.36 * cm
        for txt, rgb in notes:
            c.setFont("Helvetica-Oblique", 6.8)
            c.setFillColorRGB(*rgb)
            c.drawString(MX, sy - 0.22 * cm, P._clip(c, txt, "Helvetica-Oblique", 6.8, W))
            sy -= 0.28 * cm
        sy -= 0.08 * cm
        for i, b in enumerate(blocks):
            col = i % per_row
            if col == 0 and i:
                sy -= _box_h(bw) + 0.1 * cm
            _draw_box(c, MX + col * (bw + 0.12 * cm), sy, bw, b)
    else:
        ty = _draw_table(c, MX, y, cols, rows, lay)
        ny = ty - 0.3 * cm
        c.setFont("Helvetica", 6.8)
        c.setFillColorRGB(*GREY)
        for txt, rgb in notes:
            c.setFont("Helvetica-Oblique", 6.8)
            c.setFillColorRGB(*rgb)
            c.drawString(MX, ny, P._clip(c, txt, "Helvetica-Oblique", 6.8, TW))
            ny -= 0.28 * cm
        sx = MX + TW + 0.3 * cm
        c.setFont("Helvetica-Bold", 8.5)
        c.setFillColorRGB(*INK)
        c.drawString(sx, y - 0.25 * cm, "Approval signatures")
        c.setFont("Helvetica", 6.2)
        c.setFillColorRGB(*GREY)
        ly = y - 0.52 * cm
        for ln in P._wrap_lines(c, "DOAM Table 5: P prepare · R review · A approve · E endorse",
                                "Helvetica", 6.2, SWD, 2):
            c.drawString(sx, ly, ln)
            ly -= 0.24 * cm
        sy = ly + 0.08 * cm
        for b in blocks:
            sy = _draw_box(c, sx, sy, SWD, b) - 0.08 * cm
        if money:
            _totals_side(c, sx, sy - 0.12 * cm, SWD, pr, items)
        # verify address once, under the table where the width is
        c.setFont("Helvetica", 6.5)
        c.setFillColorRGB(*GREY)
        c.drawRightString(MX + TW, ty - 0.3 * cm, _verify_line())
    c.setFillColorRGB(0, 0, 0)
    return lay["f"]


def pr_pdf(bundle, money=True):
    """ONE landscape A4 page at the largest line-item type that fits."""
    w, h = landscape(A4)
    buf = io.BytesIO()
    c = P._ar.wrap(canvas.Canvas(buf, pagesize=(w, h)))
    probe = P._ar.wrap(canvas.Canvas(io.BytesIO(), pagesize=(w, h)))
    if _body(probe, w, h, bundle, money, True) is not None:
        _body(c, w, h, bundle, money, False)
    else:
        # shortcut: absurd sizes (>~150 lines) fall back to the old uniform
        # shrink of the house form; upgrade if such requests ever exist.
        return P._pr_pdf_uniform(bundle, money=money)
    _footer(c, w)
    c.showPage()
    c.save()
    return buf.getvalue()
