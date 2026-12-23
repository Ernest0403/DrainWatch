# dashboard/bus.py: ONE MQTT client for the whole dashboard process. It fans live messages out
# to every browser (SSE) and publishes commands. It needs gunicorn -w 1 so there is one bus.
import json
import logging
import queue
import threading
import time

import paho.mqtt.client as mqtt

log = logging.getLogger("bus")
MIN_TS = 1_577_836_800
THR_KEYS = ("watch_pct", "danger_pct", "watch_rise", "danger_rise")


def clean_thr(thr):
    """The node's thresholds from its status message, or None if any value is missing or not a number.
    Same rule as clean_thr in cloud/ingest/logic.py (the dashboard cannot import it)."""
    ok = isinstance(thr, dict) and all(
        isinstance(thr.get(k), (int, float)) and not isinstance(thr.get(k), bool) and 0 <= thr[k] <= 1000
        for k in THR_KEYS)
    return {k: thr[k] for k in THR_KEYS} if ok else None


class Bus:
    def __init__(self, host, port, client_id="dw-dashboard"):
        self.subscribers, self.lock = set(), threading.Lock()
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message
        self.client.reconnect_delay_set(min_delay=1, max_delay=30)
        self.host, self.port = host, port

    def start(self):
        self.client.connect_async(self.host, self.port, keepalive=60)
        self.client.loop_start()

    def connected(self):
        return self.client.is_connected()

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code == 0:
            client.subscribe("drainwatch/+/+", qos=0)

    def _on_message(self, client, userdata, msg):
        parts = msg.topic.split("/")
        if len(parts) != 3 or parts[2] not in ("telemetry", "event", "status"):
            return                                   # includes our own cmd messages
        try:
            data = json.loads(msg.payload)
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        data["dev"] = parts[1]
        if parts[2] != "status":                    # ts 0 means the node clock is not synced
            ts = data.get("ts")
            if not isinstance(ts, (int, float)) or ts < MIN_TS:
                data["ts"] = int(time.time())
        else:
            thr = clean_thr(data.get("thr"))
            data = {"dev": parts[1], "online": bool(data.get("online")), **({"thr": thr} if thr else {})}
        self.broadcast(parts[2], data)

    def broadcast(self, kind, data):
        line = f"event: {kind}\ndata: {json.dumps(data)}\n\n"
        with self.lock:
            for q in list(self.subscribers):
                try:
                    q.put_nowait(line)
                except queue.Full:
                    pass                             # slow browser: drop, never block MQTT

    def subscribe(self):
        q = queue.Queue(maxsize=100)
        with self.lock:
            self.subscribers.add(q)
        return q

    def unsubscribe(self, q):
        with self.lock:
            self.subscribers.discard(q)

    def publish_cmd(self, dev, cmd):
        """Publish a command. Return False if the broker is not connected."""
        if not self.connected():
            return False
        info = self.client.publish(f"drainwatch/{dev}/cmd", json.dumps(cmd), qos=1)
        return info.rc == mqtt.MQTT_ERR_SUCCESS
