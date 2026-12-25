import json
import queue
from datetime import datetime, timedelta, timezone

import mongomock
import pytest

import logic
from app import create_app, validate_cmd


class FakeBus:
    def __init__(self, connected=True):
        self.ok, self.sent, self.q = connected, [], queue.Queue()

    def connected(self): return self.ok
    def publish_cmd(self, dev, cmd):
        if not self.ok: return False
        self.sent.append((dev, cmd)); return True
    def subscribe(self): return self.q
    def unsubscribe(self, q): pass


NOW = datetime.now(timezone.utc)


def reading(seq, state="NORMAL", lvl=30.0, rise=0.0, rain=0, ago=0):
    ts = int((NOW - timedelta(seconds=ago)).timestamp())
    return {"dev": "dw-sim-01", "site": "drain-a", "boot": 1, "seq": seq, "ts": ts, "lvl_cm": lvl * 1.2,
            "lvl_pct": lvl, "rise": rise, "rain": rain, "rain_raw": 4000, "soil": 70, "temp": 27.0, "rh": 80,
            "state": state, "rssi": -60, "buf": 0}


@pytest.fixture
def env(tmp_path, monkeypatch):
    d = mongomock.MongoClient(tz_aware=True)["drainwatch"]
    d.readings.create_index([("dev", 1), ("boot", 1), ("seq", 1)], unique=True)
    bus = FakeBus()
    app = create_app(d, bus)
    app.template_folder = str(tmp_path)
    (tmp_path / "index.html").write_text("<script>window.DW_CONFIG = {{ cfg|tojson }};</script>")
    return d, bus, app.test_client()


def test_devices_events_and_unix_seconds(env):
    d, bus, c = env
    for i, st in enumerate(["NORMAL", "WATCH", "DANGER"]):
        logic.record_reading(d, logic.clean_reading("dw-sim-01", reading(i + 1, st, ago=10 - i), NOW))
    logic.handle_event(d, "dw-sim-01", {"type": "state", "from": "WATCH", "to": "DANGER", "ts": int(NOW.timestamp())}, NOW)
    dev = c.get("/api/devices").get_json()[0]
    assert dev["dev"] == "dw-sim-01" and dev["state"] == "DANGER" and dev["online"] is True
    assert isinstance(dev["last_seen"], int) and isinstance(dev["latest"]["ts"], int) and "rx" not in dev["latest"]
    assert "_id" not in dev["latest"]
    ev = c.get("/api/events?dev=dw-sim-01&limit=5").get_json()
    assert ev[0]["type"] == "state" and isinstance(ev[0]["ts"], int)


def test_history_1h_is_raw_with_state_and_buf(env):
    d, bus, c = env
    for i in range(5):
        logic.record_reading(d, logic.clean_reading("dw-sim-01", reading(i + 1, ago=100 - i * 10), NOW))
    rows = c.get("/api/history?dev=dw-sim-01&range=1h").get_json()
    assert len(rows) == 5 and rows == sorted(rows, key=lambda r: r["ts"])
    assert set(rows[0]) >= {"ts", "lvl_pct", "lvl_max", "rise", "rain", "buf", "state"}


def test_history_rejects_bad_input(env):
    _, _, c = env
    assert c.get("/api/history?dev=dw-sim-01&range=3y").status_code == 400
    assert c.get("/api/history?dev=../x&range=1h").status_code == 400
    assert c.get("/api/events?dev=a/b").status_code == 400
    assert c.get("/api/events?dev=dw-sim-01&limit=abc").status_code == 400


def test_cmd_publishes_validated_json(env):
    _, bus, c = env
    r = c.post("/api/cmd", json={"dev": "dw-sim-01", "cmd": "barrier", "mode": "close", "extra": "dropped"})
    assert r.status_code == 202 and bus.sent == [("dw-sim-01", {"cmd": "barrier", "mode": "close"})]


