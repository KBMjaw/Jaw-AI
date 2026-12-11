"""
demo_server.py: run the Crusher Monitor DEMO on a PC and share its data with
the AWS cloud, so the phone app shows it live.

    python demo_server.py          (Windows: py demo_server.py)
    then open http://localhost:8080   (login admin / admin123)

How the data moves:
  browser demo  --every 5 s-->  this server  --> demo_outbox.db (on this PC)
                                     |  internet OK: upload within ~5-10 s
                                     v
                              AWS /sync (live first, then backlog, 100 rows per call)

  * No internet: everything stays in demo_outbox.db (PENDING) and is sent
    automatically when the internet returns. Nothing is lost, also after a restart.
  * Demo tab closed: no "alive" signal is sent, so the phone shows "Site offline"
    after 5 minutes, like a real site that stopped.

Settings: cloud_config.json next to this file (api_url, write_token, site_id).
Only the Python standard library is used.
"""

import json
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent
WEB = BASE / "app"
DB_PATH = BASE / "demo_outbox.db"
CONFIG_PATH = BASE / "cloud_config.json"
PORT = 8080
BATCH = 100
HEARTBEAT_S = 15
ALIVE_S = 30          # browser must have posted within this time to count as "running"
DOC_EVERY_S = 60
BACKOFF = [5, 10, 30, 60]

AI_TO_JAW = {"FULL": "jaw filled", "PARTIAL": "jaw partially filled", "EMPTY": "jaw empty"}
CRUSHER_TO_MACHINE = {"RUNNING": "NORMAL", "WARNING": "STONE STUCK", "STOPPED": "STOPPED", "FAULT": "FAULT"}
SEVERITY_TO_LEVEL = {"fault": "critical", "warning": "warning", "info": "info", "normal": "info"}

lock = threading.Lock()
state = {"live": None, "live_key": None, "browser_at": 0.0, "sent_at": 0.0, "online": False,
         "last_ok": None, "last_error": None, "analytics": None, "analytics_sent": True}


def now_local():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def load_config():
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text(json.dumps({
            "api_url": "https://YOUR-API.execute-api.ap-southeast-2.amazonaws.com",
            "write_token": "", "site_id": "DEMO-CRUSHER-01", "upload_every_s": 5}, indent=2))
    cfg = json.loads(CONFIG_PATH.read_text())
    cfg["api_url"] = cfg.get("api_url", "").rstrip("/")
    return cfg


