# cloud/ingest/logic.py: pure functions and DB helpers for ingest. No MQTT in here, so it is testable.
import logging
from datetime import datetime, timezone
from statistics import median

from pymongo import ReturnDocument, errors

STATES = ("NORMAL", "WATCH", "DANGER")
MIN_TS = 1_577_836_800            # 2020-01-01: any earlier ts means the node clock was not synced
THR_KEYS = ("watch_pct", "danger_pct", "watch_rise", "danger_rise")
# field: (low, high). Optional fields may be null (a failed DHT22 sends null).
REQUIRED = {"lvl_cm": (0, 500), "lvl_pct": (-10, 150), "rise": (-50, 50)}
OPTIONAL = {"soil": (0, 100), "temp": (-20, 80), "rh": (0, 100), "rain_raw": (0, 65535), "rssi": (-120, 0)}
BARRIER_MODES = ("auto", "open", "close")   # `bm`: barrier mode the node is in; `sil`: 1 while its buzzer is silenced
# possible blockage: the rain has stopped but the water is not going down (levels in % of drain depth)
BLOCK_MIN_PCT = 25                # below this the drain counts as empty enough
BLOCK_DROP_PCT = 5                # a fall of this much means it is draining
BLOCK_GAP_S = 60                  # after a gap in the readings the wait starts again: it may have rained in between
BLOCK_SMOOTH = 15                 # judge the middle value of this many readings: the sensor jumps for a reading or two
log = logging.getLogger("ingest")


def _num(v, lo, hi):
    """True if v is a real number inside [lo, hi]. bool is not a number here."""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi


def to_ts(raw, now):
    """Node Unix seconds -> aware UTC datetime. 0, junk or a far-future value -> server time."""
    ok = isinstance(raw, (int, float)) and not isinstance(raw, bool) and MIN_TS <= raw <= now.timestamp() + 300
    return datetime.fromtimestamp(raw, timezone.utc) if ok else now


def clean_reading(dev, data, now):
    """Validate one telemetry payload. Return the document to store, or None if it must be rejected."""
    if not isinstance(data, dict):
        return None
    if data.get("dev") not in (None, dev):
        log.warning("payload dev %r does not match topic dev %r", data.get("dev"), dev)
    for k in ("boot", "seq"):
        if not isinstance(data.get(k), int) or isinstance(data.get(k), bool):
            return None
    if data.get("state") not in STATES or data.get("rain") not in (0, 1, 2):
        return None
    doc = {"dev": dev, "site": str(data.get("site", ""))[:40], "boot": data["boot"], "seq": data["seq"],
           "ts": to_ts(data.get("ts"), now), "rx": now, "rain": data["rain"], "state": data["state"],
           "buf": 1 if data.get("buf") else 0, "si": STATES.index(data["state"])}
    for k, (lo, hi) in REQUIRED.items():
        if not _num(data.get(k), lo, hi):
            return None
        doc[k] = data[k]
    for k, (lo, hi) in OPTIONAL.items():
        v = data.get(k)
        if v is not None and not _num(v, lo, hi):
            return None
        doc[k] = v
    # newer firmware reports its own barrier mode and silence flag; older firmware and the old rows have neither
    bm, sil = data.get("bm"), data.get("sil")
    if bm is not None:
        if bm not in BARRIER_MODES:
            return None
        doc["bm"] = bm
    if sil is not None:
        if sil not in (0, 1):
            return None
        doc["sil"] = int(sil)
    return doc


def record_reading(db, doc):
    """Store a reading. Return False if it was a duplicate (a replay that was already stored)."""
    try:
        db.readings.insert_one(doc)
    except errors.DuplicateKeyError:
        return False
    # create the device row if it does not exist yet; a live reading proves the node is online
    db.devices.update_one({"_id": doc["dev"]}, {"$setOnInsert": {"online": True}}, upsert=True)
    db.devices.update_one({"_id": doc["dev"]}, {"$set": {"last_seen": doc["rx"]}})
    # only a reading that is not older may become "latest" (equal ts: the later arrival wins);
    # a replayed old reading must not overwrite it
    db.devices.update_one(
        {"_id": doc["dev"], "$or": [{"latest.ts": {"$exists": False}}, {"latest.ts": {"$lte": doc["ts"]}}]},
        {"$set": {"site": doc["site"], "state": doc["state"], "latest": doc}})
    return True