@pytest.mark.parametrize("body", [
    {"dev": "dw-sim-01", "cmd": "reboot"}, {"dev": "dw-sim-01", "cmd": "barrier", "mode": "x"},
    {"dev": "#", "cmd": "silence"}, {"dev": "a/b", "cmd": "silence"}, {"dev": "+", "cmd": "silence"}, {"cmd": "silence"},
    {"dev": "dw-sim-01", "cmd": "set_thresholds", "watch_pct": 90, "danger_pct": 80, "watch_rise": 0.01, "danger_rise": 0.5},
    {"dev": "dw-sim-01", "cmd": "set_thresholds", "watch_pct": "5", "danger_pct": 80, "watch_rise": 0.01, "danger_rise": 0.5}])
def test_cmd_rejects_bad_requests(env, body):
    _, bus, c = env
    assert c.post("/api/cmd", json=body).status_code == 400 and bus.sent == []


def test_cmd_without_broker_is_503(env):
    _, bus, c = env
    bus.ok = False
    assert c.post("/api/cmd", json={"dev": "dw-sim-01", "cmd": "silence"}).status_code == 503
    assert c.get("/healthz").status_code == 503


def test_set_thresholds_is_forwarded(env):
    _, bus, c = env
    body = {"dev": "dw-sim-01", "cmd": "set_thresholds", "watch_pct": 40, "danger_pct": 70, "watch_rise": 0.01, "danger_rise": 0.4}
    assert c.post("/api/cmd", json=body).status_code == 202
    assert bus.sent[0][1]["danger_rise"] == 0.4


def test_index_injects_live_config(env):
    _, _, c = env
    html = c.get("/?dev=dw-sim-01").get_data(as_text=True)
    assert '"live": true' in html and '"dev": "dw-sim-01"' in html


def test_site_name_for_default_node_comes_from_dw_site(env, monkeypatch):
    d, _, c = env
    d.devices.insert_many([{"_id": "dw-node-01", "site": "drain-a"}, {"_id": "dw-sim-01", "site": "Sim drain"}])
    monkeypatch.setenv("DW_SITE", "Drain A, USM Penang")
    assert '"site": "Drain A, USM Penang"' in c.get("/").get_data(as_text=True)               # default node
    assert '"site": "Sim drain"' in c.get("/?dev=dw-sim-01").get_data(as_text=True)            # others keep their own
    monkeypatch.delenv("DW_SITE")
    assert '"site": "drain-a"' in c.get("/").get_data(as_text=True)                           # no env: what the node says


def test_stream_sends_queued_lines(env):
    _, bus, c = env
    bus.q.put('event: telemetry\ndata: {"dev": "x"}\n\n')
    resp = c.get("/api/stream", buffered=False)
    first = next(resp.response)
    assert resp.mimetype == "text/event-stream" and b"event: telemetry" in first
    resp.close()


def test_history_buckets_have_state_i_and_unix_ts(env):
    d, bus, c = env
    base = int((NOW - timedelta(hours=5)).timestamp())
    base -= base % 3600                                  # start of an hour, so buckets are predictable
    plan = [(0, "NORMAL", 20), (20, "NORMAL", 22), (70, "WATCH", 55), (80, "DANGER", 85), (95, "WATCH", 60)]
    for i, (sec, st, lvl) in enumerate(plan):
        r = reading(i + 1, st, lvl=lvl)
        r["ts"] = base + sec                             # seconds from the hour start: buckets 0, 1 minute
        logic.record_reading(d, logic.clean_reading("dw-sim-01", r, NOW))
    rows = c.get("/api/history?dev=dw-sim-01&range=6h").get_json()
    assert [r["ts"] for r in rows] == [base, base + 60]
    assert rows[0]["state_i"] == 0 and rows[1]["state_i"] == 2          # worst state in the bucket
    assert rows[0]["lvl_pct"] == 21.0 and rows[1]["lvl_max"] == 85
    assert all(r["buf"] == 0 for r in rows)


