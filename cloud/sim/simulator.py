# cloud/sim/simulator.py: a fake node. Lets you build and test the whole backend without hardware.
# It follows the telemetry/event/status/cmd contract and the Watch/Danger rules of the firmware.
import argparse
import json
import math
import os
import random
import time

import paho.mqtt.client as mqtt

STATES = ("NORMAL", "WATCH", "DANGER")
# same defaults as struct Config in DrainWatch.ino; rise thresholds are in cm/s
DEFAULT_THR = {"watch_pct": 50.0, "danger_pct": 80.0, "watch_rise": 0.0083, "danger_rise": 0.5}
DEPTH_CM = 4.0
SOIL_SAT, HOLD_S = 80, 2                      # wet-soil limit and downgrade hold, as in the firmware
RISE_WIN_S, FAST_WIN_S = 10, 3                # rise windows: reported rise and Watch; sudden Danger rise


def evaluate(lvl_pct, rise, rain, soil, thr):
    """Target state index, with the same rules as evaluateState() in the firmware."""
    watch_rise = thr["watch_rise"] / 2 if soil >= SOIL_SAT else thr["watch_rise"]
    if lvl_pct >= thr["danger_pct"] or rise >= thr["danger_rise"]:
        return 2
    if lvl_pct >= thr["watch_pct"] or (rain > 0 and rise >= watch_rise):
        return 1
    return 0


def valid_thr(c):
    k = ("watch_pct", "danger_pct", "watch_rise", "danger_rise")
    if not all(isinstance(c.get(x), (int, float)) and not isinstance(c.get(x), bool) for x in k):
        return False
    return 0 < c["watch_pct"] < c["danger_pct"] <= 100 and 0 < c["watch_rise"] < c["danger_rise"]


class Node:
    def __init__(self, dev, site="Sim drain", period_min=20.0, speed=1.0, ts0=False, blocked=False):
        self.dev, self.site, self.period, self.speed, self.ts0 = dev, site, period_min * 60, speed, ts0
        self.boot, self.seq = random.randrange(1, 2**31), 0      # new boot ID per start, seq from 0
        self.thr, self.state, self.clear_since = dict(DEFAULT_THR), 0, None
        self.barrier, self.silenced, self.test_until = "auto", False, 0.0
        self.t0, self.blocked = time.time(), blocked

    def lvl(self, sim_t):                      # storm curve: 20% rising to 95% and back, repeating
        lp = 20 + 75 * math.sin(math.pi * self.phase(sim_t)) ** 2
        return max(lp, 60) if self.blocked and self.phase(sim_t) >= 0.5 else lp   # blocked: stuck at 60% until the next storm

    def phase(self, sim_t):
        return (sim_t % self.period) / self.period

    def reading(self, now):
        """Advance the node to wall time `now`. Return (telemetry, state-change event or None)."""
        sim_t = (now - self.t0) * self.speed
        lp = self.lvl(sim_t)
        slow, fast = ((lp - self.lvl(sim_t - w)) / 100 * DEPTH_CM / w for w in (RISE_WIN_S, FAST_WIN_S))  # cm/s
        rise = fast if fast >= self.thr["danger_rise"] else slow
        ph = self.phase(sim_t)
        rain = 2 if 0.15 < ph < 0.6 else 1 if 0.1 < ph <= 0.15 or 0.6 <= ph < 0.7 else 0
        soil = round(60 + 35 * ph)
        target, event = evaluate(lp, rise, rain, soil, self.thr), None
        if target > self.state:
            self.clear_since, new = None, target
        elif target < self.state:                                   # step down only after HOLD_S clear
            self.clear_since = self.clear_since or sim_t
            new = target if sim_t - self.clear_since >= HOLD_S else self.state
        else:
            self.clear_since, new = None, self.state
        if new != self.state:
            event = {"type": "state", "from": STATES[self.state], "to": STATES[new], "dev": self.dev,
                     "ts": int(now), "lvl_pct": round(lp, 1), "rise": round(rise, 4)}
            self.state = new
            self.silenced = False                                   # a state change turns the buzzer back on
        self.seq += 1
        return {"dev": self.dev, "site": self.site, "boot": self.boot, "seq": self.seq,
                "ts": 0 if self.ts0 else int(now), "lvl_cm": round(lp / 100 * DEPTH_CM, 1),
                "lvl_pct": round(lp, 1), "rise": round(rise, 4), "rain": rain,
                "rain_raw": 4095 - rain * 1200, "soil": soil, "temp": round(27.5 + random.uniform(-.3, .3), 1),
                "rh": round(85 + random.uniform(-2, 2)), "state": STATES[self.state],
                "rssi": random.randint(-68, -55), "buf": 0,
                "bm": self.barrier, "sil": int(self.silenced)}, event

    def status(self):
        """Body of the retained status message: online plus the thresholds in force."""
        return {"online": True, "thr": dict(self.thr)}

    def interval(self):
        return (10 if self.state == 0 else 2) / self.speed

    def command(self, c):
        """Apply a command. Return the cmd_ack event body."""
        name = c.get("cmd") if isinstance(c, dict) else None
        ack = {"type": "cmd_ack", "cmd": name, "ok": True}
        if name == "silence":
            self.silenced = True
        elif name == "test_alarm":
            self.silenced = False                                   # the node un-silences itself for the test
            self.test_until = time.time() + 5
        elif name == "barrier" and c.get("mode") in ("auto", "open", "close"):
            self.barrier = c["mode"]
        elif name == "set_thresholds" and valid_thr(c):
            self.thr = {k: float(c[k]) for k in DEFAULT_THR}
        else:
            ack.update(ok=False, detail="bad command")
        return ack