def check_blockage(db, doc, after_s):
    """Track one live reading. Return a blockage event when the warning turns on or off, else None.
    On: `after_s` seconds without rain, following rain, in which the water did not fall by BLOCK_DROP_PCT.
    Off: the water has fallen by that much, or is below BLOCK_MIN_PCT. "The water" is the median of the last
    BLOCK_SMOOTH readings, so a single jump does not look like the drain filling or emptying. The progress is kept in the device
    row (`drain`), so a restart of ingest does not lose it. It never changes the node's own state."""
    if doc["buf"]:                                    # a replayed reading says nothing about the drain now
        return None
    row = db.devices.find_one({"_id": doc["dev"]}, {"drain": 1}) or {}
    d = row.get("drain") or {}
    t, seen, was = doc["ts"].timestamp(), d.get("seen"), d.get("blocked", False)
    if seen is not None and t < seen:
        return None
    gap = seen is not None and t - seen > BLOCK_GAP_S
    recent = ([] if gap else d.get("recent", []))[1 - BLOCK_SMOOTH:] + [[t, doc["lvl_pct"]]]
    lvl = round(median(v for _, v in recent), 1)
    judged = recent[len(recent) // 2][0]              # the median describes about this moment, not now
    rained, since, ref, blocked = d.get("rained", False), d.get("since"), d.get("ref"), was
    if lvl < BLOCK_MIN_PCT:
        rained, since, ref, blocked = False, None, None, False
    else:
        ref = lvl if ref is None else max(ref, lvl)   # highest level since the last clear fall
        if ref - lvl >= BLOCK_DROP_PCT:
            since, ref, blocked = None, lvl, False
        elif gap:
            since, ref = None, lvl
        if doc["rain"] > 0:
            rained, since = True, None                # water is still coming in: no conclusion yet
        elif rained:
            since = t if since is None else since
            blocked = blocked or judged - since >= after_s
    db.devices.update_one({"_id": doc["dev"]}, {"$set": {"drain": {
        "seen": t, "rained": rained, "since": since, "ref": ref, "blocked": blocked, "recent": recent}}})
    if blocked == was:
        return None
    return {"type": "blockage", "on": blocked, "ts": int(t), "lvl_pct": lvl, "rise": doc["rise"]}


def handle_event(db, dev, data, now):
    """Store a state change, a command acknowledgement or a blockage event. Anything else is ignored."""
    if not isinstance(data, dict) or data.get("type") not in ("state", "cmd_ack", "blockage"):
        return
    ev = {"dev": dev, "ts": to_ts(data.get("ts"), now), "type": data["type"]}
    for k in ("from", "to", "lvl_pct", "rise", "cmd", "ok", "detail", "on"):
        if k in data:
            ev[k] = data[k]
    db.events.insert_one(ev)


def clean_thr(thr):
    """Validate an optional thresholds object. Return it, or None."""
    if not isinstance(thr, dict) or any(not _num(thr.get(k), 0, 1000) for k in THR_KEYS):
        return None
    return {k: thr[k] for k in THR_KEYS}


def handle_status(db, dev, data, now):
    """Record online/offline. An event is written only when the value changes, so the retained
    message that the broker re-sends at every ingest restart does not create fake events."""
    online = bool(isinstance(data, dict) and data.get("online"))
    fields = {"online": online, "status_at": now}
    thr = clean_thr(data.get("thr")) if isinstance(data, dict) else None
    if thr:
        fields["thresholds"] = thr
    prev = db.devices.find_one_and_update({"_id": dev}, {"$set": fields}, upsert=True,
                                          return_document=ReturnDocument.BEFORE)
    if prev is None or prev.get("online") != online:
        db.events.insert_one({"dev": dev, "ts": now, "type": "online" if online else "offline"})


def handle_cmd(db, dev, data, now):
    """Log a command that passed through the broker."""
    if isinstance(data, dict) and "cmd" in data:
        db.events.insert_one({"dev": dev, "ts": now, "type": "cmd", "cmd": data["cmd"]})
