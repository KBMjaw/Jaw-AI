"""
sync_agent.py — upload site data to AWS when internet is available

Runs next to the crusher backend on the Pi / mini PC as its own service
(crusher-sync.service). The crusher keeps running with zero internet; this
agent only copies data to the cloud.

How it works (same flow as the Offline Stock Sync guide):
  1. COLLECT  New rows in crusher_data.db (read-only) are copied into
              sync_tracking.db with status PENDING. The crusher database is
              never modified.
  2. UPLOAD   Up to 100 PENDING rows + the latest live status are sent with
              POST /sync. Only ids the cloud acknowledges become SYNCED.
              Failures stay PENDING and are retried with back-off
              (5 s, 10 s, 30 s, 60 s).
  3. CLEANUP  SYNCED rows older than 7 days are removed from the tracking db.

Stable ids "<SITE>-<table>-<row id>" mean a re-sent row never duplicates.

Settings come from the environment (.env). See .env.example, "Cloud sync".
Only the Python standard library is used.

Usage:
    python sync_agent.py            # run forever
    python sync_agent.py --once     # one collect + upload pass (testing)
    python sync_agent.py --status   # print pending / synced counts
"""

import argparse
import json
import logging
import os
import sqlite3
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

log = logging.getLogger("sync_agent")

BATCH_SIZE = 100
BACKOFF_S = [5, 10, 30, 60]
HEARTBEAT_S = 15
KEEP_SYNCED_DAYS = 7
ALL_KINDS = ("alerts", "vfd_logs", "oee_history", "shift_reports", "audit_log", "jaw_states")
DOCS_EVERY_S = 60
# Summaries copied as-is for the app: name -> local API path
DOC_PATHS = {"analytics_today": "/api/v1/analytics?label=Today",
             "config": "/api/config", "camera": "/api/camera/status"}


def _load_dotenv(path: Path) -> None:
    """Minimal .env reader so the agent needs no extra packages."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


@dataclass
class Settings:
    api_url: str
    write_token: str
    site: str
    db_path: str
    tracking_path: str
    live_url: str = "http://127.0.0.1:8000/api/v1/live"
    interval: float = 10.0
    kinds: tuple = ("alerts", "vfd_logs", "oee_history", "shift_reports", "audit_log")
    timeout: float = 15.0

    @classmethod
    def from_env(cls) -> "Settings":
        base = Path(os.getenv("CRUSHER_BASE", Path(__file__).resolve().parent))
        _load_dotenv(base / ".env")
        db_path = os.getenv("DB_PATH", str(base / "crusher_data.db"))
        kinds = tuple(k.strip() for k in os.getenv("SYNC_KINDS", "").split(",") if k.strip())
        s = cls(
            api_url=os.getenv("AWS_API_URL", "").rstrip("/"),
            write_token=os.getenv("AWS_WRITE_TOKEN", ""),
            site=os.getenv("SITE_ID", ""),
            db_path=db_path,
            tracking_path=os.getenv("SYNC_TRACKING_DB", str(Path(db_path).with_name("sync_tracking.db"))),
            live_url=os.getenv("SYNC_LIVE_URL", cls.live_url),
            interval=float(os.getenv("SYNC_INTERVAL", "10")),
            kinds=kinds or cls.kinds,
        )
        missing = [n for n, v in (("AWS_API_URL", s.api_url), ("AWS_WRITE_TOKEN", s.write_token),
                                  ("SITE_ID", s.site)) if not v]
        if missing:
            raise SystemExit(f"Missing settings in .env: {', '.join(missing)}")
        bad = set(s.kinds) - set(ALL_KINDS)
        if bad:
            raise SystemExit(f"Unknown SYNC_KINDS: {sorted(bad)}")
        return s


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ── Tracking database (our own file; crusher_data.db is read-only) ────────
def open_tracking(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS sync_tracking (
            record_id    TEXT PRIMARY KEY,
            source_table TEXT NOT NULL,
            src_id       INTEGER NOT NULL,
            payload      TEXT NOT NULL,
            sync_status  TEXT NOT NULL DEFAULT 'PENDING',
            retry_count  INTEGER NOT NULL DEFAULT 0,
            last_attempt TEXT,
            synced_at    TEXT,
            created_at   TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_sync_pending
            ON sync_tracking (sync_status, created_at);
        CREATE TABLE IF NOT EXISTS sync_cursor (
            name  TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sync_status (
            id         INTEGER PRIMARY KEY CHECK (id = 1),
            online     INTEGER NOT NULL,
            last_ok    TEXT,
            last_error TEXT,
            updated_at TEXT NOT NULL
        );
    """)
    conn.commit()
    return conn


