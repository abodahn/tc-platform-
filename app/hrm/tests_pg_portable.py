"""HR SQL stays portable between SQLite (tests, on-prem) and PostgreSQL (cloud).

    python -m app.hrm.tests_pg_portable

Greps the HR code for constructs that were fixed once and must not come back, and checks the
shared bulk_insert helper on a throw-away SQLite DB.
"""
import inspect
import re
import sqlite3
import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

FAIL = []
ROOT = Path(__file__).resolve().parents[2]

# (label, regex) -- each matched against every HR source file (tests excluded)
FORBIDDEN = [
    ("bound flag with no comparison ('OR ?)' / 'AND ?)'); write '? = 1'", r"(?:\bOR|(?<!BETWEEN \? )\bAND)\s+\?\s*\)"),
    ("IIF() is SQLite-only; use CASE", r"\bIIF\s*\("),
    ("INSERT OR REPLACE / REPLACE INTO is SQLite-only", r"INSERT\s+OR\s+REPLACE|\bREPLACE\s+INTO\b"),
    ("INSERT OR IGNORE with RETURNING: the PG shim appends ON CONFLICT after it",
     r"INSERT\s+OR\s+IGNORE[^\"']*RETURNING"),
    # NULL ordering differs (SQLite: NULLs first in ASC, PostgreSQL: last) -- the fixed sites
    ("grade level is nullable: ORDER BY COALESCE(level, -1)", r"ORDER BY (?:\w+\.)?level\s*,"),
    ("bank valid_from is nullable: order on COALESCE(valid_from,'')", r"ORDER BY valid_from DESC"),
    ("leg_time is nullable: COALESCE(leg_time, '')", r"ORDER BY leg_date, leg_time"),
    ("qualification year is nullable: 'year IS NULL, year DESC'", r"ORDER BY year DESC"),
    ("enrolment due_date is nullable: make the NULL position explicit", r"ORDER BY n\.due_date LIMIT"),
    ("section is nullable: 's.name_en IS NOT NULL, s.name_en'", r"ORDER BY d\.name_en, s\.name_en, j\.name_en"),
    ("roll-call names are nullable: COALESCE them", r"e\.employee_name, u\.full_name\""),
    ("hrm_safety_incidents has lost_days, not lost_time_days", r"lost_time_days"),
]
# row-by-row executemany is one PG round trip per row; bulk_insert does one per chunk
EXECUTEMANY_OK = {"app/hrm/payroll/advances.py"}      # a handful of instalments per advance


def check(label, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + label + ("" if cond else f"  {detail}"))
    if not cond:
        FAIL.append(label)


def _files():
    out = [p for p in (ROOT / "app" / "hrm").rglob("*.py") if not p.name.startswith("tests_")]
    out += [p for p in (ROOT / "app" / "routes").glob("hrm*.py")]
    return out


def run():
    files = _files()
    check("HR sources found", len(files) > 50, len(files))
    for label, pat in FORBIDDEN:
        rx = re.compile(pat, re.I)
        hits = [f"{p.relative_to(ROOT).as_posix()}:{i}" for p in files
                for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1) if rx.search(line)]
        check(label, not hits, hits[:5])
    many = [p.relative_to(ROOT).as_posix() for p in files if ".executemany(" in p.read_text(encoding="utf-8")]
    check("no row-by-row executemany in HR hot paths", set(many) <= EXECUTEMANY_OK, many)

    sys.path.insert(0, str(ROOT))
    from app.hrm.perf import services as P
    check("_file_needs does not swallow SQL errors (PG has already rolled back)",
          "except" not in inspect.getsource(P._file_needs))

    from app.hrm.dbx import bulk_insert
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY AUTOINCREMENT, a TEXT, b TEXT, n INTEGER)")
    c.execute("CREATE UNIQUE INDEX ux_t ON t(a, b)")
    rows = [("u%d" % (i % 700), "x", i) for i in range(1000)]      # 300 repeats, several chunks
    new = bulk_insert(c, "t", ("a", "b", "n"), rows, "ON CONFLICT DO NOTHING RETURNING a, b")
    check("bulk_insert: RETURNING gives only the new rows across chunks", len(new) == 700, len(new))
    check("bulk_insert: duplicates skipped", c.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 700)
    again = bulk_insert(c, "t", ("a", "b", "n"), rows[:5], "ON CONFLICT DO NOTHING RETURNING a, b")
    check("bulk_insert: a repeat upload inserts nothing", again == [])
    check("bulk_insert: no rows, no statement", bulk_insert(c, "t", ("a", "b", "n"), []) == [])
    bulk_insert(c, "t", ("a", "b", "n"), [("z", "z", 1)])
    check("bulk_insert: plain insert", c.execute("SELECT n FROM t WHERE a='z'").fetchone()[0] == 1)

    print("\n" + ("ALL OK" if not FAIL else f"{len(FAIL)} FAILED: {FAIL}"))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(run())
