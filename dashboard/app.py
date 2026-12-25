# dashboard/app.py: Flask app. create_app takes the database and the bus so tests can fake both.
import os
import queue
import re
from datetime import datetime

from flask import Flask, Response, jsonify, render_template, request

import history as hist

DEV_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")          # no / + # : a dev id becomes part of a topic
CMDS = {"silence", "test_alarm", "barrier", "set_thresholds"}


def num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def validate_cmd(body):
    """Return (dev, command dict, None) or (None, None, error text)."""
    dev, cmd = body.get("dev"), body.get("cmd")
    if not isinstance(dev, str) or not DEV_RE.match(dev):
        return None, None, "bad dev"
    if cmd not in CMDS:
        return None, None, "unknown command"
    out = {"cmd": cmd}
    if cmd == "barrier":
        if body.get("mode") not in ("auto", "open", "close"):
            return None, None, "mode must be auto, open or close"
        out["mode"] = body["mode"]
    if cmd == "set_thresholds":
        keys = ("watch_pct", "danger_pct", "watch_rise", "danger_rise")
        if not all(num(body.get(k)) for k in keys):
            return None, None, "set_thresholds needs " + ", ".join(keys)
        wp, dp, wr, dr = (body[k] for k in keys)
        if not (0 < wp < dp <= 100 and 0 < wr < dr):
            return None, None, "need 0 < watch_pct < danger_pct <= 100 and 0 < watch_rise < danger_rise"
        out.update({k: body[k] for k in keys})
    return dev, out, None


def public(doc):
    """Mongo document -> JSON-safe dict with Unix-second timestamps and no internals."""
    out = {k: v for k, v in doc.items() if k not in ("_id", "rx")}
    for k, v in out.items():
        if isinstance(v, datetime):
            out[k] = hist.epoch(v)
    return out


def create_app(db, bus):
    app = Flask(__name__)
    default_dev = os.environ.get("DW_DEV", "dw-node-01")

    @app.get("/")
    def index():
        dev = request.args.get("dev", default_dev)
        row = db.devices.find_one({"_id": dev}) or {}
        env_site = os.environ.get("DW_SITE")
        # the node reports a short id ("drain-a"); for the default node the configured name is nicer.
        # Other nodes (simulators) show what they report.
        site = (env_site if dev == default_dev and env_site else row.get("site")) or env_site or "DrainWatch"
        cfg = {"live": True, "dev": dev, "site": site,
               "depthCm": float(os.environ.get("DW_DEPTH_CM", "4"))}
        return render_template("index.html", cfg=cfg)

    @app.get("/api/devices")
    def devices():
        out = []
        for d in db.devices.find({}):
            out.append({"dev": d["_id"], "site": d.get("site", ""), "online": d.get("online", False),
                        "last_seen": hist.epoch(d["last_seen"]) if d.get("last_seen") else None,
                        "state": d.get("state", "NORMAL"),
                        "blocked": bool((d.get("drain") or {}).get("blocked")),
                        "latest": public(d["latest"]) if d.get("latest") else None,
                        **({"thresholds": d["thresholds"]} if d.get("thresholds") else {})})
        return jsonify(out)

    @app.get("/api/history")
    def history_route():
        dev, rng = request.args.get("dev", ""), request.args.get("range", "24h")
        if not DEV_RE.match(dev) or rng not in hist.RANGES:
            return jsonify(error="bad dev or range"), 400
        return jsonify(hist.history(db, dev, rng))

    @app.get("/api/summary")
    def summary_route():
        dev, rng = request.args.get("dev", ""), request.args.get("range", "1h")
        if not DEV_RE.match(dev) or rng not in hist.RANGES:
            return jsonify(error="bad dev or range"), 400
        return jsonify(hist.summary(db, dev, rng))

    @app.get("/api/events")
    def events():
        dev = request.args.get("dev", "")
        try:
            limit = max(1, min(int(request.args.get("limit", 50)), 200))
        except ValueError:
            return jsonify(error="bad limit"), 400
        if not DEV_RE.match(dev):
            return jsonify(error="bad dev"), 400
        return jsonify([public(e) for e in db.events.find({"dev": dev}).sort("ts", -1).limit(limit)])

    @app.get("/api/stream")
    def stream():
        q = bus.subscribe()

        def gen():
            try:
                while True:
                    try:
                        yield q.get(timeout=15)
                    except queue.Empty:             # nothing to send: keep the connection alive
                        yield ": keepalive\n\n"
            finally:
                bus.unsubscribe(q)

        return Response(gen(), mimetype="text/event-stream",
                        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/api/cmd")
    def cmd():
        dev, command, err = validate_cmd(request.get_json(silent=True) or {})
        if err:
            return jsonify(error=err), 400
        if not bus.publish_cmd(dev, command):
            return jsonify(error="broker not connected"), 503
        return jsonify(sent=True), 202

    @app.get("/healthz")
    def healthz():
        try:
            db.command("ping")
            mongo = True
        except Exception:
            mongo = False
        return jsonify(mongo=mongo, mqtt=bus.connected()), (200 if mongo and bus.connected() else 503)

    return app
