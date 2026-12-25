# dashboard/history.py: range table, the history query and the warning summary. All timestamps leave here as Unix seconds.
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


LOOKBACK = timedelta(days=1)    # a flood under way at the start of the range began before it


def warnings(events):
    """Group state-change events (oldest first) into warnings. A warning runs from leaving Normal until the
    return to Normal. `watch` and `danger` are the times it first reached them; `lead` is the seconds from the
    first to the second (0 for a jump straight from Normal to Danger). The node does not keep the changes it
    could not send, so a change that does not follow from the one before shows that one is missing: a time that
    can no longer be known stays None, and that warning is left out of the average."""
    out, cur, state = [], None, "NORMAL"
    for ev in events:
        old, new, ts = ev.get("from"), ev.get("to"), ev["ts"]
        if old not in STATES or new not in STATES:
            continue
        missed = old != state
        if missed and old == "NORMAL":          # the return to Normal was lost: that warning is over
            cur, missed = None, False
        if cur is None:
            if old == "NORMAL" and new == "NORMAL":
                continue
            cur = {"watch": None, "danger": False, "lead": None, "end": ts}
            out.append(cur)
        if old == "DANGER" or new == "DANGER":
            if not cur["danger"] and new == "DANGER" and not missed:
                if old == "NORMAL":
                    cur["lead"] = 0
                elif cur["watch"] is not None:
                    cur["lead"] = (ts - cur["watch"]).total_seconds()
            cur["danger"] = True
        if old == "NORMAL" and new == "WATCH":
            cur["watch"] = ts
        cur["end"] = ts
        state = new
        if new == "NORMAL":
            cur = None
    if cur is not None:
        cur["end"] = None                       # still going on
    return out


def summary(db, dev, rng, now=None):
    """Warnings in the range: how many, how many reached Danger and the average time from Watch to Danger."""
    start = (now or datetime.now(timezone.utc)) - RANGES[rng][0]
    events = db.events.find({"dev": dev, "type": "state", "ts": {"$gte": start - LOOKBACK}})
    found = [w for w in warnings(events.sort([("ts", 1), ("_id", 1)])) if w["end"] is None or w["end"] >= start]
    leads = [w["lead"] for w in found if w["lead"] is not None]
    return {"warnings": len(found), "dangers": sum(w["danger"] for w in found), "timed": len(leads),
            "lead_s": round(sum(leads) / len(leads), 1) if leads else None}
