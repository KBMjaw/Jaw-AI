"""Tests for aws/lambda_function.py and sync_agent.py, end to end with a fake DynamoDB."""

import base64
import importlib.util
import json
import sqlite3
import urllib.error
from pathlib import Path

import pytest

import sync_agent

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("lambda_function", ROOT / "aws" / "lambda_function.py")
lf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lf)

WRITE, READ = "w" * 64, "r" * 64


class FakeTable:
    """Enough of boto3's Table for the Lambda: put/get/query/batch_writer."""

    def __init__(self):
        self.items = {}
        self.fail = False

    def put_item(self, Item):
        if self.fail:
            raise RuntimeError("dynamo down")
        self.items[(Item["pk"], Item["sk"])] = Item

    def get_item(self, Key):
        item = self.items.get((Key["pk"], Key["sk"]))
        return {"Item": item} if item else {}

    def batch_writer(self, overwrite_by_pkeys=None):
        table = self

        class _B:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def put_item(self, Item):
                table.put_item(Item)
        return _B()

    def query(self, KeyConditionExpression, ExpressionAttributeValues, Limit=None,
              ScanIndexForward=True, ExclusiveStartKey=None):
        pk = ExpressionAttributeValues[":pk"]
        since = ExpressionAttributeValues.get(":since")
        rows = sorted((k, v) for k, v in self.items.items()
                      if k[0] == pk and (since is None or k[1] >= since))
        if not ScanIndexForward:
            rows.reverse()
        if ExclusiveStartKey:
            start = (ExclusiveStartKey["pk"], ExclusiveStartKey["sk"])
            keys = [k for k, _ in rows]
            rows = rows[keys.index(start) + 1:]
        out = {"Items": [v for _, v in rows[:Limit]]}
        if Limit and len(rows) > Limit:
            last = rows[Limit - 1][0]
            out["LastEvaluatedKey"] = {"pk": last[0], "sk": last[1]}
        return out


@pytest.fixture
def table(monkeypatch):
    t = FakeTable()
    monkeypatch.setattr(lf, "_table", t)
    monkeypatch.setenv("WRITE_TOKEN", WRITE)
    monkeypatch.setenv("READ_TOKEN", READ)
    monkeypatch.delenv("ALLOWED_SITES", raising=False)
    return t


def call(route, token=None, body=None, params=None):
    event = {"routeKey": route, "headers": {}, "queryStringParameters": params}
    if token:
        event["headers"]["Authorization"] = f"Bearer {token}"
    if body is not None:
        event["body"] = json.dumps(body)
    res = lf.lambda_handler(event, None)
    return res["statusCode"], json.loads(res["body"])


def rec(i, kind="vfd_logs", site="KBM-1", ts=None):
    return {"id": f"{site}-{kind}-{i}", "kind": kind, "src_id": i,
            "timestamp": ts or f"2026-12-10T10:00:{i:02d}", "data": {"vfd_hz": 37.5}}


