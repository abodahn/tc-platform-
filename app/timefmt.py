"""Stored timestamps are UTC ("YYYY-MM-DD HH:MM:SS", from datetime.now(timezone.utc)).
People read them in the company's clock (Config.TC_TZ). `local()` is the one place
that turns the first into the second; templates use it as the `lt` filter.

A date-only value ("2026-11-29") is a calendar date, not an instant, and is
returned unchanged, as is anything that does not parse - never a 500 over a label.
"""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from config import Config

try:
    TZ = ZoneInfo(Config.TC_TZ)
except Exception:          # host with no IANA database: Egypt winter time, no DST
    TZ = timezone(timedelta(hours=2))

_FMT = "%Y-%m-%d %H:%M:%S"


SUFFIX = " CLT"      # Cairo Local Time: the owner wants every shown time labelled (2026-11-29)


def local(value, n=None, clt=True):
    """UTC timestamp (str or datetime) -> the same text in company time + " CLT".
    `n` slices the time part first (16 = "YYYY-MM-DD HH:MM"), like the templates' [:16].
    clt=False: no label (a value parsed again by code, e.g. JS new Date())."""
    if value is None or value == "":
        return ""
    if isinstance(value, datetime):
        dt = value
    else:
        s = str(value).strip()
        if len(s) < 16 or s[10] not in " T":       # a date, or not a timestamp at all
            return s[:n] if n else s
        try:
            dt = datetime.strptime(s[:19].replace("T", " ") if len(s) >= 19 else s[:16].replace("T", " ") + ":00", _FMT)
        except ValueError:
            return s[:n] if n else s
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    out = dt.astimezone(TZ).strftime(_FMT)
    out = out[:n] if n else out
    return out + (SUFFIX if clt and len(out) > 10 else "")   # a date alone carries no clock label


def now_local():
    return datetime.now(TZ)
