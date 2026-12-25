"""Punch sources: the device adapter interface, the ZKTeco adapter (with a mock mode), the
token API, file import. They all end in ingest(), idempotent on (device, device user, instant).

Render cannot reach the factory network, so production punches arrive from an on-prem agent
(POST /hr/api/punches) or a file; ZKTecoAdapter.fetch() is for that agent / an on-prem copy.
A device's local time is Cairo wall clock; it is stored as naive UTC.
"""
import os
from datetime import datetime, timedelta, timezone

from app.db import utcnow
from app.hrm.dbx import bulk_insert
from config import Config
from app.timefmt import TZ

from .engine import local_to_utc

_FMT = "%Y-%m-%d %H:%M:%S"
MAX_ROWS = 20000          # one agent post (the API refuses more); a file or a device pull has no limit


class DeviceAdapter:
    """Interface: fetch(device, since) -> [(device_user str, local naive datetime)]."""
    def fetch(self, device, since=None):
        raise NotImplementedError


class ZKTecoAdapter(DeviceAdapter):
    """pyzk (`zk` package) on a reachable device (the default). mock=True (or TC_HRM_ZK_MODE=mock,
    honoured only outside production) returns a deterministic synthetic day for the device's
    mapped users instead — no network. Never the default: it would write fabricated days."""
    def __init__(self, mock=None, mapped_users=()):
        mode = (os.environ.get("TC_HRM_ZK_MODE") or "device").strip().lower()
        if Config.IS_PRODUCTION:
            mode, mock = "device", False
        self.mock = (mode == "mock") if mock is None else mock
        self.mapped_users = list(mapped_users)

    def fetch(self, device, since=None):
        if self.mock:
            return self._mock(since)
        from zk import ZK                      # optional dependency, only on the on-prem agent
        conn = ZK(device["host"], port=int(device.get("port") or 4370), timeout=10).connect()
        try:
            return [(str(a.user_id), a.timestamp) for a in conn.get_attendance()
                    if since is None or a.timestamp >= since]
        finally:
            conn.disconnect()

    def _mock(self, since):
        """Yesterday 07:5x in / 17:0x out for every mapped user (synthetic, repeatable)."""
        day = (since or datetime.now(TZ).replace(tzinfo=None) - timedelta(days=1)).date()
        out = []
        for i, u in enumerate(sorted(self.mapped_users)):
            out.append((u, datetime(day.year, day.month, day.day, 7, 50 + i % 10)))
            out.append((u, datetime(day.year, day.month, day.day, 17, i % 10)))
        return out


def parse_ts(v):
    """Device / file / API time -> naive UTC text. Text with an offset (ISO 'Z' / '+02:00') is
    taken as given; a bare time is Cairo wall clock."""
    if isinstance(v, datetime):
        dt = v
    else:
        s = str(v or "").strip().replace("T", " ")
        if not s:
            raise ValueError("empty")
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = None
        for f in ("%Y-%m-%d %H:%M:%S%z", "%Y-%m-%d %H:%M%z", _FMT, "%Y-%m-%d %H:%M",
                  "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M"):
            try:
                dt = datetime.strptime(s, f)
                break
            except ValueError:
                continue
        if dt is None:
            raise ValueError(s)
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).strftime(_FMT)
    return local_to_utc(dt)


def mapping(conn, device_id):
    """{clock user: employee id}. The fingerprint number on the employee file is enough when one active
    person only has it; what HR mapped by hand on this device wins, so another clock may use the same
    numbers for other people."""
    hand = {r["device_user"]: r["employee_id"] for r in conn.execute(
        "SELECT device_user, employee_id FROM hrm_device_users WHERE device_id=?", (device_id,)).fetchall()}
    known, by_no = set(hand.values()), {}
    for r in conn.execute("SELECT id, fingerprint_id FROM prob_employees WHERE COALESCE(is_deleted,0)=0 "
                          "AND COALESCE(fingerprint_id,'')<>'' AND COALESCE(active,1)=1 "
                          "AND COALESCE(employment_status,'active') NOT IN ('exited','draft')").fetchall():
        by_no.setdefault(str(r["fingerprint_id"]).strip()[:40], []).append(r["id"])
    return {**{no: ids[0] for no, ids in by_no.items() if no and len(ids) == 1 and ids[0] not in known}, **hand}