# ── Lambda ────────────────────────────────────────────────────────────────
class TestLambda:
    def test_unknown_route(self, table):
        assert call("GET /nope", READ)[0] == 404

    def test_tokens_are_separate(self, table):
        assert call("POST /sync", body={"site": "KBM-1"})[0] == 401
        assert call("POST /sync", READ, {"site": "KBM-1"})[0] == 401
        assert call("GET /sites", WRITE)[0] == 401
        assert call("GET /sites", READ)[0] == 200

    def test_missing_token_env_denies(self, table, monkeypatch):
        monkeypatch.setenv("READ_TOKEN", "")
        assert call("GET /sites", "")[0] == 401

    def test_sync_and_read_back(self, table):
        code, body = call("POST /sync", WRITE, {"site": "KBM-1", "records": [rec(1), rec(2)],
                                                "live": {"vfd": {"outputHz": 37.5}}})
        assert code == 200 and body["synced"] == 2
        assert body["ids"] == ["KBM-1-vfd_logs-1", "KBM-1-vfd_logs-2"]

        code, body = call("GET /records", READ, params={"site": "KBM-1", "kind": "vfd_logs"})
        assert code == 200
        assert [r["src_id"] for r in body["records"]] == [1, 2]
        assert body["records"][0]["vfd_hz"] == 37.5 and body["next"] is None

        code, body = call("GET /live", READ, params={"site": "KBM-1"})
        assert code == 200 and body["online"] and body["live"]["vfd"]["outputHz"] == 37.5

        code, body = call("GET /sites", READ)
        assert body["sites"][0]["site"] == "KBM-1" and body["sites"][0]["online"]

    def test_resend_does_not_duplicate(self, table):
        call("POST /sync", WRITE, {"site": "KBM-1", "records": [rec(1)]})
        call("POST /sync", WRITE, {"site": "KBM-1", "records": [rec(1)]})
        hist = [k for k in table.items if k[0] == "KBM-1#vfd_logs"]
        assert len(hist) == 1

    def test_since_order_and_paging(self, table):
        call("POST /sync", WRITE, {"site": "KBM-1", "records": [rec(i) for i in range(1, 6)]})
        _, body = call("GET /records", READ, params={"site": "KBM-1", "kind": "vfd_logs",
                                                     "since": "2026-12-10T10:00:03", "limit": "2"})
        assert [r["src_id"] for r in body["records"]] == [3, 4]
        _, body = call("GET /records", READ, params={"site": "KBM-1", "kind": "vfd_logs",
                                                     "since": "2026-12-10T10:00:03",
                                                     "next": body["next"]})
        assert [r["src_id"] for r in body["records"]] == [5]
        _, body = call("GET /records", READ, params={"site": "KBM-1", "kind": "vfd_logs",
                                                     "order": "desc", "limit": "1"})
        assert body["records"][0]["src_id"] == 5

    @pytest.mark.parametrize("payload", [
        {"site": "KBM#1"},
        {"site": ""},
        {"site": "KBM-1", "records": "x"},
        {"site": "KBM-1", "records": [rec(i) for i in range(101)]},
        {"site": "KBM-1", "records": [{**rec(1), "kind": "users"}]},
        {"site": "KBM-1", "records": [{**rec(1), "id": "other-id"}]},
        {"site": "KBM-1", "records": [{**rec(1), "src_id": -1}]},
        {"site": "KBM-1", "live": "x"},
        ["not", "a", "dict"],
    ])
    def test_sync_rejects_bad_input(self, table, payload):
        assert call("POST /sync", WRITE, payload)[0] == 400

    def test_invalid_json_and_base64(self, table):
        ev = {"routeKey": "POST /sync", "headers": {"authorization": f"Bearer {WRITE}"},
              "body": "{bad"}
        assert lf.lambda_handler(ev, None)["statusCode"] == 400
        ev["body"] = base64.b64encode(json.dumps({"site": "KBM-1"}).encode()).decode()
        ev["isBase64Encoded"] = True
        assert lf.lambda_handler(ev, None)["statusCode"] == 200

    def test_allowed_sites(self, table, monkeypatch):
        monkeypatch.setenv("ALLOWED_SITES", "KBM-1, KBM-2")
        assert call("POST /sync", WRITE, {"site": "KBM-2"})[0] == 200
        assert call("POST /sync", WRITE, {"site": "OTHER"})[0] == 403

    def test_read_validation(self, table):
        assert call("GET /records", READ, params={"site": "KBM-1"})[0] == 400
        assert call("GET /records", READ, params={"site": "KBM-1", "kind": "vfd_logs",
                                                  "limit": "x"})[0] == 400
        assert call("GET /records", READ, params={"site": "KBM-1", "kind": "vfd_logs",
                                                  "next": "%%%"})[0] == 400
        assert call("GET /live", READ, params={})[0] == 400
        assert call("GET /live", READ, params={"site": "NONE"})[0] == 404

    def test_docs_stored_and_returned_with_live(self, table):
        code, body = call("POST /sync", WRITE, {
            "site": "KBM-1", "live": {"vfd": {"outputHz": 30}},
            "docs": {"analytics_today": {"runtimeSec": 3600, "oee": {"availability": 97.7}},
                     "config": {"vfd_enabled": False}}})
        assert code == 200 and body["docs"] == ["analytics_today", "config"]
        _, body = call("GET /live", READ, params={"site": "KBM-1"})
        assert body["docs"]["analytics_today"]["runtimeSec"] == 3600
        assert body["docs"]["config"]["vfd_enabled"] is False
        assert body["live_received_at"]

    @pytest.mark.parametrize("docs", [{"secrets": {}}, {"config": "x"}, ["config"],
                                      {"config": {"x": "y" * 400_000}}])
    def test_bad_docs_rejected(self, table, docs):
        assert call("POST /sync", WRITE, {"site": "KBM-1", "docs": docs})[0] == 400

    def test_storage_error_is_500(self, table):
        table.fail = True
        code, body = call("POST /sync", WRITE, {"site": "KBM-1", "records": [rec(1)]})
        assert code == 500 and body == {"error": "Storage operation failed"}


