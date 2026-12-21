"""Route + store + jobs tests for BI, against an isolated temp DB so the real
platform.db is never touched."""
import io

import pytest

from _support import login_admin, login_as, get_csrf


@pytest.fixture()
def bi(tmp_path, monkeypatch):
    from config import Config
    monkeypatch.setattr(Config, "DB_PATH", tmp_path / "bi.db")
    monkeypatch.setattr(Config, "DATABASE_URL", "")
    import app.services.bi.store as store
    store._CACHE.clear()
    from app import create_app
    a = create_app()
    a.config["TESTING"] = True
    c = a.test_client()
    login_admin(c)
    return a, c


def _upload(c, text=b"City,Sales,Date\nNY,100,2026-01-01\nLA,200,2026-02-01\nSF,150,2026-03-01\nNY,120,2026-04-01\n"):
    tok = get_csrf(c)
    return c.post("/bi/upload", data={"file": (io.BytesIO(text), "s.csv")},
                  content_type="multipart/form-data", headers={"X-CSRF-Token": tok}), tok


def test_upload_and_dataset_page(bi):
    a, c = bi
    r, tok = _upload(c)
    assert r.status_code == 200
    dsid = r.get_json()["dataset_id"]
    assert c.get(f"/bi/dataset/{dsid}").status_code == 200


def test_upload_rejects_bad_type(bi):
    a, c = bi
    tok = get_csrf(c)
    r = c.post("/bi/upload", data={"file": (io.BytesIO(b"x"), "x.exe")},
               content_type="multipart/form-data", headers={"X-CSRF-Token": tok})
    assert r.status_code == 400


def test_sample_and_apis(bi):
    a, c = bi
    tok = get_csrf(c)
    r = c.post("/bi/sample", headers={"X-CSRF-Token": tok})
    dsid = r.get_json()["dataset_id"]
    # auto dashboard
    meta = c.get(f"/bi/api/dataset/{dsid}").get_json()
    assert meta["dashboard"]["kpis"] and meta["dashboard"]["charts"]
    # insights localised
    for lang in ("en", "ar", "tr"):
        ins = c.get(f"/bi/api/dataset/{dsid}/insights?lang={lang}").get_json()["insights"]
        assert ins
    # a chart
    ch = meta["dashboard"]["charts"][0]
    cd = c.post(f"/bi/api/dataset/{dsid}/chart", json={"spec": ch, "filters": []},
                headers={"X-CSRF-Token": tok}).get_json()
    assert "kind" in cd
    # kpis under a filter
    k = c.post(f"/bi/api/dataset/{dsid}/kpis",
               json={"kpis": meta["dashboard"]["kpis"], "filters": [{"column": "Region", "op": "=", "value": "North"}]},
               headers={"X-CSRF-Token": tok}).get_json()
    assert "kpis" in k
    # smart search
    q = c.post(f"/bi/api/dataset/{dsid}/query", json={"q": "top 3 product by revenue"},
               headers={"X-CSRF-Token": tok}).get_json()
    assert q["matched"] is True


def test_save_pin_and_view_dashboard(bi):
    a, c = bi
    r, tok = _upload(c)
    dsid = r.get_json()["dataset_id"]
    meta = c.get(f"/bi/api/dataset/{dsid}").get_json()
    saved = c.post("/bi/dashboard/save", json={"dataset_id": dsid, "name": "D1", "spec": meta["dashboard"]},
                   headers={"X-CSRF-Token": tok}).get_json()
    did = saved["id"]
    assert c.get(f"/bi/dashboard/{did}").status_code == 200
    assert c.post(f"/bi/dashboard/{did}/pin", json={"pinned": True}, headers={"X-CSRF-Token": tok}).get_json()["ok"]


def test_exports(bi):
    a, c = bi
    r, tok = _upload(c)
    dsid = r.get_json()["dataset_id"]
    xr = c.get(f"/bi/export/{dsid}.xlsx")
    assert xr.status_code == 200 and len(xr.data) > 500
    pr = c.get(f"/bi/export/{dsid}.pdf")
    assert pr.status_code == 200 and pr.data[:4] == b"%PDF"