def _get_cursor(t: sqlite3.Connection, name: str, default: str) -> str:
    row = t.execute("SELECT value FROM sync_cursor WHERE name = ?", (name,)).fetchone()
    return row["value"] if row else default


def _set_cursor(t: sqlite3.Connection, name: str, value) -> None:
    t.execute("INSERT INTO sync_cursor(name, value) VALUES(?, ?) "
              "ON CONFLICT(name) DO UPDATE SET value = excluded.value", (name, str(value)))


def _queue(t: sqlite3.Connection, site: str, kind: str, row: dict, replace: bool = False) -> None:
    rid = f"{site}-{kind}-{row['id']}"
    payload = json.dumps({
        "id": rid, "kind": kind, "src_id": row["id"],
        "timestamp": str(row.get("timestamp") or ""),
        "data": {k: v for k, v in row.items() if k not in ("id", "timestamp")},
    })
    if replace:   # a mutable row changed (e.g. alert resolved): send again
        t.execute("""
            INSERT INTO sync_tracking(record_id, source_table, src_id, payload, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(record_id) DO UPDATE SET payload = excluded.payload,
                sync_status = 'PENDING', synced_at = NULL
        """, (rid, kind, row["id"], payload, _now()))
    else:
        t.execute("""
            INSERT OR IGNORE INTO sync_tracking(record_id, source_table, src_id, payload, created_at)
            VALUES (?, ?, ?, ?, ?)
        """, (rid, kind, row["id"], payload, _now()))


def collect(s: Settings, t: sqlite3.Connection, limit: int = 5000) -> int:
    """Copy new crusher rows into the tracking db. Returns rows queued."""
    if not Path(s.db_path).exists():
        log.warning("Crusher database not found yet: %s", s.db_path)
        return 0
    src = sqlite3.connect(f"file:{s.db_path}?mode=ro", uri=True, timeout=10)
    src.row_factory = sqlite3.Row
    queued = 0
    try:
        for kind in s.kinds:
            last = int(_get_cursor(t, kind, "0"))
            try:
                rows = src.execute(f"SELECT * FROM {kind} WHERE id > ? ORDER BY id LIMIT ?",
                                   (last, limit)).fetchall()
            except sqlite3.OperationalError:
                continue   # table not created yet by the backend
            for r in rows:
                _queue(t, s.site, kind, dict(r))
            if rows:
                _set_cursor(t, kind, rows[-1]["id"])
                queued += len(rows)

        # Alerts change after insert (resolved / resolved_at): re-send those.
        if "alerts" in s.kinds:
            since = _get_cursor(t, "alerts:resolved_at", "")
            try:
                rows = src.execute(
                    "SELECT * FROM alerts WHERE resolved_at IS NOT NULL AND resolved_at > ? "
                    "AND id <= ? ORDER BY resolved_at",
                    (since, int(_get_cursor(t, "alerts", "0")))).fetchall()
            except sqlite3.OperationalError:
                rows = []
            for r in rows:
                _queue(t, s.site, "alerts", dict(r), replace=True)
            if rows:
                _set_cursor(t, "alerts:resolved_at", rows[-1]["resolved_at"])
        t.commit()
    finally:
        src.close()
    return queued


