"""End-to-end check without hardware, MongoDB or Mosquitto: a pure-Python test broker (amqtt) plus
mongomock. Starts broker, ingest, dashboard bus and fake nodes, then asserts on the result.
Run: pip install amqtt mongomock && python tests/e2e_local.py"""
import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

import mongomock
import paho.mqtt.client as mqtt
from amqtt.broker import Broker

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in ("cloud/ingest", "cloud/sim", "dashboard"):
    sys.path.insert(0, os.path.join(ROOT, p))
import ingest, logic                    # noqa: E402
from app import create_app              # noqa: E402
from bus import Bus                     # noqa: E402

PORT = 18830
cfg = {"listeners": {"default": {"type": "tcp", "bind": f"127.0.0.1:{PORT}"}}, "sys_interval": 0,
       "auth": {"allow-anonymous": True}, "topic-check": {"enabled": False}}


async def broker_main():
    await Broker(cfg).start()
    while True:
        await asyncio.sleep(3600)


threading.Thread(target=lambda: asyncio.run(broker_main()), daemon=True).start()
time.sleep(2)

db = mongomock.MongoClient(tz_aware=True)["drainwatch"]
db.readings.create_index([("dev", 1), ("boot", 1), ("seq", 1)], unique=True)
ing = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="dw-ingest")
ing.on_connect, ing.on_message = ingest.make_handlers(db, block_after_s=2)      # the fake storms last 20 s
ing.connect("127.0.0.1", PORT); ing.loop_start()
bus = Bus("127.0.0.1", PORT); bus.start()
os.makedirs("/tmp/e2e_tpl", exist_ok=True)
open("/tmp/e2e_tpl/index.html", "w").write("{{ cfg|tojson }}")
app = create_app(db, bus); app.template_folder = "/tmp/e2e_tpl"
web = app.test_client()
stream, lines = bus.subscribe(), []
threading.Thread(target=lambda: [lines.append(stream.get()) for _ in iter(int, 1)], daemon=True).start()   # read like a browser
time.sleep(1)

sim = os.path.join(ROOT, "cloud/sim/simulator.py")
base = [sys.executable, sim, "--port", str(PORT), "--speed", "60", "--period", "20"]
procs = [subprocess.Popen(base + ["--dev", "dw-sim-01", "--dup-rate", "0.3", "--offline-at", "6", "--offline-for", "6"]),
         subprocess.Popen(base + ["--dev", "dw-sim-02", "--crash-at", "5"]),
         subprocess.Popen(base + ["--dev", "dw-sim-03", "--ts0"]),
         subprocess.Popen(base + ["--dev", "dw-sim-04", "--blocked"])]
time.sleep(3)
r = web.post("/api/cmd", json={"dev": "dw-sim-01", "cmd": "barrier", "mode": "close"})
assert r.status_code == 202, r.data
time.sleep(30)
for p in procs:
    p.kill()

ok = True
def check(name, cond, extra=""):
    global ok
    ok &= bool(cond)
    print(("PASS " if cond else "FAIL ") + name, extra)

n1 = db.readings.count_documents({"dev": "dw-sim-01"})
seqs = sorted(d["seq"] for d in db.readings.find({"dev": "dw-sim-01"}))
check("readings stored", n1 > 20, f"({n1})")
check("no duplicate (boot, seq) despite --dup-rate 0.3", len(seqs) == len(set(seqs)))
check("no gaps in seq after the offline replay", seqs == list(range(1, seqs[-1] + 1)) or seqs[-1] - len(seqs) <= 1,
      f"(max {seqs[-1]}, stored {len(seqs)})")
check("replayed readings kept buf=1", db.readings.count_documents({"dev": "dw-sim-01", "buf": 1}) > 0)
dev = db.devices.find_one({"_id": "dw-sim-01"})
check("latest is the newest reading, not a replay", dev["latest"]["seq"] >= seqs[-1] - 2, f"(latest {dev['latest']['seq']})")
types = {e["type"] for e in db.events.find({"dev": "dw-sim-01"})}
check("state events stored", "state" in types, str(types))
check("command was acknowledged by the node", "cmd_ack" in types and "cmd" in types)
d2 = db.devices.find_one({"_id": "dw-sim-02"})
check("last will marked the crashed node offline", d2 and d2["online"] is False and
      db.events.count_documents({"dev": "dw-sim-02", "type": "offline"}) == 1, str(d2 and d2.get("online")))
d3 = db.readings.find_one({"dev": "dw-sim-03"})
check("ts=0 became server time", d3 and d3["ts"] > datetime(2020, 1, 1, tzinfo=timezone.utc), str(d3 and d3["ts"]))
lines = list(lines)
tele = [json.loads(l.split("data: ", 1)[1]) for l in lines if l.startswith("event: telemetry")]
check("SSE carried telemetry for every node with int ts", {t["dev"] for t in tele} >= {"dw-sim-01", "dw-sim-03"}
      and all(isinstance(t["ts"], int) and t["ts"] > 1_577_836_800 for t in tele), f"({len(tele)} messages)")
status = [json.loads(l.split("data: ", 1)[1]) for l in lines if l.startswith("event: status")]
check("SSE carried status as {dev, online, thr}", any(x["online"] and set(x["thr"]) ==
      {"watch_pct", "danger_pct", "watch_rise", "danger_rise"} for x in status), f"({len(status)} messages)")
tele_sim = [t for t in tele if t["dev"] == "dw-sim-01"]
check("telemetry carried the node's barrier mode and silence flag", tele_sim and all(
      t["bm"] in ("auto", "open", "close") and t["sil"] in (0, 1) for t in tele_sim))
latest = next(d for d in web.get("/api/devices").get_json() if d["dev"] == "dw-sim-01")
check("API shows the node's thresholds and the barrier mode set by the earlier command",
      latest.get("thresholds", {}).get("danger_rise") == 0.5 and latest["latest"]["bm"] == "close" and latest["latest"]["sil"] == 0)
hist = web.get("/api/history?dev=dw-sim-01&range=1h").get_json()
check("history 1h returns raw rows", len(hist) == n1, f"({len(hist)} vs {n1})")
check("devices route lists all four", len(web.get("/api/devices").get_json()) == 4)
check("healthz ok", web.get("/healthz").status_code == 200)
blk = [e["on"] for e in db.events.find({"dev": "dw-sim-04", "type": "blockage"}).sort("_id", 1)]
check("blocked drain: warning on, then off at the next storm", blk[:2] == [True, False], str(blk))
check("no blockage warning for the draining nodes",
      db.events.count_documents({"dev": {"$ne": "dw-sim-04"}, "type": "blockage"}) == 0)
check("SSE carried the blockage event", any(l.startswith("event: event") and '"blockage"' in l for l in lines))
print("ALL PASS" if ok else "SOME FAILED")
sys.stdout.flush()      # os._exit() skips the normal stdio flush; without this the line above is lost whenever stdout isn't a TTY
os._exit(0 if ok else 1)
