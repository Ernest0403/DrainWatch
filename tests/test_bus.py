import json
from types import SimpleNamespace

import pytest

from bus import Bus, clean_thr

THR = {"watch_pct": 50, "danger_pct": 80, "watch_rise": 0.0083, "danger_rise": 0.5}


def feed(topic, payload):
    """Run one MQTT message through a Bus that is not connected; return what a browser would receive."""
    bus = Bus("127.0.0.1", 1883)
    q = bus.subscribe()
    bus._on_message(None, None, SimpleNamespace(topic=topic, payload=json.dumps(payload).encode()))
    return None if q.empty() else q.get_nowait()


def test_status_passes_the_nodes_thresholds_to_the_browsers():
    line = feed("drainwatch/dw-node-01/status", {"online": True, "thr": THR})
    assert line.startswith("event: status" + chr(10))
    body = json.loads(line.split("data: ", 1)[1])
    assert body == {"dev": "dw-node-01", "online": True, "thr": THR}


@pytest.mark.parametrize("thr", [None, "x", {}, {**THR, "watch_pct": "50"}, {**THR, "danger_rise": None},
                                 {**THR, "watch_pct": True}, {**THR, "danger_pct": 5000}])
def test_status_without_valid_thresholds_has_no_thr(thr):
    body = json.loads(feed("drainwatch/dw-node-01/status", {"online": False, "thr": thr}).split("data: ", 1)[1])
    assert body == {"dev": "dw-node-01", "online": False}


def test_clean_thr_keeps_only_the_four_keys():
    assert clean_thr({**THR, "extra": 1}) == THR


def test_telemetry_keeps_barrier_mode_and_silence_and_fixes_unsynced_ts():
    line = feed("drainwatch/dw-node-01/telemetry", {"ts": 0, "bm": "close", "sil": 1, "state": "DANGER"})
    body = json.loads(line.split("data: ", 1)[1])
    assert body["bm"] == "close" and body["sil"] == 1 and body["ts"] > 1_577_836_800