def run(a):
    node = Node(a.dev, period_min=a.period, speed=a.speed, ts0=a.ts0, blocked=a.blocked)
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=a.dev)
    client.will_set(f"drainwatch/{a.dev}/status", json.dumps({"online": False}), qos=1, retain=True)

    def pub(kind, obj, retain=False, qos=0):
        client.publish(f"drainwatch/{a.dev}/{kind}", json.dumps(obj), qos=qos, retain=retain)

    def on_connect(c, userdata, flags, rc, props):
        if rc == 0:
            c.subscribe(f"drainwatch/{a.dev}/cmd", qos=1)
            pub("status", node.status(), retain=True, qos=1)

    def on_message(c, userdata, msg):
        try:
            ack = node.command(json.loads(msg.payload))
        except ValueError:
            ack = {"type": "cmd_ack", "cmd": None, "ok": False, "detail": "not JSON"}
        ack.update(dev=a.dev, ts=int(time.time()))
        pub("event", ack)
        if ack["cmd"] == "set_thresholds" and ack["ok"]:
            pub("status", node.status(), retain=True, qos=1)         # report the new thresholds, like the firmware

    client.on_connect, client.on_message = on_connect, on_message
    client.reconnect_delay_set(1, 10)
    client.connect_async(a.host, a.port, keepalive=30)
    client.loop_start()
    start, buffer, offline_until, next_at = time.time(), [], 0.0, 0.0
    while True:
        now = time.time()
        if a.crash_at and now - start >= a.crash_at:
            os._exit(1)                                  # no DISCONNECT sent: the broker publishes the last will
        if a.offline_at and offline_until == 0 and now - start >= a.offline_at:
            offline_until = now + a.offline_for          # pretend Wi-Fi is down: queue instead of publish
        if offline_until and now >= offline_until:        # link is back: replay, oldest first, buf = 1
            for r in buffer:
                pub("telemetry", r)
                time.sleep(0.05)
            buffer, offline_until, a.offline_at = [], 0.0, 0
        if now >= next_at:
            r, ev = node.reading(now)
            if offline_until:
                r["buf"] = 1
                buffer.append(r)
            else:
                pub("telemetry", r)
                if ev:
                    pub("event", ev)
                if random.random() < a.dup_rate:
                    pub("telemetry", r)                  # duplicate delivery: ingest must drop it
            next_at = now + node.interval()
        time.sleep(0.1)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="DrainWatch fake node")
    p.add_argument("--dev", default="dw-sim-01")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=1883)
    p.add_argument("--period", type=float, default=20, help="storm length in minutes")
    p.add_argument("--speed", type=float, default=1, help="1 = real time, 10 = ten times faster")
    p.add_argument("--offline-at", type=float, default=0, help="seconds after start to simulate a Wi-Fi drop")
    p.add_argument("--offline-for", type=float, default=60, help="how long the drop lasts, seconds")
    p.add_argument("--dup-rate", type=float, default=0, help="chance of sending a reading twice, 0 to 1")
    p.add_argument("--ts0", action="store_true", help="send ts = 0, like a node whose clock is not synced")
    p.add_argument("--blocked", action="store_true", help="the water stops falling at 60%% after each storm, like a blocked drain")
    p.add_argument("--crash-at", type=float, default=0, help="seconds after start to die without DISCONNECT")
    run(p.parse_args())