def db():
    conn = sqlite3.connect(DB_PATH, timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""CREATE TABLE IF NOT EXISTS outbox (
        id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, ts TEXT NOT NULL,
        data TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'PENDING', synced_at TEXT)""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_outbox_status ON outbox(status, id)")
    conn.commit()
    return conn


CONN = db()


def queue(kind, data, ts=None):
    with lock:
        CONN.execute("INSERT INTO outbox(kind, ts, data) VALUES (?, ?, ?)",
                     (kind, ts or now_local(), json.dumps(data)))
        CONN.commit()


def counts():
    with lock:
        rows = CONN.execute("SELECT status, COUNT(*) n FROM outbox GROUP BY status").fetchall()
    c = {r["status"]: r["n"] for r in rows}
    return {"pending": c.get("PENDING", 0), "synced": c.get("SYNCED", 0)}


def take_from_browser(body):
    """One POST from the demo page: live snapshot + new alerts / audit records."""
    live = body.get("live")
    now = time.time()
    with lock:
        state["browser_at"] = now
        if body.get("analytics"):
            state["analytics"], state["analytics_sent"] = body["analytics"], False
    if isinstance(live, dict):
        vfd, feeder, crusher = live.get("vfd") or {}, live.get("feeder") or {}, live.get("crusher") or {}
        with lock:
            state["live"] = live
        queue("vfd_logs", {   # same columns as the Pi's vfd_logs (vfd_hz holds RPM there)
            "vfd_hz": round(float(vfd.get("outputHz") or 0) * 30),
            "jaw_label": AI_TO_JAW.get(feeder.get("aiState"), "unknown"),
            "machine_status": CRUSHER_TO_MACHINE.get(crusher.get("status"), "STOPPED"),
        })
    for a in body.get("alerts") or []:
        queue("alerts", {"alert_id": str(a.get("type") or a.get("title") or "alert").lower(),
                         "level": SEVERITY_TO_LEVEL.get(a.get("severity"), "info"),
                         "message": a.get("description") or a.get("title") or "",
                         "resolved": 0, "resolved_at": None})
    for r in body.get("audit") or []:
        queue("audit_log", {k: str(r.get(k) or "") for k in ("username", "role", "ip", "action", "details", "prev", "next")})


def post(cfg, payload):
    req = urllib.request.Request(
        f"{cfg['api_url']}/sync", data=json.dumps(payload).encode(), method="POST",
        headers={"Authorization": f"Bearer {cfg['write_token']}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())


def upload_once(cfg):
    """Live first, then the backlog oldest-first. Returns rows synced."""
    site = cfg["site_id"]
    now = time.time()
    with lock:
        alive = now - state["browser_at"] < ALIVE_S
        live = state["live"] if alive else None
        key = json.dumps({k: v for k, v in (live or {}).items() if k != "timestamp"}, sort_keys=True)
        send_live = live is not None and (key != state["live_key"] or now - state["sent_at"] >= HEARTBEAT_S)
        analytics = state["analytics"] if not state["analytics_sent"] else None
    synced = 0
    while True:
        with lock:
            rows = CONN.execute("SELECT * FROM outbox WHERE status='PENDING' ORDER BY id LIMIT ?",
                                (BATCH,)).fetchall()
        if not rows and not send_live and not analytics:
            return synced
        payload = {"site": site, "records": [
            {"id": f"{site}-{r['kind']}-{r['id']}", "kind": r["kind"], "src_id": r["id"],
             "timestamp": r["ts"], "data": json.loads(r["data"])} for r in rows]}
        if send_live:
            payload["live"] = live
        if analytics:
            payload["docs"] = {"analytics_today": analytics, "camera": {"cam_status": "demo"}}
        res = post(cfg, payload)
        acked = set(res.get("ids", []))
        ok_ids = [r["id"] for r in rows if f"{site}-{r['kind']}-{r['id']}" in acked]
        with lock:
            if ok_ids:
                CONN.execute(f"UPDATE outbox SET status='SYNCED', synced_at=? WHERE id IN ({','.join('?' * len(ok_ids))})",
                             [now_local(), *ok_ids])
                CONN.commit()
            if send_live:
                state["live_key"], state["sent_at"] = key, now
            if analytics:
                state["analytics_sent"] = True
        synced += len(ok_ids)
        send_live, analytics = False, None
        if len(rows) < BATCH:
            return synced


def uploader():
    cfg = load_config()
    if not cfg.get("write_token") or "YOUR-API" in cfg["api_url"]:
        print(f"!! Cloud upload OFF: put api_url and write_token in {CONFIG_PATH.name}, then restart.")
        return
    print(f"Cloud upload ON -> site {cfg['site_id']}")
    failures = 0
    while True:
        try:
            n = upload_once(cfg)
            with lock:
                state.update(online=True, last_ok=now_local(), last_error=None)
            if failures:
                print("Internet back: uploading saved data")
            failures = 0
            if n:
                print(f"{now_local()}  uploaded {n} rows  {counts()}")
            wait = cfg.get("upload_every_s", 5)
        except urllib.error.HTTPError as e:
            failures += 1
            wait = 60 if e.code in (401, 403) else BACKOFF[min(failures - 1, 3)]
            with lock:
                state.update(online=False, last_error=f"HTTP {e.code}")
            print(f"{now_local()}  cloud refused (HTTP {e.code}){' - check write_token' if e.code == 401 else ''}")
        except Exception as e:   # offline, DNS, timeout ...
            failures += 1
            wait = BACKOFF[min(failures - 1, 3)]
            with lock:
                state.update(online=False, last_error=type(e).__name__)
            print(f"{now_local()}  no internet - saved locally ({counts()['pending']} pending), retry in {wait}s")
        time.sleep(wait)


class Handler(SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.startswith("/local/status"):
            with lock:
                s = {k: state[k] for k in ("online", "last_ok", "last_error")}
            return self._json(200, {**s, **counts()})
        return super().do_GET()

    def do_POST(self):
        if not self.path.startswith("/local/sync"):
            return self._json(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            take_from_browser(json.loads(self.rfile.read(min(n, 2_000_000)) or b"{}"))
        except (ValueError, TypeError) as e:
            return self._json(400, {"error": str(e)})
        with lock:
            s = {k: state[k] for k in ("online", "last_ok", "last_error")}
        return self._json(200, {**s, **counts()})


def main():
    threading.Thread(target=uploader, daemon=True).start()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), partial(Handler, directory=str(WEB)))
    print(f"Crusher Monitor demo: http://localhost:{PORT}  (admin / admin123). Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Stopped. Unsent data stays in demo_outbox.db and goes up next time.")


if __name__ == "__main__":
    main()