def test_alert_fires_into_notifications(bi):
    a, c = bi
    r, tok = _upload(c)
    dsid = r.get_json()["dataset_id"]
    c.post("/bi/alert", json={"dataset_id": dsid, "column_name": "Sales", "agg": "sum",
                              "op": ">", "threshold": 1}, headers={"X-CSRF-Token": tok})
    from app.services.bi import jobs
    with a.app_context():
        n = jobs.evaluate_alerts()
        assert n == 1
        from app.db import get_db
        conn = get_db()
        row = conn.execute("SELECT COUNT(*) c FROM notifications WHERE module='bi'").fetchone()
        conn.close()
        assert row["c"] >= 1
        # second run: no duplicate (still breach, no fresh transition)
        assert jobs.evaluate_alerts() == 0


def test_jobs_run_requires_auth(bi):
    a, c = bi
    # admin session -> allowed
    r = c.post("/bi/jobs/run", headers={"X-CSRF-Token": get_csrf(c)})
    assert r.status_code == 200
    # anonymous -> 403
    anon = a.test_client()
    r2 = anon.post("/bi/jobs/run")
    assert r2.status_code in (400, 403)  # 400 if CSRF gate hits first, 403 otherwise


def test_export_xlsx_sanitizes_formula_injection(bi):
    a, c = bi
    tok = get_csrf(c)
    payload = b"Name,Note\nAcme,=HYPERLINK(1)\nBeta,+danger\n"
    r = c.post("/bi/upload", data={"file": (io.BytesIO(payload), "f.csv")},
               content_type="multipart/form-data", headers={"X-CSRF-Token": tok})
    dsid = r.get_json()["dataset_id"]
    xr = c.get(f"/bi/export/{dsid}.xlsx")
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(xr.data))
    vals = [cell.value for row in wb["Data"].iter_rows() for cell in row]
    # formula-triggering cells are neutralised with a leading quote
    assert "'=HYPERLINK(1)" in vals
    assert "'+danger" in vals


def test_store_owner_scoping(bi):
    a, c = bi
    with a.app_context():
        from app.services.bi import store
        prof = {"columns": [], "n_rows": 1}
        qual = {"score": 100, "issues": []}
        store.save_dataset("A", "a.csv", "upload", ["x"], [[1]], prof, qual, "alice")
        store.save_dataset("B", "b.csv", "upload", ["x"], [[1]], prof, qual, "bob")
        alice = [d["name"] for d in store.list_datasets(owner="alice")]
        everyone = [d["name"] for d in store.list_datasets()]
        assert "A" in alice and "B" not in alice        # scoped
        assert "A" in everyone and "B" in everyone       # admin/all view


def test_save_rejects_unsafe_chart_id(bi):
    a, c = bi
    r, tok = _upload(c)
    dsid = r.get_json()["dataset_id"]
    bad = {"name": "X", "kpis": [], "charts": [{"id": '" onmouseover=alert(1) x="', "type": "bar"}]}
    r = c.post("/bi/dashboard/save", json={"dataset_id": dsid, "spec": bad},
               headers={"X-CSRF-Token": tok})
    assert r.status_code == 400
    # the client escape also covers dashboards stored before the server check
    from pathlib import Path
    js = (Path(__file__).resolve().parent.parent / "app/static/js/bi.js").read_text(encoding="utf-8")
    assert '.replace(/"/g, "&quot;")' in js