# ── Sync agent ────────────────────────────────────────────────────────────
def make_crusher_db(path):
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE vfd_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT,
            vfd_hz INTEGER, jaw_label TEXT, machine_status TEXT);
        CREATE TABLE alerts (id INTEGER PRIMARY KEY AUTOINCREMENT, alert_id TEXT, level TEXT,
            message TEXT, timestamp TEXT, resolved INTEGER DEFAULT 0, resolved_at TEXT);
    """)
    c.commit()
    return c


def add_vfd(c, n, start=0):
    for i in range(start, start + n):
        c.execute("INSERT INTO vfd_logs(timestamp, vfd_hz, jaw_label, machine_status) "
                  "VALUES (?, 37, 'jaw filled', 'NORMAL')", (f"2026-12-10T10:{i // 60:02d}:{i % 60:02d}",))
    c.commit()


@pytest.fixture
def agent(tmp_path, table, monkeypatch):
    """Settings + a fake network that routes POST /sync into the Lambda."""
    db = tmp_path / "crusher_data.db"
    crusher = make_crusher_db(db)
    s = sync_agent.Settings(api_url="https://example.invalid", write_token=WRITE, site="KBM-1",
                            db_path=str(db), tracking_path=str(tmp_path / "sync_tracking.db"))
    net = {"online": True, "posts": 0, "live": {"vfd": {"outputHz": 37}}, "docs": {}}

    def fake_post(settings, body):
        if not net["online"]:
            raise urllib.error.URLError("no internet")
        net["posts"] += 1
        code, out = call("POST /sync", settings.write_token, body)
        if code != 200:
            raise urllib.error.HTTPError(settings.api_url, code, "err", {}, None)
        return out

    monkeypatch.setattr(sync_agent, "_post", fake_post)
    monkeypatch.setattr(sync_agent, "read_live", lambda settings: net["live"])
    monkeypatch.setattr(sync_agent, "read_docs", lambda settings: dict(net["docs"]))
    t = sync_agent.open_tracking(s.tracking_path)
    yield s, t, crusher, net
    t.close()
    crusher.close()


class TestSyncAgent:
    def test_offline_then_reconnect(self, agent, table):
        """Guide step 20: 5 synced, 3 added offline, all 8 synced after reconnect."""
        s, t, crusher, net = agent
        live = sync_agent.LiveState()
        add_vfd(crusher, 5)
        assert sync_agent.run_once(s, t, live) == 5
        assert sync_agent.status(t)["synced"] == 5

        net["online"] = False
        add_vfd(crusher, 3, start=5)
        with pytest.raises(urllib.error.URLError):
            sync_agent.run_once(s, t, live)
        st = sync_agent.status(t)
        assert (st["pending"], st["synced"], st["online"]) == (3, 5, False)
        assert st["last_error"] == "URLError"

        net["online"] = True
        assert sync_agent.run_once(s, t, live) == 3
        st = sync_agent.status(t)
        assert (st["pending"], st["synced"], st["online"]) == (0, 8, True)
        assert len([k for k in table.items if k[0] == "KBM-1#vfd_logs"]) == 8

    def test_pending_survives_restart(self, agent, tmp_path):
        s, t, crusher, net = agent
        net["online"] = False
        add_vfd(crusher, 4)
        with pytest.raises(urllib.error.URLError):
            sync_agent.run_once(s, t, sync_agent.LiveState())
        t.close()
        t2 = sync_agent.open_tracking(s.tracking_path)
        assert sync_agent.status(t2)["pending"] == 4
        retries = t2.execute("SELECT MIN(retry_count) FROM sync_tracking").fetchone()[0]
        assert retries == 1
        net["online"] = True
        assert sync_agent.run_once(s, t2, sync_agent.LiveState()) == 4
        t2.close()

    def test_batches_of_100(self, agent):
        s, t, crusher, net = agent
        add_vfd(crusher, 250)
        assert sync_agent.run_once(s, t, sync_agent.LiveState()) == 250
        assert net["posts"] == 3

    def test_only_acked_ids_marked(self, agent, monkeypatch):
        s, t, crusher, net = agent
        add_vfd(crusher, 3)
        monkeypatch.setattr(sync_agent, "_post", lambda st, body: {"ids": [body["records"][0]["id"]]})
        assert sync_agent.run_once(s, t, sync_agent.LiveState()) == 1
        assert sync_agent.status(t)["pending"] == 2

    def test_live_only_when_changed_plus_heartbeat(self, agent, table, monkeypatch):
        s, t, crusher, net = agent
        live = sync_agent.LiveState()
        clock = [1000.0]
        monkeypatch.setattr(sync_agent.time, "time", lambda: clock[0])
        sync_agent.run_once(s, t, live)
        assert net["posts"] == 1 and ("KBM-1#live", "latest") in table.items
        clock[0] += 2
        sync_agent.run_once(s, t, live)
        assert net["posts"] == 1            # nothing changed, no heartbeat due
        net["live"] = {"vfd": {"outputHz": 43}}
        sync_agent.run_once(s, t, live)
        assert net["posts"] == 2
        assert table.items[("KBM-1#live", "latest")]["data"]["vfd"]["outputHz"] == 43
        net["live"] = None                  # local API down: heartbeat only
        clock[0] += 20
        sync_agent.run_once(s, t, live)
        assert net["posts"] == 3
        assert table.items[("KBM-1#live", "latest")]["data"]["vfd"]["outputHz"] == 43

    def test_resolved_alert_is_resent(self, agent, table):
        s, t, crusher, net = agent
        s.kinds = ("alerts",)
        crusher.execute("INSERT INTO alerts(alert_id, level, message, timestamp) "
                        "VALUES ('A1', 'critical', 'Stone stuck', '2026-12-10T10:00:00')")
        crusher.commit()
        sync_agent.run_once(s, t, sync_agent.LiveState())
        crusher.execute("UPDATE alerts SET resolved = 1, resolved_at = '2026-12-10T10:05:00'")
        crusher.commit()
        assert sync_agent.run_once(s, t, sync_agent.LiveState()) == 1
        item = table.items[("KBM-1#alerts", "2026-12-10T10:00:00#0000000001")]
        assert item["data"]["resolved"] == 1
        assert sync_agent.run_once(s, t, sync_agent.LiveState()) == 0   # not sent again

    def test_crusher_db_not_modified_and_missing_tables_ok(self, agent):
        s, t, crusher, net = agent
        s.kinds = ("vfd_logs", "shift_reports")     # shift_reports table doesn't exist
        add_vfd(crusher, 2)
        before = Path(s.db_path).read_bytes()
        assert sync_agent.collect(s, t) == 2
        assert Path(s.db_path).read_bytes() == before

    def test_missing_crusher_db(self, tmp_path):
        s = sync_agent.Settings("u", "w", "S", str(tmp_path / "none.db"), str(tmp_path / "t.db"))
        assert sync_agent.collect(s, sync_agent.open_tracking(s.tracking_path)) == 0

    def test_http_error_status(self, agent):
        s, t, crusher, net = agent
        s.write_token = "wrong"
        add_vfd(crusher, 1)
        with pytest.raises(urllib.error.HTTPError):
            sync_agent.run_once(s, t, sync_agent.LiveState())
        assert sync_agent.status(t)["last_error"] == "HTTP 401"

    def test_cleanup_old_synced(self, agent):
        s, t, crusher, net = agent
        add_vfd(crusher, 2)
        sync_agent.run_once(s, t, sync_agent.LiveState())
        t.execute("UPDATE sync_tracking SET synced_at = '2000-01-01T00:00:00+00:00' WHERE src_id = 1")
        t.commit()
        assert sync_agent.cleanup(t) == 1


class TestDocsAndAudit:
    def test_docs_sent_every_minute(self, agent, table, monkeypatch):
        s, t, crusher, net = agent
        clock = [5000.0]
        monkeypatch.setattr(sync_agent.time, "time", lambda: clock[0])
        net["docs"] = {"analytics_today": {"runtimeSec": 10}}
        live = sync_agent.LiveState()
        sync_agent.run_once(s, t, live)
        assert table.items[("KBM-1#doc", "analytics_today")]["data"]["runtimeSec"] == 10
        net["docs"] = {"analytics_today": {"runtimeSec": 20}}
        clock[0] += 5
        sync_agent.run_once(s, t, live)
        assert table.items[("KBM-1#doc", "analytics_today")]["data"]["runtimeSec"] == 10
        clock[0] += 60
        sync_agent.run_once(s, t, live)
        assert table.items[("KBM-1#doc", "analytics_today")]["data"]["runtimeSec"] == 20

    def test_audit_log_rows_sync(self, agent, table):
        s, t, crusher, net = agent
        crusher.execute("""CREATE TABLE audit_log (id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT, username TEXT, role TEXT, ip TEXT, action TEXT, details TEXT,
            prev TEXT, next TEXT)""")
        crusher.execute("INSERT INTO audit_log(timestamp, username, role, ip, action, details, prev, next) "
                        "VALUES ('2026-12-10 17:00:00', 'admin', 'Administrator', '192.168.1.5', "
                        "'FREQUENCY_SETTING_CHANGED', 'Changed Full Frequency', '30 Hz', '32 Hz')")
        crusher.commit()
        assert sync_agent.run_once(s, t, sync_agent.LiveState()) == 1
        _, body = call("GET /records", READ, params={"site": "KBM-1", "kind": "audit_log"})
        assert body["records"][0]["action"] == "FREQUENCY_SETTING_CHANGED"
        assert body["records"][0]["next"] == "32 Hz"

    def test_read_docs_uses_local_api(self, monkeypatch):
        s = sync_agent.Settings("u", "w", "S", "d", "t", live_url="http://127.0.0.1:8000/api/v1/live")
        seen = []

        def fake_get(url):
            seen.append(url)
            return None if "camera" in url else {"ok": url}
        monkeypatch.setattr(sync_agent, "_get_json", fake_get)
        docs = sync_agent.read_docs(s)
        assert set(docs) == {"analytics_today", "config"}
        assert "http://127.0.0.1:8000/api/v1/analytics?label=Today" in seen

    def test_big_trend_is_thinned_and_huge_doc_dropped(self):
        doc = {"vfd": {"trend": [{"t": i, "hz": 37} for i in range(17280)]}}
        out = sync_agent._shrink("analytics_today", doc)
        assert len(out["vfd"]["trend"]) <= sync_agent.MAX_TREND_POINTS
        assert sync_agent._shrink("config", {"x": "y" * 400_000}) is None

    def test_get_json_handles_errors(self):
        assert sync_agent._get_json("http://127.0.0.1:9/nothing") is None


class TestSettings:
    def test_from_env(self, tmp_path, monkeypatch):
        (tmp_path / ".env").write_text(
            "# cloud\nAWS_API_URL=https://abc.execute-api.ap-southeast-2.amazonaws.com/\n"
            "AWS_WRITE_TOKEN='tok'\nSITE_ID=KBM-1\nSYNC_KINDS=alerts, vfd_logs\n")
        for k in ("AWS_API_URL", "AWS_WRITE_TOKEN", "SITE_ID", "SYNC_KINDS", "DB_PATH",
                  "SYNC_TRACKING_DB"):
            monkeypatch.delenv(k, raising=False)
        monkeypatch.setenv("CRUSHER_BASE", str(tmp_path))
        s = sync_agent.Settings.from_env()
        assert s.api_url.endswith(".com") and s.write_token == "tok"
        assert s.kinds == ("alerts", "vfd_logs")
        assert s.tracking_path == str(tmp_path / "sync_tracking.db")

    def test_missing_and_bad_settings(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CRUSHER_BASE", str(tmp_path))
        for k in ("AWS_API_URL", "AWS_WRITE_TOKEN", "SITE_ID"):
            monkeypatch.delenv(k, raising=False)
        with pytest.raises(SystemExit, match="AWS_API_URL"):
            sync_agent.Settings.from_env()
        monkeypatch.setenv("AWS_API_URL", "u")
        monkeypatch.setenv("AWS_WRITE_TOKEN", "w")
        monkeypatch.setenv("SITE_ID", "S")
        monkeypatch.setenv("SYNC_KINDS", "users")
        with pytest.raises(SystemExit, match="Unknown"):
            sync_agent.Settings.from_env()

    def test_cli_status(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setenv("CRUSHER_BASE", str(tmp_path))
        monkeypatch.setenv("AWS_API_URL", "u")
        monkeypatch.setenv("AWS_WRITE_TOKEN", "w")
        monkeypatch.setenv("SITE_ID", "S")
        monkeypatch.delenv("SYNC_KINDS", raising=False)
        monkeypatch.setenv("DB_PATH", str(tmp_path / "c.db"))
        sync_agent.main(["--status"])
        assert json.loads(capsys.readouterr().out)["pending"] == 0