def _post(s: Settings, body: dict) -> dict:
    req = urllib.request.Request(
        f"{s.api_url}/sync", data=json.dumps(body).encode(), method="POST",
        headers={"Authorization": f"Bearer {s.write_token}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=s.timeout) as resp:
        return json.loads(resp.read())


def _get_json(url: str) -> Optional[dict]:
    try:
        with urllib.request.urlopen(url, timeout=3) as resp:
            data = json.loads(resp.read())
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def read_live(s: Settings) -> Optional[dict]:
    """Latest status from the local crusher API, or None if it is not running."""
    return _get_json(s.live_url)


MAX_TREND_POINTS = 300
MAX_DOC_BYTES = 300_000


def _shrink(name: str, doc: dict) -> Optional[dict]:
    """Keep docs small: thin the VFD trend, drop anything still too big."""
    trend = (doc.get("vfd") or {}).get("trend")
    if isinstance(trend, list) and len(trend) > MAX_TREND_POINTS:
        step = -(-len(trend) // MAX_TREND_POINTS)   # ceil
        doc = {**doc, "vfd": {**doc["vfd"], "trend": trend[::step]}}
    if len(json.dumps(doc)) > MAX_DOC_BYTES:
        log.warning("Summary '%s' too large for the cloud, skipped", name)
        return None
    return doc


def read_docs(s: Settings) -> dict:
    """Today's analytics, settings and camera status from the local API."""
    base = s.live_url.split("/api/", 1)[0]
    docs = {}
    for name, path in DOC_PATHS.items():
        data = _get_json(base + path)
        if data is not None:
            data = _shrink(name, data)
        if data is not None:
            docs[name] = data
    return docs


@dataclass
class LiveState:
    last_sent_key: Optional[str] = None
    last_sent_at: float = 0.0
    docs_sent_at: float = 0.0

    @staticmethod
    def _key(live: dict) -> str:
        return json.dumps({k: v for k, v in live.items() if k != "timestamp"}, sort_keys=True)

    def want(self, live: Optional[dict]) -> Optional[dict]:
        """Live status to send now: only when it changed (heartbeats are separate)."""
        if live is not None and self._key(live) != self.last_sent_key:
            return live
        return None

    def heartbeat_due(self, now: float) -> bool:
        return now - self.last_sent_at >= HEARTBEAT_S

    def sent(self, live: Optional[dict], now: float) -> None:
        if live is not None:
            self.last_sent_key = self._key(live)
        self.last_sent_at = now


def _set_status(t: sqlite3.Connection, online: bool, error: Optional[str]) -> None:
    now = _now()
    t.execute("""
        INSERT INTO sync_status(id, online, last_ok, last_error, updated_at)
        VALUES (1, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET online = excluded.online,
            last_ok = COALESCE(excluded.last_ok, sync_status.last_ok),
            last_error = excluded.last_error, updated_at = excluded.updated_at
    """, (int(online), now if online else None, error, now))
    t.commit()


def upload(s: Settings, t: sqlite3.Connection, live_state: LiveState,
           max_batches: int = 50) -> int:
    """Send live status first, then the backlog oldest-first. Returns rows synced.
    Raises on network / server error so the caller can back off."""
    synced = 0
    now = time.time()
    live = live_state.want(read_live(s))
    docs = read_docs(s) if now - live_state.docs_sent_at >= DOCS_EVERY_S else {}
    # An empty POST still updates "last seen" in the cloud (heartbeat).
    must_send = live is not None or bool(docs) or live_state.heartbeat_due(now)
    for _ in range(max_batches):
        rows = t.execute(
            "SELECT record_id, payload FROM sync_tracking WHERE sync_status = 'PENDING' "
            "ORDER BY created_at, src_id LIMIT ?", (BATCH_SIZE,)).fetchall()
        if not rows and not must_send:
            break
        body = {"site": s.site, "records": [json.loads(r["payload"]) for r in rows]}
        if live is not None:
            body["live"] = live
        if docs:
            body["docs"] = docs
        ids = [r["record_id"] for r in rows]
        marks = ",".join("?" * len(ids))
        if ids:
            t.execute(f"UPDATE sync_tracking SET last_attempt = ? WHERE record_id IN ({marks})",
                      [_now(), *ids])
        try:
            result = _post(s, body)
        except Exception:
            if ids:
                t.execute(f"UPDATE sync_tracking SET retry_count = retry_count + 1 "
                          f"WHERE record_id IN ({marks})", ids)
            t.commit()
            raise
        sent_ids = set(ids)
        acked = [i for i in result.get("ids", []) if i in sent_ids]
        if acked:
            t.execute(f"UPDATE sync_tracking SET sync_status = 'SYNCED', synced_at = ? "
                      f"WHERE record_id IN ({','.join('?' * len(acked))})", [_now(), *acked])
        t.commit()
        synced += len(acked)
        live_state.sent(live, now)
        if docs:
            live_state.docs_sent_at = now
        live, docs, must_send = None, {}, False
        if len(rows) < BATCH_SIZE:
            break
    return synced


def cleanup(t: sqlite3.Connection) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=KEEP_SYNCED_DAYS)).isoformat()
    cur = t.execute("DELETE FROM sync_tracking WHERE sync_status = 'SYNCED' AND synced_at < ?",
                    (cutoff,))
    t.commit()
    return cur.rowcount


def status(t: sqlite3.Connection) -> dict:
    counts = {r["sync_status"]: r["n"] for r in t.execute(
        "SELECT sync_status, COUNT(*) AS n FROM sync_tracking GROUP BY sync_status")}
    st = t.execute("SELECT * FROM sync_status WHERE id = 1").fetchone()
    return {
        "pending": counts.get("PENDING", 0), "synced": counts.get("SYNCED", 0),
        "online": bool(st["online"]) if st else False,
        "last_ok": st["last_ok"] if st else None,
        "last_error": st["last_error"] if st else None,
    }


def run_once(s: Settings, t: sqlite3.Connection, live_state: LiveState) -> int:
    collect(s, t)
    try:
        n = upload(s, t, live_state)
    except urllib.error.HTTPError as e:
        _set_status(t, False, f"HTTP {e.code}")
        raise
    except Exception as e:
        _set_status(t, False, type(e).__name__)
        raise
    _set_status(t, True, None)
    return n


def run_forever(s: Settings) -> None:
    t = open_tracking(s.tracking_path)
    live_state = LiveState()
    failures = 0
    last_cleanup = 0.0
    log.info("Sync agent started: site=%s api=%s kinds=%s", s.site, s.api_url, ",".join(s.kinds))
    while True:
        try:
            n = run_once(s, t, live_state)
            if failures:
                log.info("Back online, upload resumed")
            failures = 0
            if n:
                log.info("Synced %d rows (%s)", n, status(t))
            wait = s.interval
        except urllib.error.HTTPError as e:
            failures += 1
            wait = BACKOFF_S[min(failures - 1, len(BACKOFF_S) - 1)]
            if e.code in (401, 403):
                log.error("Cloud refused the token or site (HTTP %d). Check AWS_WRITE_TOKEN / SITE_ID.",
                          e.code)
                wait = 60
            else:
                log.warning("Cloud error HTTP %d, retry in %ss", e.code, wait)
        except Exception as e:
            failures += 1
            wait = BACKOFF_S[min(failures - 1, len(BACKOFF_S) - 1)]
            log.warning("Offline (%s), data kept locally, retry in %ss", type(e).__name__, wait)
        if time.time() - last_cleanup > 3600:
            cleanup(t)
            last_cleanup = time.time()
        time.sleep(wait)


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description="Upload crusher data to AWS")
    p.add_argument("--once", action="store_true", help="one pass, then exit")
    p.add_argument("--status", action="store_true", help="print counts and exit")
    a = p.parse_args(argv)
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    s = Settings.from_env()
    if a.status:
        print(json.dumps(status(open_tracking(s.tracking_path)), indent=2))
    elif a.once:
        t = open_tracking(s.tracking_path)
        print(f"Synced {run_once(s, t, LiveState())} rows. {status(t)}")
    else:
        run_forever(s)


if __name__ == "__main__":
    main()