def link_waiting(conn, device_id, users=None):
    """Punches stored before their clock user was known, whose number now belongs to somebody: link
    them. -> {(employee id, ts)} for the days to rebuild."""
    users = mapping(conn, device_id) if users is None else users
    who = [r["device_user"] for r in conn.execute(
        "SELECT DISTINCT device_user FROM hrm_punches WHERE device_id=? AND employee_id IS NULL",
        (device_id,)).fetchall() if users.get(r["device_user"])]
    out = set()
    for i in range(0, len(who), 300):
        part = who[i:i + 300]
        out |= {(r["employee_id"], r["ts"]) for r in conn.execute(
            f"UPDATE hrm_punches SET employee_id=CASE device_user {'WHEN ? THEN ? ' * len(part)}END WHERE device_id=? "
            f"AND employee_id IS NULL AND device_user IN ({','.join('?' * len(part))}) RETURNING employee_id, ts",
            [v for u in part for v in (u, users[u])] + [device_id] + part).fetchall()}
    return out


def ingest(conn, device, rows, source, by=None, filename=None):
    """rows: [(device_user, ts)]. -> batch counts. A duplicate is skipped (unique key), an
    unmapped user is stored with no employee and linked once HR maps it, a bad row is counted."""
    now = utcnow()
    cur = conn.execute("INSERT INTO hrm_punch_batches (source, device_id, filename, created_by, created_at) "
                       "VALUES (?,?,?,?,?)", (source, device["id"], filename, by, now))
    bid = cur.lastrowid
    users = mapping(conn, device["id"])
    c = {"batch_id": bid, "rows_total": 0, "inserted": 0, "duplicates": 0, "unmapped": 0, "rejected": 0,
         "days": set()}
    good = []
    for du, ts in rows:
        c["rows_total"] += 1
        du = str(du or "").strip()[:40]
        try:
            u = parse_ts(ts)
        except (ValueError, TypeError):
            c["rejected"] += 1
            continue
        if not du:
            c["rejected"] += 1
            continue
        good.append((device["id"], du, users.get(du), u, source, bid, now))
    # chunked: one round trip per chunk, not per punch; a duplicate (ux_hrm_punch) returns no row
    new = bulk_insert(conn, "hrm_punches", ("device_id", "device_user", "employee_id", "ts", "source", "batch_id",
                                            "created_at"), good, "ON CONFLICT DO NOTHING RETURNING device_user, ts")
    c["inserted"], c["duplicates"] = len(new), len(good) - len(new)
    for r in new:
        emp = users.get(r["device_user"])
        if emp is None:
            c["unmapped"] += 1
        else:
            c["days"].add((emp, r["ts"]))
    c["days"] |= link_waiting(conn, device["id"], users)
    conn.execute("UPDATE hrm_punch_batches SET rows_total=?, inserted=?, duplicates=?, unmapped=?, rejected=? "
                 "WHERE id=?", (c["rows_total"], c["inserted"], c["duplicates"], c["unmapped"], c["rejected"], bid))
    conn.execute("UPDATE hrm_devices SET last_sync_at=? WHERE id=?", (now, device["id"]))
    return c


def map_user(conn, device_id, device_user, employee_id, by=None):
    """Map (or re-map) a device user and link that user's stored punches to the employee."""
    du = str(device_user or "").strip()[:40]
    if not du:
        return False
    row = conn.execute("SELECT id FROM hrm_device_users WHERE device_id=? AND device_user=?", (device_id, du)).fetchone()
    if row:
        conn.execute("UPDATE hrm_device_users SET employee_id=? WHERE id=?", (employee_id, row["id"]))
    else:
        conn.execute("INSERT INTO hrm_device_users (device_id, device_user, employee_id, created_by, created_at) "
                     "VALUES (?,?,?,?,?)", (device_id, du, employee_id, by, utcnow()))
    conn.execute("UPDATE hrm_punches SET employee_id=? WHERE device_id=? AND device_user=?",
                 (employee_id, device_id, du))
    return True


def rows_from_grid(grid):
    """An uploaded table -> [(device_user, ts)]. Header names are matched loosely:
    user / user_id / enroll / badge / code, and time / timestamp / datetime (or date + time)."""
    if not grid:
        return []
    head = [str(h or "").strip().lower() for h in grid[0]]

    def col(*names):
        for i, h in enumerate(head):
            if any(n in h for n in names):
                return i
        return None
    iu = col("user", "enroll", "badge", "card", "code", "id")
    it = col("timestamp", "datetime", "punch", "time")
    idt = col("date")
    if iu is None or (it is None and idt is None):
        return None
    out = []
    for r in grid[1:]:
        if not any(str(x or "").strip() for x in r):
            continue
        get = (lambda i: str(r[i]).strip() if i is not None and i < len(r) and r[i] is not None else "")
        ts = get(it)
        if idt is not None and it is not None and idt != it and len(ts) <= 8:   # separate date + time columns
            ts = f"{get(idt)[:10]} {ts}"
        out.append((get(iu), ts))
    return out
