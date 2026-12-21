"""POST /api/integrations/sync hardening (launch fix PLT-01).

The route takes credentials in the JSON body, so it must use the same account
lockout as /login, answer one refusal for every failure (no password oracle),
be rate limited, and only accept the quick-tunnel URLs GO_ONLINE.ps1 makes.
"""
import pytest

from app.db import get_db
from _support import ensure_user

URL = "/api/integrations/sync"
PW = "Tc@12345"


@pytest.fixture()
def app(tmp_path, monkeypatch):
    # Own SQLite file: never touch a DATABASE_URL the shell may have set.
    from config import Config
    monkeypatch.setattr(Config, "DB_PATH", tmp_path / "sync.db")
    monkeypatch.setattr(Config, "DATABASE_URL", "")
    from app import create_app
    a = create_app()
    a.config["TESTING"] = True
    return a


def _reset(app):
    with app.app_context():
        conn = get_db()
        try:
            conn.execute("DELETE FROM auth_ratelimit WHERE bucket='sync:all'")
            conn.execute("UPDATE users SET failed_login_count=0, locked_until=NULL "
                         "WHERE username IN ('sync_admin','sync_plain')")
            conn.commit()
        finally:
            conn.close()


def _one(app, sql, args=()):
    with app.app_context():
        conn = get_db()
        try:
            return conn.execute(sql, args).fetchone()
        finally:
            conn.close()


@pytest.fixture()
def sync(app, client):
    ensure_user(app, "sync_admin", "it_manager", PW)
    ensure_user(app, "sync_plain", "normal_user", PW)
    _reset(app)
    yield lambda user, pw, systems=None: client.post(
        URL, json={"username": user, "password": pw, "systems": systems or {}})
    _reset(app)


def test_lockout_applies(app, sync):
    for _ in range(4):
        assert sync("sync_admin", "wrong-guess").status_code == 401
    r = sync("sync_admin", PW)
    assert r.status_code == 401
    assert _one(app, "SELECT locked_until FROM users WHERE username='sync_admin'")["locked_until"]


def test_no_permission_looks_like_wrong_password(sync):
    wrong = sync("sync_plain", "wrong-guess")
    right = sync("sync_plain", PW)
    assert right.status_code == wrong.status_code == 401
    assert right.get_json() == wrong.get_json()


def test_only_trycloudflare_urls_are_saved(app, sync):
    before = _one(app, "SELECT base_url FROM systems WHERE key='itsm'")["base_url"]
    r = sync("sync_admin", PW, {"itsm": "https://evil.example.com"})
    assert r.status_code == 200 and r.get_json()["updated"] == []
    assert _one(app, "SELECT base_url FROM systems WHERE key='itsm'")["base_url"] == before

    r = sync("sync_admin", PW, {"itsm": "https://abc-def.trycloudflare.com/"})
    assert r.get_json()["updated"] == ["itsm"]
    assert _one(app, "SELECT base_url FROM systems WHERE key='itsm'")["base_url"] == \
        "https://abc-def.trycloudflare.com"


def test_rate_limited_after_60(sync):
    for _ in range(60):
        assert sync("nobody-here", "x").status_code == 401
    assert sync("sync_admin", PW).status_code == 429
