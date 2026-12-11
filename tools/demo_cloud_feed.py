"""
tools/demo_cloud_feed.py: send SIMULATED crusher data to AWS, for demos and
testing the phone app while the Raspberry Pi is not connected yet.

It uploads the same shapes the real sync agent sends (live status, today's
summary, VFD logs, alerts), so the app shows "Site online" and live values.
Every row is fake. Use a demo site id, never the real site's id.

Run on any PC with Python 3 (no packages needed):

    set AWS_API_URL=https://xxxx.execute-api.ap-southeast-2.amazonaws.com
    set AWS_WRITE_TOKEN=<WRITE token>
    python tools/demo_cloud_feed.py            (Linux/Mac: export instead of set)

Stop with Ctrl+C. Optional: SITE_ID (default KBM-DEMO), INTERVAL (default 5 s).
"""

import json
import os
import random
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

API = os.getenv("AWS_API_URL", "").rstrip("/")
TOKEN = os.getenv("AWS_WRITE_TOKEN", "")
SITE = os.getenv("SITE_ID", "KBM-DEMO")
INTERVAL = float(os.getenv("INTERVAL", "5"))

STATES = {  # AI state -> (jaw label, auto Hz, RPM stored by the device)
    "FULL": ("jaw filled", 30, 900),
    "PARTIAL": ("jaw partially filled", 37, 1110),
    "EMPTY": ("jaw empty", 43, 1290),
}


def post(body):
    req = urllib.request.Request(
        f"{API}/sync", data=json.dumps(body).encode(), method="POST",
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())


def main():
    if not API or not TOKEN:
        sys.exit("Set AWS_API_URL and AWS_WRITE_TOKEN first (see the top of this file).")
    seq = int(time.time())          # unique row ids for every run
    state, since_change = "PARTIAL", 0
    run_s, stuck_s, nofeed_s, tonnes = 0, 0, 0, 0.0
    states_s = {"FULL": 0, "PARTIAL": 0, "EMPTY": 0}
    trend = []
    print(f"Sending demo data for site {SITE} every {INTERVAL:.0f} s. Ctrl+C to stop.")
    while True:
        since_change += INTERVAL
        if since_change > random.uniform(20, 60):
            state, since_change = random.choice(list(STATES)), 0
        label, hz, rpm = STATES[state]
        conf = random.randint(84, 97)
        out_hz = round(hz + random.uniform(-0.3, 0.3), 1)
        now_utc = datetime.now(timezone.utc)
        local = datetime.now().strftime("%Y-%m-%d %H:%M:%S")   # device stores plant-local time
        run_s += INTERVAL
        states_s[state] += INTERVAL
        if state == "EMPTY":
            nofeed_s += INTERVAL
        tonnes += 104 / 3600 * INTERVAL
        trend = (trend + [{"t": int(time.time() * 1000), "hz": out_hz}])[-300:]
        seq += 1

        live = {
            "timestamp": now_utc.isoformat(),
            "connection": {"source": "api", "online": True},
            "crusher": {"status": "RUNNING", "motorCurrentA": round(random.uniform(68, 84), 1)},
            "feeder": {"aiState": state, "confidence": conf, "detectedAt": now_utc.isoformat(), "detecting": True},
            "vfd": {"requestedMode": "AUTO", "mode": "AUTO", "manualHz": hz, "commandHz": hz, "outputHz": out_hz,
                    "autoHz": hz, "manualAllowed": state == "EMPTY", "atMax": False, "interlock": False,
                    "driveStatus": "Running"},
        }
        records = [{"id": f"{SITE}-vfd_logs-{seq}", "kind": "vfd_logs", "src_id": seq, "timestamp": local,
                    "data": {"vfd_hz": rpm, "jaw_label": label, "machine_status": "NORMAL"}}]
        if since_change == 0 and random.random() < 0.3:
            records.append({"id": f"{SITE}-alerts-{seq}", "kind": "alerts", "src_id": seq, "timestamp": local,
                            "data": {"alert_id": "no-feed" if state == "EMPTY" else "stone-stuck",
                                     "level": "warning", "message": f"Demo alert: feeder {state.lower()}",
                                     "resolved": 0, "resolved_at": None}})
        total = max(run_s, 1)
        analytics = {
            "period": {"label": "Today"}, "source": "api",
            "runtimeSec": run_s, "elapsedSec": run_s + stuck_s, "downtimeSec": stuck_s + nofeed_s,
            "feederRuntimeSec": run_s, "vfdRuntimeSec": run_s, "outputT": round(tonnes, 1), "avgTph": 104,
            "states": states_s, "detections": {k: 0 for k in states_s},
            "vfd": {"avgHz": round(sum(p["hz"] for p in trend) / len(trend), 1),
                    "minHz": min(p["hz"] for p in trend), "maxHz": max(p["hz"] for p in trend),
                    "trend": trend, "manualPeriods": []},
            "stopEvents": [], "alerts": {"total": 0, "fault": 0, "warning": 0, "info": 0, "manual": 0},
            "oee": {"availability": round(100 * (total - nofeed_s * 0.2) / total, 1), "performance": 76.0,
                    "quality": 98.0, "overall": 72.0},
            "days": [],
        }
        try:
            res = post({"site": SITE, "live": live, "records": records,
                        "docs": {"analytics_today": analytics, "camera": {"cam_status": "demo"}}})
            print(f"{local}  {state:<7} {out_hz:>5} Hz  sent {res.get('synced')} rows")
        except (urllib.error.URLError, OSError) as e:
            print(f"{local}  not sent ({e}), retrying")
        time.sleep(INTERVAL)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Stopped.")