def test_history_24h_uses_5_minute_buckets(env):
    d, bus, c = env
    base = int((NOW - timedelta(hours=3)).timestamp()); base -= base % 3600
    for i, sec in enumerate([10, 200, 310, 700]):
        r = reading(i + 1); r["ts"] = base + sec
        logic.record_reading(d, logic.clean_reading("dw-sim-01", r, NOW))
    rows = c.get("/api/history?dev=dw-sim-01&range=24h").get_json()
    assert [r["ts"] - base for r in rows] == [0, 300, 600]


def test_devices_reports_a_possible_blockage(env):
    d, _, c = env
    for i in range(40):                                  # one reading a second: 5 with rain, then dry
        doc = logic.clean_reading("dw-sim-01", reading(i + 1, lvl=42, rain=1 if i < 5 else 0, ago=40 - i), NOW)
        logic.record_reading(d, doc)
        if i == 0: assert c.get("/api/devices").get_json()[0]["blocked"] is False
        logic.check_blockage(d, doc, 15)
    assert c.get("/api/devices").get_json()[0]["blocked"] is True


def changes(d, *steps):
    """Store state changes given as (seconds ago, from, to)."""
    for ago, old, new in steps:
        logic.handle_event(d, "dw-sim-01", {"type": "state", "from": old, "to": new,
                                            "ts": int((NOW - timedelta(seconds=ago)).timestamp())}, NOW)


def get_summary(c, rng="1h"):
    return c.get(f"/api/summary?dev=dw-sim-01&range={rng}").get_json()


def test_summary_counts_a_warning_once_and_times_watch_to_danger(env):
    d, bus, c = env
    changes(d, (300, "NORMAL", "WATCH"), (280, "WATCH", "DANGER"), (260, "DANGER", "WATCH"),
            (250, "WATCH", "DANGER"), (200, "DANGER", "NORMAL"),
            (100, "NORMAL", "WATCH"), (90, "WATCH", "NORMAL"))
    assert get_summary(c) == {"warnings": 2, "dangers": 1, "timed": 1, "lead_s": 20.0}


def test_summary_jump_straight_to_danger_is_no_warning_time(env):
    d, bus, c = env
    changes(d, (300, "NORMAL", "WATCH"), (270, "WATCH", "DANGER"), (260, "DANGER", "NORMAL"),
            (100, "NORMAL", "DANGER"))
    assert get_summary(c) == {"warnings": 2, "dangers": 2, "timed": 2, "lead_s": 15.0}


def test_summary_leaves_out_a_warning_with_a_missing_change(env):
    d, bus, c = env
    changes(d, (500, "WATCH", "DANGER"), (480, "DANGER", "NORMAL"),        # start of the Watch lost
            (300, "NORMAL", "WATCH"), (200, "DANGER", "NORMAL"),           # the change to Danger lost
            (100, "NORMAL", "WATCH"), (60, "NORMAL", "WATCH"), (50, "WATCH", "DANGER"))  # return to Normal lost
    assert get_summary(c) == {"warnings": 4, "dangers": 3, "timed": 1, "lead_s": 10.0}


def test_summary_follows_the_range_and_keeps_an_old_warning_still_going(env):
    d, bus, c = env
    changes(d, (20000, "NORMAL", "WATCH"), (19990, "WATCH", "NORMAL"),
            (4000, "NORMAL", "WATCH"), (3000, "WATCH", "DANGER"))           # began before the last hour
    assert get_summary(c) == {"warnings": 1, "dangers": 1, "timed": 1, "lead_s": 1000.0}
    assert get_summary(c, "6h")["warnings"] == 2


def test_summary_keeps_the_order_of_changes_in_the_same_second(env):
    d, bus, c = env
    changes(d, (100, "NORMAL", "WATCH"), (100, "WATCH", "DANGER"))
    assert get_summary(c) == {"warnings": 1, "dangers": 1, "timed": 1, "lead_s": 0.0}


def test_summary_without_events_and_bad_input(env):
    d, bus, c = env
    assert get_summary(c) == {"warnings": 0, "dangers": 0, "timed": 0, "lead_s": None}
    assert c.get("/api/summary?dev=dw-sim-01&range=2h").status_code == 400
    assert c.get("/api/summary?dev=a/b&range=1h").status_code == 400
