"""
Deterministic unit tests for the SQLite->PostgreSQL translation shim.
These need no PostgreSQL server (pure string transforms), so they verify the
rewrites are correct even where psycopg2 / a live DB isn't available locally.
"""
import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402

from app import db  # noqa: E402
from app.db import translate_ddl, _translate_sql, _NO_ID_TABLES  # noqa: E402


def test_ddl_autoincrement_to_serial():
    out = translate_ddl("id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT", "pg")
    assert "SERIAL PRIMARY KEY" in out and "AUTOINCREMENT" not in out
    # sqlite dialect unchanged
    assert translate_ddl("id INTEGER PRIMARY KEY AUTOINCREMENT", "sqlite") == \
        "id INTEGER PRIMARY KEY AUTOINCREMENT"


def test_placeholders_and_insert_or_ignore():
    sql, was_ignore = _translate_sql("INSERT OR IGNORE INTO t (a,b) VALUES (?,?)")
    assert was_ignore is True
    assert sql == "INSERT INTO t (a,b) VALUES (%s,%s)"


def test_plain_select_placeholders():
    sql, was_ignore = _translate_sql("SELECT * FROM t WHERE a=? AND b=?")
    assert sql == "SELECT * FROM t WHERE a=%s AND b=%s" and was_ignore is False


def test_date_now():
    sql, _ = _translate_sql("SELECT 1 WHERE next_due < date('now')")
    assert "to_char((now() AT TIME ZONE 'UTC'), 'YYYY-MM-DD')" in sql
    assert "date('now')" not in sql


def test_datetime_now():
    sql, _ = _translate_sql("INSERT INTO t (created_at) VALUES (datetime('now'))")
    assert "to_char((now() AT TIME ZONE 'UTC'), 'YYYY-MM-DD HH24:MI:SS')" in sql


def test_date_now_with_interval_param():
    sql, _ = _translate_sql("SELECT 1 WHERE created_at >= date('now', ?)")
    assert "(%s)::interval" in sql and "to_char" in sql and "date('now'" not in sql


def test_settings_is_no_id_table():
    # mnt_settings has no `id` PK -> shim must NOT append RETURNING id
    assert "mnt_settings" in _NO_ID_TABLES


# Known gap, left on purpose (PROC-04b): listing proc_data_migrations would let a stuck
# migration grant proc_price_search to six saved roles on the next boot. Needs the owner's OK.
_KNOWN_NO_ID_GAPS = {"proc_data_migrations"}


