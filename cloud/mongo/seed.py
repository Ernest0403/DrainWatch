# cloud/mongo/seed.py: fill MongoDB with 7 days of fake readings so you can test /api/history for every range.
# Run: python cloud/mongo/seed.py [--uri mongodb://127.0.0.1:27017/] [--dev dw-seed-01]
import argparse
import os
import sys
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "../ingest"), os.path.join(HERE, "../sim")]
import logic                       # noqa: E402
from simulator import Node         # noqa: E402
from pymongo import MongoClient    # noqa: E402

p = argparse.ArgumentParser()
p.add_argument("--uri", default="mongodb://127.0.0.1:27017/")
p.add_argument("--dev", default="dw-seed-01")
a = p.parse_args()
db = MongoClient(a.uri, tz_aware=True)["drainwatch"]
node = Node(a.dev, period_min=180)                 # a storm every 3 hours
now = datetime.now(timezone.utc)
start, docs = int(time.time()) - 7 * 86400, []
node.t0 = start
for t in range(start, int(time.time()), 60):       # one reading per minute for 7 days
    r, _ = node.reading(t)
    docs.append(logic.clean_reading(a.dev, r, now))
db.readings.insert_many([d for d in docs if d], ordered=False)
print(f"inserted {len(docs)} readings for {a.dev}")
