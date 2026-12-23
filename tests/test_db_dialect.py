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
