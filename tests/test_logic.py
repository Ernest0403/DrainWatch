from datetime import datetime, timedelta, timezone

import mongomock
import pytest

import logic

NOW = datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc)
TS = int(NOW.timestamp()) - 5


def good(**kw):
    d = {"dev": "dw-sim-01", "site": "drain-a", "boot": 7, "seq": 1, "ts": TS, "lvl_cm": 54.2, "lvl_pct": 45.2,
         "rise": 0.0125, "rain": 1, "rain_raw": 1830, "soil": 82, "temp": 28.6, "rh": 91, "state": "WATCH",
         "rssi": -61, "buf": 0}
    d.update(kw)
    return d


@pytest.fixture
def db():
    c = mongomock.MongoClient(tz_aware=True)
    d = c["drainwatch"]
    d.readings.create_index([("dev", 1), ("boot", 1), ("seq", 1)], unique=True)
    return d


def test_valid_reading_is_cleaned():
    doc = logic.clean_reading("dw-sim-01", good(), NOW)
    assert doc["ts"] == datetime.fromtimestamp(TS, timezone.utc) and doc["rx"] == NOW and doc["state"] == "WATCH"


@pytest.mark.parametrize("bad", [
    good(state="FLOOD"), good(rain=3), good(boot="x"), good(seq=True), good(lvl_pct="45"), good(lvl_pct=None),
    good(lvl_cm=9999), good(rh=140), good(soil="wet"), "not a dict", [1, 2]])
def test_bad_readings_are_rejected(bad):
    assert logic.clean_reading("dw-sim-01", bad, NOW) is None


def test_null_optional_fields_are_kept_as_none():
    doc = logic.clean_reading("dw-sim-01", good(temp=None, rh=None, soil=None), NOW)
    assert doc["temp"] is None and doc["rh"] is None and doc["soil"] is None


def test_barrier_mode_and_silence_flag_are_stored_when_sent():
    doc = logic.clean_reading("dw-sim-01", good(bm="close", sil=1), NOW)
    assert doc["bm"] == "close" and doc["sil"] == 1
    assert "bm" not in logic.clean_reading("dw-sim-01", good(), NOW)                     # older firmware sends neither
    assert "sil" not in logic.clean_reading("dw-sim-01", good(bm=None, sil=None), NOW)


@pytest.mark.parametrize("bad", [good(bm="sideways"), good(bm=1), good(sil=2), good(sil="1"), good(sil=-1)])
def test_bad_barrier_mode_or_silence_flag_is_rejected(bad):
    assert logic.clean_reading("dw-sim-01", bad, NOW) is None


def test_latest_reading_keeps_barrier_mode_and_silence(db):
    logic.record_reading(db, logic.clean_reading("dw-sim-01", good(bm="open", sil=0), NOW))
    latest = db.devices.find_one({"_id": "dw-sim-01"})["latest"]
    assert latest["bm"] == "open" and latest["sil"] == 0


@pytest.mark.parametrize("ts", [0, None, "123", 1_000, TS + 3600 * 24, True])
def test_unsynced_or_silly_ts_becomes_server_time(ts):
    assert logic.clean_reading("dw-sim-01", good(ts=ts), NOW)["ts"] == NOW


def test_topic_dev_wins_over_payload_dev():
    assert logic.clean_reading("dw-node-09", good(), NOW)["dev"] == "dw-node-09"


def test_duplicate_reading_is_dropped(db):
    doc = logic.clean_reading("dw-sim-01", good(), NOW)
    assert logic.record_reading(db, doc) is True
    assert logic.record_reading(db, logic.clean_reading("dw-sim-01", good(), NOW)) is False
    assert db.readings.count_documents({}) == 1


def test_same_seq_after_reboot_is_not_a_duplicate(db):
    logic.record_reading(db, logic.clean_reading("dw-sim-01", good(boot=1, seq=1), NOW))
    assert logic.record_reading(db, logic.clean_reading("dw-sim-01", good(boot=2, seq=1), NOW)) is True


def test_replayed_old_reading_does_not_overwrite_latest(db):
    logic.record_reading(db, logic.clean_reading("dw-sim-01", good(seq=10, ts=TS, state="DANGER"), NOW))
    logic.record_reading(db, logic.clean_reading("dw-sim-01", good(seq=3, ts=TS - 600, state="NORMAL", buf=1), NOW))
    d = db.devices.find_one({"_id": "dw-sim-01"})
    assert d["state"] == "DANGER" and d["latest"]["seq"] == 10
    assert db.readings.count_documents({}) == 2


def test_newer_reading_replaces_latest(db):
    logic.record_reading(db, logic.clean_reading("dw-sim-01", good(seq=1, ts=TS - 10, state="NORMAL"), NOW))
    logic.record_reading(db, logic.clean_reading("dw-sim-01", good(seq=2, ts=TS, state="WATCH"), NOW))
    assert db.devices.find_one({"_id": "dw-sim-01"})["state"] == "WATCH"


def test_first_reading_creates_device_online(db):
    logic.record_reading(db, logic.clean_reading("dw-sim-01", good(), NOW))
    d = db.devices.find_one({"_id": "dw-sim-01"})
    assert d["online"] is True and d["last_seen"] == NOW and d["site"] == "drain-a"


def test_status_writes_an_event_only_on_change(db):
    logic.handle_status(db, "dw-sim-01", {"online": True}, NOW)
    logic.handle_status(db, "dw-sim-01", {"online": True}, NOW + timedelta(seconds=1))   # retained re-delivery
    logic.handle_status(db, "dw-sim-01", {"online": False}, NOW + timedelta(seconds=2))
    logic.handle_status(db, "dw-sim-01", {"online": False}, NOW + timedelta(seconds=3))
    kinds = [e["type"] for e in db.events.find({}).sort("ts", 1)]
    assert kinds == ["online", "offline"]
    assert db.devices.find_one({"_id": "dw-sim-01"})["online"] is False