def _admin_objects(a, c):
    """As admin: a dataset, a saved dashboard, an alert and a digest."""
    from config import Config
    from app.db import get_db
    with a.app_context():
        conn = get_db()
        conn.execute("UPDATE users SET email=? WHERE username=?", ("bi-admin@platform.test", Config.ADMIN_USER))
        conn.commit()
        conn.close()
    r, tok = _upload(c)
    dsid = r.get_json()["dataset_id"]
    spec = c.get(f"/bi/api/dataset/{dsid}").get_json()["dashboard"]
    did = c.post("/bi/dashboard/save", json={"dataset_id": dsid, "name": "D", "spec": spec},
                 headers={"X-CSRF-Token": tok}).get_json()["id"]
    aid = c.post("/bi/alert", json={"dataset_id": dsid, "column_name": "Sales", "op": ">", "threshold": 1},
                 headers={"X-CSRF-Token": tok}).get_json()["id"]
    dg = c.post("/bi/digest", json={"dashboard_id": did, "recipients": "x@outside.example, BI-Admin@platform.test"},
                headers={"X-CSRF-Token": tok})
    assert dg.status_code == 200
    return dsid, did, aid, dg.get_json()["id"], spec


def test_non_owner_cannot_reach_others_bi_objects(bi):
    a, c = bi
    dsid, did, aid, dgid, spec = _admin_objects(a, c)
    # normal_user is procurement-only and never reaches /bi; take a non-admin who does
    login_as(c, a, "production_manager")
    tok = get_csrf(c)
    h = {"X-CSRF-Token": tok}
    assert c.get(f"/bi/dashboard/{did}").status_code == 403
    assert c.post("/bi/dashboard/save", json={"dash_id": did, "spec": spec}, headers=h).status_code == 403
    assert c.post(f"/bi/dashboard/{did}/pin", json={"pinned": True}, headers=h).status_code == 403
    assert c.post(f"/bi/dashboard/{did}/delete", headers=h).status_code == 403
    assert c.get(f"/bi/api/dataset/{dsid}/alerts").status_code == 403
    assert c.post("/bi/alert", json={"dataset_id": dsid, "column_name": "Sales"}, headers=h).status_code == 403
    assert c.post(f"/bi/alert/{aid}/delete", headers=h).status_code == 403
    assert c.post("/bi/digest", json={"dashboard_id": did, "recipients": "a@b.c"}, headers=h).status_code == 403
    assert c.post(f"/bi/digest/{dgid}/send", headers=h).status_code == 403
    assert c.post(f"/bi/digest/{dgid}/delete", headers=h).status_code == 403
    # the admin still reaches everything
    login_admin(c)
    assert c.get(f"/bi/dashboard/{did}").status_code == 200


def test_digest_only_mails_platform_users(bi, monkeypatch):
    a, c = bi
    dsid, did, aid, dgid, spec = _admin_objects(a, c)
    from app.services.bi import jobs, store
    sent = {}
    monkeypatch.setattr(jobs, "_send_email_to", lambda to, subj, body: sent.setdefault("to", to) and True)
    with a.app_context():
        # a digest stored before the rule, still holding an outside address
        old = store.create_digest(did, "x@outside.example,bi-admin@platform.test", "weekly", "admin")
        assert jobs.send_digest(old)
    assert sent["to"] == ["bi-admin@platform.test"]
    tok = get_csrf(c)
    r = c.post("/bi/digest", json={"dashboard_id": did, "recipients": "x@outside.example"},
               headers={"X-CSRF-Token": tok})
    assert r.status_code == 400


def test_jobs_skip_rows_that_cross_owners(bi, monkeypatch):
    """Rows made before the route checks (non-admin on someone else's data)
    must not be sent or evaluated by the background jobs."""
    a, c = bi
    dsid, did, aid, dgid, spec = _admin_objects(a, c)
    from _support import ensure_user
    from app.services.bi import jobs, store
    ensure_user(a, "t_production_manager", "production_manager")
    monkeypatch.setattr(jobs, "_send_email_to", lambda to, subj, body: True)
    with a.app_context():
        assert jobs.send_digest(dgid)                    # admin's own digest still goes
        bad = store.create_digest(did, "bi-admin@platform.test", "weekly", "t_production_manager")
        assert not jobs.send_digest(bad)
        al = store.create_alert("x", dsid, "Sales", "sum", ">", 1, "t_production_manager")
        jobs.evaluate_alerts()
        states = {x["id"]: x["last_state"] for x in store.list_alerts(dsid)}
        assert states[aid] == "breach" and states[al] != "breach"
