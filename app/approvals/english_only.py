"""Purchase requests are written in English only.

The request is read by buyers, suppliers (RFQ / PO PDFs) and auditors, so every
free-text field the requester types must be English. Catalogue items keep their
master name (the requester did not type it), and the pickers (department,
machine/line, unit) are not free text.
"""
from app.approvals.arabic_pdf import has_arabic

# Header fields a requester types, with the label used in the refusal.
_HEADER = (("title", "Title"), ("request_for_free", "Request for"), ("request_for", "Request for"),
           ("vendor", "Suggested vendor"),
           ("notes", "Notes"), ("so_no", "Sales order"), ("forecast_ref", "Forecast ref"),
           ("cost_center", "Cost centre"), ("asset_code", "Asset code"))
# Line fields. item[] is a hidden box (a copy, Request-again or edit refills it, link
# or not): an Arabic one is replaced by the line's English description when saved
# (routes._parse_items), so it only counts when the line has no description.
# vendor[] is NOT checked: a hidden field carrying the supplier Purchasing stored on
# the line (an edit/copy of an old request), not text the requester typed.
_LINE = (("description[]", "description"), ("item_notes[]", "notes"))


def code_head(name):
    """The "CODE" of a "CODE — name" line, when that code has no Arabic; else ""."""
    head, sep, _ = (name or "").partition(" — ")
    return head.strip() if sep and head.strip() and not has_arabic(head) else ""


def arabic_in_form(form):
    """Labels of the fields holding Arabic text, e.g. ["Title", "Line 2 description"]."""
    bad = list(dict.fromkeys(label for key, label in _HEADER if has_arabic(form.get(key, ""))))
    descs = form.getlist("description[]")
    for i, name in enumerate(form.getlist("item[]")):
        if has_arabic(name) and not (descs[i].strip() if i < len(descs) else ""):
            bad.append("Line %d description" % (i + 1))   # item[] is hidden: the fix is typing one
    for key, label in _LINE:
        for i, v in enumerate(form.getlist(key)):
            if has_arabic(v):
                bad.append("Line %d %s" % (i + 1, label))
    return list(dict.fromkeys(bad))


REFUSAL = "Write the request in English only. Arabic text is not accepted in: "