def test_status_thresholds_are_stored_when_valid(db):
    thr = {"watch_pct": 40, "danger_pct": 70, "watch_rise": 0.01, "danger_rise": 0.5}
    logic.handle_status(db, "dw-sim-01", {"online": True, "thr": thr}, NOW)
    assert db.devices.find_one({"_id": "dw-sim-01"})["thresholds"] == thr
    logic.handle_status(db, "dw-sim-01", {"online": True, "thr": {"watch_pct": "x"}}, NOW)
    assert db.devices.find_one({"_id": "dw-sim-01"})["thresholds"] == thr          # junk ignored, old kept


def test_events_are_whitelisted(db):
    logic.handle_event(db, "dw-sim-01", {"type": "state", "from": "NORMAL", "to": "WATCH", "lvl_pct": 51,
                                         "rise": 0.012, "ts": TS, "evil": "x"}, NOW)
    logic.handle_event(db, "dw-sim-01", {"type": "cmd_ack", "cmd": "silence", "ok": True}, NOW)
    logic.handle_event(db, "dw-sim-01", {"type": "something_else"}, NOW)
    logic.handle_event(db, "dw-sim-01", "junk", NOW)
    evs = list(db.events.find({}))
    assert len(evs) == 2 and all("evil" not in e for e in evs)


def test_same_second_reading_replaces_latest(db):
    logic.record_reading(db, logic.clean_reading("dw-sim-01", good(seq=1, ts=TS, state="NORMAL"), NOW))
    logic.record_reading(db, logic.clean_reading("dw-sim-01", good(seq=2, ts=TS, state="WATCH"), NOW))
    assert db.devices.find_one({"_id": "dw-sim-01"})["latest"]["seq"] == 2


# --- possible blockage: feed(level %, rain, seconds) sends one reading a second and returns the events ---

@pytest.fixture
def drain(db):
    clock = {"t": TS - 5000, "seq": 0}

    def feed(lvl, rain, secs, buf=0, skip=0):
        out = []
        clock["t"] += skip
        for _ in range(secs):
            clock["t"] += 1; clock["seq"] += 1
            doc = logic.clean_reading("dw-sim-01", good(seq=clock["seq"], ts=clock["t"], lvl_pct=lvl, rain=rain, buf=buf), NOW)
            assert logic.record_reading(db, doc)
            ev = logic.check_blockage(db, doc, 30)
            if ev: out.append(ev)
        return out

    feed.blocked = lambda: db.devices.find_one({"_id": "dw-sim-01"})["drain"]["blocked"]
    return feed


def test_blockage_when_water_stays_after_rain(drain):
    assert drain(42, 1, 40) == []                                # raining: no conclusion
    assert drain(42, 0, 30) == [] and not drain.blocked()
    (ev,) = drain(42, 0, 30)                                     # one event, not one per reading
    assert ev["type"] == "blockage" and ev["on"] is True and ev["lvl_pct"] == 42 and drain.blocked()


def test_no_blockage_without_rain_or_when_nearly_empty(drain):
    assert drain(60, 0, 100) == []                               # high but it never rained
    assert drain(20, 1, 10) + drain(20, 0, 100) == []            # rained but too little water


def test_no_blockage_while_the_drain_empties(drain):
    drain(70, 2, 10)
    assert [e for lvl in range(70, 20, -5) for e in drain(lvl, 0, 25)] == []


def test_blockage_clears_when_the_water_falls(drain):
    drain(60, 1, 5); drain(60, 0, 40)
    assert drain.blocked()
    assert drain(54, 0, 7) == []                                 # fewer than half of the last 15 readings
    (ev,) = drain(54, 0, 1)
    assert ev["on"] is False and not drain.blocked()
    assert [e["on"] for e in drain(54, 0, 40)] == [True]         # stuck again at the lower level
    assert [e["on"] for e in drain(10, 0, 8)] == [False]


def test_new_rain_restarts_the_wait_and_keeps_an_existing_warning(drain):
    drain(42, 1, 5); drain(42, 0, 20); drain(42, 1, 1)
    assert drain(42, 0, 20) == []
    drain(42, 0, 20)
    assert drain.blocked()
    assert drain(45, 1, 50) == [] and drain.blocked()


def test_sensor_noise_does_not_hide_a_blockage(drain):
    drain(42, 1, 5)
    evs = [e for i in range(40) for e in drain(42 + (i % 3) - 1, 0, 1)]
    assert [e["on"] for e in evs] == [True]


def test_sensor_jumps_do_not_start_or_clear_a_warning(drain):
    """Jumps like the real sensor's: one or two readings far above or below the level."""
    def jumpy(secs):
        return [e for i in range(secs) for e in drain(58 if i % 17 == 5 else 33 if i % 23 == 9 else 43, 0, 1)]
    drain(43, 1, 20)
    assert [e["on"] for e in jumpy(60)] == [True]
    assert jumpy(120) == [] and drain.blocked()


def test_gap_and_replayed_readings_do_not_count_as_waiting(drain):
    drain(42, 1, 5); drain(42, 0, 10)
    assert drain(42, 0, 60, buf=1) == []                         # replayed after an outage
    assert drain(42, 0, 20, skip=100) == []                      # the wait starts again after the gap


def test_blockage_event_is_stored(db):
    logic.handle_event(db, "dw-sim-01", {"type": "blockage", "on": True, "lvl_pct": 42, "rise": 0, "ts": TS}, NOW)
    assert db.events.find_one({"type": "blockage"})["on"] is True
