"""Purchase requests are English only.

    python -m app.approvals.tests_english_only
"""
import os
import sys
import tempfile
from pathlib import Path


def _app():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    import config
    config.Config.DB_PATH = os.path.join(tempfile.mkdtemp(), "en.db")
    os.environ.pop("DATABASE_URL", None)
    from app import create_app
    return create_app()


def run():
    from werkzeug.datastructures import MultiDict
    from app.approvals.english_only import arabic_in_form
    ok = MultiDict([("title", "Repair forklift battery"), ("item[]", ""), ("item_id[]", ""),
                    ("spare_id[]", ""), ("description[]", "Battery 48V"), ("notes", "")])
    assert arabic_in_form(ok) == []
    bad = MultiDict([("title", "تصليح بطارية"), ("notes", "urgent"),
                     ("item[]", ""), ("item_id[]", ""), ("spare_id[]", ""), ("description[]", "Battery"),
                     ("item[]", ""), ("item_id[]", ""), ("spare_id[]", ""), ("description[]", "بطارية ٤٨ فولت")])
    assert arabic_in_form(bad) == ["Title", "Line 2 description"], arabic_in_form(bad)
    # An Arabic hidden item (copy / Request again / edit, linked or not) is replaced by
    # the English description when saved, so it passes; with no description it is refused.
    pick = MultiDict([("title", "Spare"), ("item[]", "SP-1 — ماكينة"), ("item_id[]", "5"),
                      ("spare_id[]", ""), ("description[]", "Needle")])
    assert arabic_in_form(pick) == []
    bare = MultiDict([("title", "Spare"), ("item[]", "SP-1 — ماكينة"), ("item_id[]", "5"),
                      ("spare_id[]", "7"), ("description[]", "")])
    assert arabic_in_form(bare) == ["Line 1 description"], arabic_in_form(bare)
    from app.routes.approvals import _parse_items
    assert _parse_items(pick)[0]["item"] == "SP-1 — Needle", _parse_items(pick)
    plain = MultiDict([("item[]", "زيت ماكينة"), ("description[]", "Machine oil")])
    assert _parse_items(plain)[0]["item"] == "Machine oil", _parse_items(plain)
    # The request-for picker's value is checked too (it can carry typed text).
    rf = MultiDict([("title", "Spare"), ("request_for", "ماكينة ٣"), ("request_for_free", ""),
                    ("item[]", ""), ("description[]", "Needle")])
    assert arabic_in_form(rf) == ["Request for"], arabic_in_form(rf)
    # PR-2026-000059: an old request's stored line supplier (hidden vendor[]) may be
    # Arabic; the requester never typed it, so it must not block the edit.
    kept = MultiDict([("title", "Spare"), ("item[]", "Needle"), ("item_id[]", ""),
                      ("spare_id[]", ""), ("description[]", "DBx1"), ("vendor[]", "شركة النيل")])
    assert arabic_in_form(kept) == [], arabic_in_form(kept)

    app = _app()
    from flask import g
    app.before_request(lambda: g.pop("user", None) and None)
    with app.app_context():
        from app.db import get_db
        c = get_db()
        admin = dict(c.execute("SELECT * FROM users WHERE role='super_admin' ORDER BY id LIMIT 1").fetchone())
        n0 = c.execute("SELECT COUNT(*) n FROM pr_requests").fetchone()["n"]
        c.close()
        cli = app.test_client()
        with cli.session_transaction() as s:
            s["uid"], s["ep"], s["_csrf_token"] = admin["id"], 0, "tok"
        r = cli.post("/procurement/new", data={"_csrf": "tok", "title": "طلب صيانة", "department": "IT",
                                               "expenditure_kind": "opex", "item[]": "", "description[]": "Cable",
                                               "qty[]": "1", "unit[]": "Pcs", "action": "draft"})
        assert r.status_code == 302 and r.location.endswith("/procurement/new"), (r.status_code, r.location)
        c = get_db()
        assert c.execute("SELECT COUNT(*) n FROM pr_requests").fetchone()["n"] == n0, "Arabic request was saved"
        c.close()
        html = cli.get("/procurement/new").get_data(as_text=True)
        assert "english-only.js" in html and "proc.en_only.note" in html
    print("english only: OK")


if __name__ == "__main__":
    run()
