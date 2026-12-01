import simulator as s


def test_rules_match_the_agreed_table():
    thr = s.DEFAULT_THR
    assert s.evaluate(30, 1.2, 1, 50, thr) == 1      # raining and rising: Watch
    assert s.evaluate(30, 1.2, 0, 50, thr) == 0      # same, dry: Normal
    assert s.evaluate(20, 3.5, 0, 50, thr) == 2      # fast rise needs no rain
    assert s.evaluate(30, 0.6, 1, 85, thr) == 1      # wet soil halves the Watch rise
    assert s.evaluate(20, 0.6, 0, 85, thr) == 0      # ...but does not replace rain
    assert s.evaluate(50, 0, 0, 0, thr) == 1 and s.evaluate(80, 0, 0, 0, thr) == 2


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
    assert n.command({"cmd": "set_thresholds", "watch_pct": 40, "danger_pct": 70, "watch_rise": 1, "danger_rise": 2})["ok"]
    assert n.thr["watch_pct"] == 40.0
    assert not n.command({"cmd": "set_thresholds", "watch_pct": 90, "danger_pct": 70, "watch_rise": 1, "danger_rise": 2})["ok"]
    assert not n.command({"cmd": "explode"})["ok"]