def _tables_without_id(source):
    """Tables whose CREATE TABLE in this Python source has no `id` column.

    Walks the AST, not the text, so SQL split over adjacent string literals is seen whole;
    a {NAME} in an f-string is filled from the module's own string constants."""
    tree = ast.parse(source)
    consts = {t.id: n.value.value for n in tree.body if isinstance(n, ast.Assign)
              and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str)
              for t in n.targets if isinstance(t, ast.Name)}

    def text(n):
        if isinstance(n, ast.Constant):
            return n.value if isinstance(n.value, str) else ""
        if isinstance(n, ast.JoinedStr):
            return "".join(text(v) for v in n.values)
        if isinstance(n, ast.FormattedValue) and isinstance(n.value, ast.Name):
            return consts.get(n.value.id, "")
        if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add):
            return text(n.left) + text(n.right)
        return ""

    seen = {}
    for node in ast.walk(tree):
        sql = re.sub(r"--[^\n]*", "", text(node))
        for m in re.finditer(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)\s*\(", sql, re.I):
            depth, end = 1, m.end()
            while depth and end < len(sql):
                depth += {"(": 1, ")": -1}.get(sql[end], 0)
                end += 1
            # `or`: a fragment of a longer f-string / + chain must not hide the id found in the whole
            seen[m.group(1).lower()] = (seen.get(m.group(1).lower(), False)
                                        or bool(re.search(r"(?:^|,)\s*id\s", sql[m.end():end], re.I)))
    return {t for t, has_id in seen.items() if not has_id}


def test_scan_reads_split_and_formatted_ddl():
    src = ("COLS = 'id INTEGER PRIMARY KEY, n TEXT'\n"
           "x('CREATE TABLE IF NOT EXISTS split_t '\n  '(key TEXT PRIMARY KEY, n INTEGER)')\n"
           "x('CREATE TABLE plus_t ' + '(key TEXT PRIMARY KEY)')\n"
           "x(f'CREATE TABLE good_t ({COLS}, m TEXT)')\n"
           "x('CREATE TABLE ref_t (key TEXT, pr_id INTEGER)')\n")
    assert _tables_without_id(src) == {"split_t", "plus_t", "ref_t"}


def test_every_table_without_id_is_listed():
    """On PostgreSQL every INSERT gets RETURNING id unless the table is in _NO_ID_TABLES."""
    found = set()
    for f in (ROOT / "app").rglob("*.py"):
        if not f.name.startswith("tests_"):
            found |= _tables_without_id(f.read_text(encoding="utf-8-sig"))
    assert "proc_off_catalogue" in found and "mnt_settings" in found    # the scan sees something
    assert found - _NO_ID_TABLES == _KNOWN_NO_ID_GAPS


class _Cur:
    """Just enough cursor: the catalogue holds the given (table, column) pairs."""
    def __init__(self, *have):
        self.have, self.ran, self.hit = set(have), [], None

    def execute(self, sql, params=()):
        self.ran.append(sql)
        self.hit = (1,) if tuple(params) in self.have else None

    def fetchone(self):
        return self.hit

    def close(self):
        pass


def test_existing_column_is_refused_without_running_the_alter():
    """REL-01: the ALTER locks the whole table even when the column is already there."""
    errors = pytest.importorskip("psycopg2.errors")
    for ddl in ("ALTER TABLE users ADD COLUMN sig_png TEXT",
                "  alter table Users add column SIG_PNG text",
                'ALTER TABLE users ADD COLUMN "sig_png" TEXT'):
        cur = _Cur(("users", "sig_png"), ("Users", "sig_png"))      # to_regclass folds the table name
        with pytest.raises(errors.DuplicateColumn):
            db._refuse_existing_column(cur, ddl)
        assert len(cur.ran) == 1 and "pg_attribute" in cur.ran[0]
    for ddl in ("ALTER TABLE users ADD COLUMN sig_pn TEXT", "SELECT 1",
                "ALTER TABLE users ALTER COLUMN sig_png TYPE TEXT"):
        db._refuse_existing_column(_Cur(("users", "sig_png")), ddl)


def test_boot_report_separates_expected_retryable_and_other(monkeypatch):
    """REL-02: only a lock timeout / lost connection asks for another run."""
    errors = pytest.importorskip("psycopg2.errors")
    monkeypatch.setattr(db, "_is_pg", lambda: True)
    db._boot_failure(ValueError("outside init_db"))                  # no report open: nothing to do
    monkeypatch.setattr(db._BOOT, "report", {"failed": 0, "retry": False, "last": None}, raising=False)
    report = db._BOOT.report
    db._boot_failure(errors.DuplicateColumn("already exists"), "ALTER ...")
    assert (report["failed"], report["retry"]) == (0, False)
    bad = errors.UndefinedColumn("no such column")
    db._boot_failure(bad, "SELECT source FROM mnt_labour LIMIT 1")   # a probe, answered by the ALTER after it
    assert (report["failed"], report["retry"]) == (0, False)
    db._boot_failure(bad, "SELECT ...")
    db._boot_failure(bad)                                            # same error, caught again one level up
    assert (report["failed"], report["retry"]) == (1, False)
    db._boot_failure(errors.LockNotAvailable("lock timeout"), "ALTER ...")
    assert (report["failed"], report["retry"]) == (2, True)
