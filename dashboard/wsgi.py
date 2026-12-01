# dashboard/wsgi.py: gunicorn entry point.  gunicorn -w 1 -k gthread --threads 16 -b 0.0.0.0:5000 wsgi:app
import os

from pymongo import MongoClient

from app import create_app
from bus import Bus

bus = Bus(os.environ.get("MQTT_HOST", "127.0.0.1"), int(os.environ.get("MQTT_PORT", "1883")))
bus.start()
db = MongoClient(os.environ.get("MONGO_URI", "mongodb://127.0.0.1:27017/"), tz_aware=True)["drainwatch"]
app = create_app(db, bus)
