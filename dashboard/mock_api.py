# dashboard/mock_api.py: fake backend for building the page. Not deployed.
import json, math, queue, threading, time
from flask import Flask, Response, jsonify, render_template, request

app = Flask(__name__)
DEV, DEPTH, T0 = "dw-sim-01", 30, time.time()
RANGES = {"1h": 3600, "6h": 21600, "24h": 86400, "7d": 604800}
STEPS = {"1h": 2, "6h": 60, "24h": 300, "7d": 1800}
clients, lock, EVENTS = set(), threading.Lock(), []
node = {"online": True, "went_down": None}

def level(t):
    return 20 + 75 * math.sin(math.pi * (((t - T0) / 60) % 20) / 20) ** 2

def reading(t, buf=0):
    lp, rise = level(t), (level(t) - level(t - 60)) / 100 * DEPTH
    state = "DANGER" if lp >= 80 or rise >= 3 else "WATCH" if lp >= 50 else "NORMAL"
    return {"dev": DEV, "ts": int(t), "lvl_pct": round(lp, 1), "lvl_max": round(lp, 1),
            "lvl_cm": round(lp / 100 * DEPTH, 1), "rise": round(rise, 2), "rain": 2 if lp > 40 else 0,
            "soil": 70, "temp": 27.5, "rh": 85, "rssi": -60, "state": state, "buf": buf}

def push(kind, data):
    line = f"event: {kind}\ndata: {json.dumps(data)}\n\n"
    with lock:
        for q in list(clients):
            try: q.put_nowait(line)
            except queue.Full: pass

def add_event(ev):
    EVENTS.insert(0, ev)
    push("event", ev)

def ticker():
    last = None
    while True:
        if node["online"]:
            r = reading(time.time())
            push("telemetry", r)
            if last and r["state"] != last:
                add_event({"dev": DEV, "ts": r["ts"], "type": "state", "from": last, "to": r["state"],
                           "lvl_pct": r["lvl_pct"], "rise": r["rise"]})
            last = r["state"]
        time.sleep(2)

@app.get("/")
def index():
    return render_template("index.html", cfg={"live": True, "dev": DEV, "site": "Mock drain", "depthCm": DEPTH})

@app.get("/api/devices")
def devices():
    r = reading(time.time())
    return jsonify([{"dev": DEV, "site": "Mock drain", "online": node["online"], "last_seen": r["ts"],
                     "state": r["state"], "latest": r}])

@app.get("/api/history")
def history():
    rng = request.args.get("range", "1h")
    if request.args.get("dev") != DEV or rng not in RANGES:
        return jsonify(error="bad dev or range"), 400
    now = int(time.time())
    return jsonify([reading(t) for t in range(now - RANGES[rng], now, STEPS[rng])])

@app.get("/api/events")
def events():
    return jsonify(EVENTS[: int(request.args.get("limit", 50))])

@app.get("/api/stream")
def stream():
    q = queue.Queue(maxsize=100)
    with lock: clients.add(q)
    def gen():
        try:
            while True:
                try: yield q.get(timeout=15)
                except queue.Empty: yield ": keepalive\n\n"
        finally:
            with lock: clients.discard(q)
    return Response(gen(), mimetype="text/event-stream", headers={"Cache-Control": "no-cache"})

@app.post("/api/cmd")
def cmd():
    body = request.get_json(silent=True) or {}
    if body.get("cmd") not in ("silence", "test_alarm", "barrier", "set_thresholds"):
        return jsonify(error="unknown command"), 400
    if node["online"]:
        threading.Timer(1, add_event, [{"dev": DEV, "ts": int(time.time()), "type": "cmd_ack",
                                        "cmd": body["cmd"], "ok": True}]).start()
    return jsonify(sent=True), 202

@app.get("/mock/offline")
def offline():
    node.update(online=False, went_down=time.time())
    push("status", {"dev": DEV, "online": False})
    return "node offline"

@app.get("/mock/online")
def online():
    start, node["online"] = node["went_down"] or time.time(), True
    push("status", {"dev": DEV, "online": True})
    for t in range(int(start), int(time.time()), 2):
        push("telemetry", reading(t, buf=1))
    return "node online, gap replayed"

if __name__ == "__main__":
    threading.Thread(target=ticker, daemon=True).start()
    app.run(port=5001, threaded=True)
