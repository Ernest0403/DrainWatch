import simulator as s


def test_rules_match_the_firmware():
    thr = s.DEFAULT_THR                               # rise in cm/s: Watch 0.0083 (0.0042 wet soil), Danger 0.5
    assert s.evaluate(30, 0.01, 1, 50, thr) == 1      # raining and rising: Watch
    assert s.evaluate(30, 0.01, 0, 50, thr) == 0      # same, dry: Normal
    assert s.evaluate(20, 0.6, 0, 50, thr) == 2       # fast rise needs no rain
    assert s.evaluate(30, 0.005, 1, 50, thr) == 0     # below the Watch rise with dry soil
    assert s.evaluate(30, 0.005, 1, 85, thr) == 1     # wet soil halves the Watch rise
    assert s.evaluate(20, 0.005, 0, 85, thr) == 0     # ...but does not replace rain
    assert s.evaluate(50, 0, 0, 0, thr) == 1 and s.evaluate(80, 0, 0, 0, thr) == 2


def test_rise_is_in_cm_per_second():
    n = s.Node("dw-sim-01")                           # default 20 min storm, real time
    rises = [n.reading(n.t0 + i)[0]["rise"] for i in range(0, 20 * 60, 5)]
    assert max(rises) > 0.005 and min(rises) < -0.005  # the storm rises and falls...
    assert max(abs(r) for r in rises) < 0.01           # ...at drain speeds in cm/s, not cm/min


def test_node_walks_through_the_states_and_seq_counts_up():
    n = s.Node("dw-sim-01", period_min=1, speed=1)
    seen, seqs, events = set(), [], []
    for i in range(0, 60 * 5):                        # five simulated storm cycles, 1 s apart
        r, ev = n.reading(n.t0 + i)
        seen.add(r["state"]); seqs.append(r["seq"])
        if ev: events.append((ev["from"], ev["to"]))
    assert seen == {"NORMAL", "WATCH", "DANGER"} and seqs == sorted(seqs) and seqs[0] == 1
    assert ("NORMAL", "WATCH") in events or ("NORMAL", "DANGER") in events


def test_ts0_mode_and_commands():
    n = s.Node("dw-sim-01", ts0=True)
    assert n.reading(n.t0)[0]["ts"] == 0
    assert n.command({"cmd": "barrier", "mode": "close"})["ok"] and n.barrier == "close"
    assert not n.command({"cmd": "barrier", "mode": "sideways"})["ok"]
    assert n.command({"cmd": "set_thresholds", "watch_pct": 40, "danger_pct": 70, "watch_rise": 0.01, "danger_rise": 0.5})["ok"]
    assert n.thr["watch_pct"] == 40.0
    assert not n.command({"cmd": "set_thresholds", "watch_pct": 90, "danger_pct": 70, "watch_rise": 0.01, "danger_rise": 0.5})["ok"]
    assert not n.command({"cmd": "explode"})["ok"]


def test_telemetry_reports_barrier_mode_and_silence_like_the_firmware():
    n = s.Node("dw-sim-01")
    assert n.reading(n.t0)[0]["bm"] == "auto" and n.reading(n.t0)[0]["sil"] == 0
    n.command({"cmd": "barrier", "mode": "open"}); n.command({"cmd": "silence"})
    r = n.reading(n.t0)[0]
    assert r["bm"] == "open" and r["sil"] == 1
    n.command({"cmd": "test_alarm"})                       # the test un-silences the buzzer
    assert n.reading(n.t0)[0]["sil"] == 0
    n.command({"cmd": "silence"})
    n.state = 1                                            # a state change un-silences it too
    n.reading(n.t0 + 60 * 20 * 0.5)                        # storm peak: target state is higher or lower than 1
    assert n.silenced is False


def test_status_carries_the_thresholds_in_force():
    n = s.Node("dw-sim-01")
    assert n.status() == {"online": True, "thr": {"watch_pct": 50.0, "danger_pct": 80.0,
                                                  "watch_rise": 0.0083, "danger_rise": 0.5}}
    n.command({"cmd": "set_thresholds", "watch_pct": 40, "danger_pct": 70, "watch_rise": 0.01, "danger_rise": 0.5})
    assert n.status()["thr"]["watch_pct"] == 40.0


def test_sudden_rise_uses_the_short_window():
    n = s.Node("d")
    n.lvl = lambda t: 10 + 40 * (t >= 100)             # 1.6 cm jump at t = 100 s
    assert n.reading(n.t0 + 101)[0]["rise"] > 0.5      # 3 s window catches it
    assert n.reading(n.t0 + 105)[0]["rise"] == 0.16    # then the 10 s window
    assert n.reading(n.t0 + 111)[0]["rise"] == 0


def test_blocked_drain_stays_at_60_percent_after_the_storm():
    n, ok = s.Node("d", blocked=True), s.Node("d")
    late = 0.95 * 20 * 60                              # near the end of the 20 min storm: rain is over
    assert n.reading(n.t0 + late)[0]["lvl_pct"] == 60 and n.reading(n.t0 + late)[0]["rain"] == 0
    assert ok.reading(ok.t0 + late)[0]["lvl_pct"] < 25
