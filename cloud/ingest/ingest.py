# cloud/ingest/ingest.py: subscribes to every drainwatch topic and writes MongoDB.
import json
import logging
import os
from datetime import datetime, timezone

import paho.mqtt.client as mqtt
from pymongo import MongoClient

import logic

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("ingest")

MQTT_HOST = os.environ.get("MQTT_HOST", "127.0.0.1")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883"))
BLOCK_AFTER_S = float(os.environ.get("BLOCK_AFTER_S", "600"))   # dry time before "possible blockage"
MONGO_URI = os.environ.get("MONGO_URI", "mongodb://127.0.0.1:27017/")


def make_handlers(db, block_after_s=BLOCK_AFTER_S):
    def on_connect(client, userdata, flags, reason_code, properties):
        if reason_code == 0:
            client.subscribe("drainwatch/+/+", qos=1)     # re-subscribed on every reconnect
            log.info("connected, subscribed")
        else:
            log.error("connect refused: %s", reason_code)

    def on_message(client, userdata, msg):
        parts = msg.topic.split("/")
        if len(parts) != 3:
            return
        _, dev, kind = parts
        try:
            data = json.loads(msg.payload)
        except ValueError:
            log.warning("not JSON on %s", msg.topic)
            return
        now = datetime.now(timezone.utc)
        try:
            if kind == "telemetry":
                doc = logic.clean_reading(dev, data, now)
                if doc is None:
                    log.warning("rejected reading from %s: %s", dev, msg.payload[:200])
                elif logic.record_reading(db, doc):
                    ev = logic.check_blockage(db, doc, block_after_s)
                    if ev:                     # published, not stored here: it comes back as an event below,
                        client.publish(f"drainwatch/{dev}/event", json.dumps(ev), qos=1)   # and reaches the page too
            elif kind == "event":
                logic.handle_event(db, dev, data, now)
            elif kind == "status":
                logic.handle_status(db, dev, data, now)
            elif kind == "cmd":
                logic.handle_cmd(db, dev, data, now)
        except Exception:                      # one bad message must never stop the service
            log.exception("failed handling %s", msg.topic)

    return on_connect, on_message


def main():
    db = MongoClient(MONGO_URI, tz_aware=True)["drainwatch"]
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="dw-ingest")
    client.on_connect, client.on_message = make_handlers(db)
    client.reconnect_delay_set(min_delay=1, max_delay=30)
    client.connect_async(MQTT_HOST, MQTT_PORT, keepalive=60)
    client.loop_forever(retry_first_connection=True)


if __name__ == "__main__":
    main()
