"""On-prem punch agent (HR time & attendance, plan decision 14).

Render cannot reach the factory network, so this runs on a machine that can see the ZKTeco
clocks (the on-prem VM) and pushes their punches to the cloud every 15 minutes:

    python scripts/hrm_punch_agent.py            # one pass over every device, then exit

Environment (nothing is hard-coded; no secret lives in the repo):
    TC_HRM_PUNCH_URL    https://<platform host>/hr/api/punches
    TC_HRM_PUNCH_TOKEN  the same token as on the platform (X-HRM-Punch-Token)
    TC_HRM_DEVICES      CODE=host[:port],CODE2=host2   (CODE = the device code on /hr/time/devices)
    TC_HRM_AGENT_STATE  optional: the cursor file (default: hrm_punch_agent_state.json beside this script)

Needs `pip install pyzk` on that machine only. Schedule it with Windows Task Scheduler, e.g.
    schtasks /Create /SC MINUTE /MO 15 /TN "TC HRM punch agent" ^
             /TR "C:\\path\\to\\python.exe C:\\path\\to\\scripts\\hrm_punch_agent.py"
The platform deduplicates on (device, device user, instant), so a re-sent punch is harmless;
the cursor only keeps each pass small. File import on /hr/time/devices stays the fallback.
"""
import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

BATCH = 5000          # under the API's 20 000 rows per call
OVERLAP = timedelta(hours=1)    # re-read the last hour: a clock can store a punch late


def parse_devices(spec):
    """'GATE1=10.0.0.5:4370,GATE2=10.0.0.6' -> [{'code', 'host', 'port'}]."""
    out = []
    for part in (spec or "").split(","):
        if "=" not in part:
            continue
        code, addr = (x.strip() for x in part.split("=", 1))
        host, _, port = addr.partition(":")
        if code and host:
            out.append({"code": code.upper(), "host": host, "port": int(port or 4370)})
    return out


def payloads(code, rows):
    """[(device_user, naive local datetime)] -> API bodies of at most BATCH punches."""
    items = [{"user": str(u), "ts": ts.strftime("%Y-%m-%d %H:%M:%S")} for u, ts in rows]
    return [{"device": code, "punches": items[i:i + BATCH]} for i in range(0, len(items), BATCH)]


def post(url, token, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "X-HRM-Punch-Token": token})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode() or "{}")


def run():
    url, token = os.environ.get("TC_HRM_PUNCH_URL"), os.environ.get("TC_HRM_PUNCH_TOKEN")
    devices = parse_devices(os.environ.get("TC_HRM_DEVICES"))
    if not url or not token or not devices:
        print("set TC_HRM_PUNCH_URL, TC_HRM_PUNCH_TOKEN and TC_HRM_DEVICES", file=sys.stderr)
        return 2
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from app.hrm.time.devices import ZKTecoAdapter
    state_file = Path(os.environ.get("TC_HRM_AGENT_STATE") or Path(__file__).with_name("hrm_punch_agent_state.json"))
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    rc = 0
    for dev in devices:
        since = state.get(dev["code"])
        since = datetime.strptime(since, "%Y-%m-%d %H:%M:%S") - OVERLAP if since else None
        try:
            rows = ZKTecoAdapter(mock=False).fetch(dev, since)
            for body in payloads(dev["code"], rows):
                res = post(url, token, body)
                print(dev["code"], {k: res.get(k) for k in ("inserted", "duplicates", "unmapped", "rejected")})
            if rows:
                state[dev["code"]] = max(ts for _, ts in rows).strftime("%Y-%m-%d %H:%M:%S")
        except Exception as e:                     # one unreachable clock must not stop the others
            print(dev["code"], "failed:", e, file=sys.stderr)
            rc = 1
    state_file.write_text(json.dumps(state, indent=1), encoding="utf-8")
    return rc


if __name__ == "__main__":
    sys.exit(run())
