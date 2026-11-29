# -*- coding: utf-8 -*-
"""Stored UTC -> company clock (app.timefmt.local, the `lt` filter).
    python -m app.tests_timefmt
"""
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.timefmt import local as _l  # noqa: E402


def local(v, n=None):
    return _l(v, n, clt=False)
from config import Config  # noqa: E402

PASS, FAIL = [], []


def ok(label, cond, extra=""):
    (PASS if cond else FAIL).append(label)
    print(("  PASS  " if cond else "  FAIL  ") + label + ((" | " + str(extra)) if extra else ""))


def main():
    ok("the company clock is Cairo by default", Config.TC_TZ == "Africa/Cairo", Config.TC_TZ)
    ok("winter: UTC+2", local("2026-11-29 10:05:33") == "2026-11-29 12:05:33", local("2026-11-29 10:05:33"))
    ok("summer (Egypt DST): UTC+3", local("2026-07-01 10:00:00") == "2026-07-01 13:00:00", local("2026-07-01 10:00:00"))
    ok("n slices like [:16]", local("2026-11-29 10:05:33", 16) == "2026-11-29 12:05")
    ok("crosses midnight into the next day", local("2026-11-29 22:30:00", 16) == "2026-11-30 00:30")
    ok("ISO with T/Z", local("2026-11-29T22:30:00Z", 16) == "2026-11-30 00:30")
    ok("a 16-char stamp", local("2026-11-29 10:05", 16) == "2026-11-29 12:05")
    ok("a date stays a date", local("2026-11-29") == "2026-11-29")
    ok("None / empty -> ''", local(None) == "" and local("") == "")
    ok("garbage unchanged", local("not a time at all!") == "not a time at all!")
    ok("aware datetime", local(datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc), 16) == "2026-11-29 12:00")
    ok("labelled CLT by default", _l("2026-11-29 10:05:33", 16) == "2026-11-29 12:05 CLT", _l("2026-11-29 10:05:33", 16))
    ok("a timestamp cut to its date gets no label", _l("2026-11-29 22:30:00", 10) == "2026-11-30")
    ok("a date gets no label", _l("2026-11-29") == "2026-11-29")
    print("%d/%d passed" % (len(PASS), len(PASS) + len(FAIL)))
    if FAIL:
        print("FAILED:", FAIL)
        sys.exit(1)


if __name__ == "__main__":
    main()
