"""Overtime segmentation & multipliers (PF-005..007, BR-010..016).

Day window 07:00-17:00 -> x1.35; night (rest) -> x1.70; Friday/official
holiday -> x2.00 with NO day/night split and NO stacking (BR-014/016).
Segmentation is by actual minute boundaries so a mixed interval (e.g.
16:00-19:00) is split correctly.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .money import D, money
from .params import value
from .rates import hourly_rate


def hm(text: str) -> int:
    """'HH:MM' -> minutes since midnight."""
    h, m = text.split(":")
    return int(h) * 60 + int(m)


@dataclass
class OTSegment:
    start: int  # minutes since midnight (0..1440)
    end: int    # minutes since midnight; if end <= start the segment crosses midnight
    holiday: bool = False


def _pieces(seg: OTSegment) -> list[tuple[int, int]]:
    """Split a segment into non-wrapping [start, end) pieces. A night shift such
    as 22:00->02:00 (end <= start) becomes [1320,1440) + [0,120)."""
    if seg.end > seg.start:
        return [(seg.start, seg.end)]
    return [(seg.start, 1440), (0, seg.end)]  # crosses midnight


def _split_day_night(pieces: list[tuple[int, int]]) -> tuple[int, int]:
    """Return (day_minutes, night_minutes) across pieces. Day window = 07:00-17:00."""
    day_start = int(value("P-DAY-START"))
    day_end = int(value("P-DAY-END"))
    day = night = 0
    for start, end in pieces:
        for minute in range(start, end):
            if day_start <= minute < day_end:
                day += 1
            else:
                night += 1
    return day, night


def overtime_amount(basic_salary, segments: list[OTSegment]) -> Decimal:
    hourly = hourly_rate(basic_salary)
    f_day, f_night, f_hol = value("P-OT-DAY"), value("P-OT-NIGHT"), value("P-OT-HOLIDAY")
    total = D(0)
    for seg in segments:
        pieces = _pieces(seg)
        minutes = sum(e - s for s, e in pieces)
        if seg.holiday:
            total += (D(minutes) / D(60)) * hourly * f_hol
        else:
            day_min, night_min = _split_day_night(pieces)
            total += (D(day_min) / D(60)) * hourly * f_day
            total += (D(night_min) / D(60)) * hourly * f_night
    return money(total, 2)
