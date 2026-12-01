# dashboard/history.py: range table and the history query. All timestamps leave here as Unix seconds.
from datetime import datetime, timedelta, timezone

STATES = ("NORMAL", "WATCH", "DANGER")
# range: (how far back, bucket size in minutes or None for raw readings)
RANGES = {"1h": (timedelta(hours=1), None), "6h": (timedelta(hours=6), 1),
          "24h": (timedelta(hours=24), 5), "7d": (timedelta(days=7), 30)}


def epoch(dt):
    """aware datetime -> Unix seconds"""
    return int(dt.timestamp())


EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def bucket_pipeline(match, minutes):
    """Group readings into fixed time buckets. The bucket start is ts minus (ts mod bucket size), done with
    plain arithmetic so it works on any MongoDB version. `si` is the state index stored by ingest."""
    size_ms = minutes * 60 * 1000
    start = {"$subtract": ["$ts", {"$mod": [{"$subtract": ["$ts", EPOCH]}, size_ms]}]}
    return [
        {"$match": match},
        {"$group": {"_id": start, "lvl_pct": {"$avg": "$lvl_pct"}, "lvl_max": {"$max": "$lvl_pct"},
                    "rise": {"$max": "$rise"}, "rain": {"$max": "$rain"}, "state_i": {"$max": "$si"}}},
        {"$sort": {"_id": 1}},
    ]


def history(db, dev, rng, now=None):
    span, minutes = RANGES[rng]
    now = now or datetime.now(timezone.utc)
    match = {"dev": dev, "ts": {"$gte": now - span}}
    if minutes is None:                       # raw: one point per reading, keeps buf for hollow dots
        rows = db.readings.find(match, {"_id": 0, "ts": 1, "lvl_pct": 1, "rise": 1, "rain": 1,
                                        "buf": 1, "state": 1}).sort("ts", 1)
        return [{"ts": epoch(r["ts"]), "lvl_pct": r["lvl_pct"], "lvl_max": r["lvl_pct"],
                 "rise": r["rise"], "rain": r["rain"], "buf": r.get("buf", 0), "state": r["state"]}
                for r in rows]
    rows = db.readings.aggregate(bucket_pipeline(match, minutes))
    return [{"ts": epoch(r["_id"]), "lvl_pct": round(r["lvl_pct"], 1), "lvl_max": r["lvl_max"],
             "rise": r["rise"], "rain": r["rain"], "buf": 0, "state_i": r["state_i"] or 0}
            for r in rows]
