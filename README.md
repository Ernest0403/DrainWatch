# DrainWatch

CPC357 group project (SDG 11). A flash-flood early-warning node for monsoon drains. An ESP32-S3 node measures water level, rise rate, rain, soil saturation, temperature and humidity, and publishes JSON over MQTT. The cloud side stores the readings, serves a live dashboard, estimates the time until the Danger level and warns of a possible blocked drain.

```
node (ESP32-S3 or simulator)
   |  MQTT  drainwatch/<dev>/telemetry | event | status      cmd (dashboard -> node)
   v
Mosquitto ──> ingest.py ──> MongoDB ──> Flask API (history, events, devices)
     │                                        ^
     └──────────> bus.py (one MQTT client) ───┴──> /api/stream (SSE) ──> browser
```

## Status

| Phase | What | State |
| --- | --- | --- |
| Frontend | Dashboard page (HTML, CSS, JS, Chart.js) | Done |
| 1. Data pipeline | Fake node, MQTT, ingest, MongoDB (replays, duplicates, unsynced clock, crashed node) | Done |
| 2. Dashboard API | Flask routes, MQTT bus, history buckets, commands | Done |
| 3. Frontend on live data | Page runs against the simulator | Done |
| 4. Deployment | Everything on the Google Cloud VM | Not started |
| 5. Real node | Real firmware messages accepted | Not started |

No security yet by design: no TLS, logins, broker auth or Nginx. Plain HTTP on port 5000, anonymous MQTT.

## Repo layout

```
cloud/
  mongo/init.js          indexes and the 30-day TTL
  mongo/seed.py          7 days of fake readings for history tests
  ingest/ingest.py       MQTT subscriber, writes MongoDB
  ingest/logic.py        validation and database writes (no MQTT)
  sim/simulator.py       fake node
dashboard/
  app.py  bus.py  history.py  wsgi.py    Flask API, MQTT bus, history queries, entry point
  templates/index.html  static/          the page (app.js, style.css, vendor/chart.umd.js)
tests/                   pytest suite and two end-to-end scripts
extract_appendix.py      helper that wrote the phase code from the briefs
```

## Setup

Python 3.11 or newer.

```
python -m venv venv
source venv/Scripts/activate          # Git Bash on Windows; on Linux: . venv/bin/activate
pip install -r cloud/ingest/requirements.txt -r dashboard/requirements.txt -r requirements-dev.txt
```

You also need a MongoDB on `127.0.0.1:27017` and a Mosquitto broker on `127.0.0.1:1883`. Docker is the easiest way:

```
docker run -d --name dw-mongo -p 127.0.0.1:27017:27017 mongo:7
docker exec -i dw-mongo mongosh drainwatch < cloud/mongo/init.js        # indexes, safe to repeat

# mosquitto.conf contains two lines:  listener 1883 0.0.0.0  and  allow_anonymous true
docker run -d --name dw-mosquitto -p 127.0.0.1:1883:1883 \
  -v /absolute/path/to/mosquitto.conf:/mosquitto/config/mosquitto.conf eclipse-mosquitto:2
```

Later: `docker start dw-mongo dw-mosquitto`, `docker stop ...`, `docker logs dw-mosquitto`.

## Running the dashboard (full local stack)

Mosquitto, MongoDB, ingest, a simulated node and the Flask app, all on your machine. With the containers running, use three terminals from the repo root (venv active):

```
python cloud/ingest/ingest.py
python cloud/sim/simulator.py --dev dw-sim-01 --speed 10
cd dashboard && MQTT_HOST=127.0.0.1 python -c "from wsgi import app; app.run(host='127.0.0.1', port=5000, threaded=True)"
```

Open **`http://localhost:5000/?dev=dw-sim-01`**. The default device is `dw-node-01`, so the `?dev=` is needed for the simulator, or set `DW_DEV`.

On Linux use gunicorn instead of the last command. It must run with **one worker**, because the process holds a single MQTT client that fans messages out to every browser:

```
cd dashboard && MQTT_HOST=127.0.0.1 gunicorn -w 1 -k gthread --threads 16 -b 127.0.0.1:5000 wsgi:app
```

Gunicorn cannot run on Windows (it needs `fcntl`), so the Flask dev server above is the local substitute.

For long history ranges, load 7 days of data and open `/?dev=dw-seed-01`:

```
python cloud/mongo/seed.py            # 10,080 readings; re-running adds more
```

## Simulator options

`python cloud/sim/simulator.py --dev <id> [options]`. Each running node needs its own `--dev`; two clients with the same ID kick each other off the broker.

| Option | Effect |
| --- | --- |
| `--speed 10` | Run the storm 10 times faster (default 1, a 20 minute storm) |
| `--offline-at 20 --offline-for 15` | Pause publishing for 15 s, then replay the gap with `buf: 1` (drawn as hollow points) |
| `--dup-rate 0.3` | Publish 30% of readings twice; ingest must drop the copies |
| `--ts0` | Send `ts = 0`, like a node whose clock has not synced; ingest substitutes server time |
| `--blocked` | The water stops falling at 60% after each storm; ingest reports a possible blockage once `BLOCK_AFTER_S` has passed |
| `--crash-at 10` | Die without a clean disconnect; the broker's last will marks the node offline |

## Environment variables

| Variable | Default | Used by |
| --- | --- | --- |
| `MQTT_HOST`, `MQTT_PORT` | `127.0.0.1`, `1883` | ingest, dashboard |
| `MONGO_URI` | `mongodb://127.0.0.1:27017/` | ingest, dashboard |
| `BLOCK_AFTER_S` | `600` (the systemd unit sets `30` for the 4 cm model) | ingest: seconds without rain before a possible blockage |
| `DW_DEV`, `DW_SITE`, `DW_DEPTH_CM` | `dw-node-01`, `DrainWatch`, `4` | dashboard page defaults |

## API

All timestamps are Unix seconds. `rise` (readings, events, history) and the `watch_rise` and `danger_rise` thresholds are in cm/s, as the firmware sends them. `rise` is the slope over the last 10 s, except when the last 3 s already rise at `danger_rise` or faster: then it is the 3 s slope, so a sudden surge still triggers Danger. The node's level is the median of its last 5 reads, one every 250 ms, so a jump of one or two reads is ignored and a real change shows about 0.5 s later.

| Route | Returns |
| --- | --- |
| `GET /` | The page, with `window.DW_CONFIG = {live, dev, site, depthCm}`; `?dev=` selects the node |
| `GET /api/devices` | `[{dev, site, online, last_seen, state, blocked, latest}]`, plus `thresholds` when the node reported them. `latest` includes `bm` (barrier mode) and `sil` (buzzer silenced, 0 or 1) when the node sends them |
| `GET /api/history?dev=&range=1h\|6h\|24h\|7d` | Oldest first. 1 h is raw readings with `state`; 6 h, 24 h and 7 d are 1, 5 and 30 minute buckets with `state_i` (0 to 2) |
| `GET /api/events?dev=&limit=` | Newest first, limit 1 to 200 |
| `GET /api/summary?dev=&range=` | Warnings in the range: `warnings`, `dangers` (reached Danger), `timed` and `lead_s` (average seconds from Watch to Danger; 0 for a jump straight to Danger) |
| `GET /api/stream` | Server-Sent Events `telemetry`, `event`, `status` for every node |
| `POST /api/cmd` | `{dev, cmd, ...}`: 202 sent, 400 invalid, 503 when the broker is down |
| `GET /healthz` | `{mongo, mqtt}`; 200 only when both are up |

The node reports its own barrier mode and silence flag in every telemetry message (`bm`: `auto`, `open` or `close`; `sil`: 0 or 1), and its thresholds in its status message, so the page shows the node's real settings after a reload and in every tab. Both are optional: readings without them are accepted.

Commands: `silence`, `test_alarm`, `barrier` (`mode` = `auto`, `open`, `close`), `set_thresholds` (`watch_pct`, `danger_pct`, `watch_rise`, `danger_rise`). The page changes a control only after the node's `cmd_ack`, and reports "no reply" after 10 s.

## Prediction and diagnosis

Both are rules on the cloud side. They never change the node's state, alarm or barrier.

- **Time to Danger level** (page): remaining depth divided by the rise rate. Shown only in Watch and only when the rise is at least 0.03 cm/s, above the sensor noise of about 0.013 cm/s. It assumes the rise stays steady, and it lags a change in the pour or the rain because the rise is a 10 s slope.
- **Reason line** (page): under the Watch or Danger banner, which rule the node's latest reading meets, checked with the thresholds the node reports.
- **Summary tiles** (page): highest level, fastest rise, number of warnings and average warning time before Danger, for the range picked on the chart. A warning runs from leaving Normal to returning to Normal. The counts come from the stored state changes; a warning with a missing change is left out of the average.
- **Possible blockage** (ingest): after rain, the rain sensor has been dry for `BLOCK_AFTER_S`, the level is at least 25% and has not fallen by 5% of the depth. The level used here is the median of the last 15 readings, because the sensor sometimes jumps for a reading or two; a real fall is therefore noticed about 8 s late, and the dry time is counted to match, so the warning appears about `BLOCK_AFTER_S` + 7 s after the rain stops. The warning clears when the level falls by 5% or below 25%. Replayed readings are ignored, and a gap of more than 60 s restarts the wait. Progress is kept in the `devices` row (`drain`), so it survives a restart. Ingest publishes `{"type": "blockage", "on": true|false, ...}` on the node's `event` topic, which puts it in the event log and on the page.

## MQTT topics

| Topic | Direction | Retained |
| --- | --- | --- |
| `drainwatch/<dev>/telemetry` | node to cloud | no |
| `drainwatch/<dev>/event` (state change, `cmd_ack`; `blockage` from ingest) | node to cloud | no |
| `drainwatch/<dev>/status` (`{"online": true, "thr": {watch_pct, danger_pct, watch_rise, danger_rise}}`, last will `{"online": false}`) | node to cloud | yes |
| `drainwatch/<dev>/cmd` | dashboard to node | no (QoS 1) |

Ingest also writes `online`, `offline` and `cmd` events itself. A reading with `ts` before 2020 or more than 5 minutes ahead is stored with server time. Readings are deleted after 30 days.

## Tests

```
python -m pytest -q tests          # 89 tests
python tests/e2e_pipeline.py       # ingest + fake nodes on a Python test broker; prints ALL PASS
python tests/e2e_local.py          # same plus the API and the MQTT bus; prints ALL PASS
```

The end-to-end scripts need no Docker; they use `amqtt` and `mongomock`.

## Handy while developing

```
curl -N localhost:5000/api/stream                                  # live stream
curl -s localhost:5000/healthz
docker exec dw-mongo mongosh drainwatch --eval "db.readings.countDocuments({})"
docker exec dw-mosquitto mosquitto_sub -h 127.0.0.1 -t "drainwatch/#" -v
docker exec dw-mosquitto mosquitto_pub -h 127.0.0.1 -r -n -t drainwatch/<dev>/status   # clear a stale retained status
```

## Known limitations

- A possible blockage is a hint, not proof: standing water, a high tide or a rain sensor that dries slowly can cause a false or late warning.
- A state change that happens while the node is offline is not sent afterwards: it is missing from the event log and from the warning summary. The charts are still right, because every buffered reading carries its state.
- The simulator's `--offline-at` pauses publishing but stays connected, so no offline status is sent; only `--crash-at` or killing the process shows the node offline.
- A hard-killed node shows offline within seconds on one machine, but a silent network drop takes about 1.5 times the node's keepalive (about 51 s measured with a 30 s keepalive).
- Thresholds saved with `set_thresholds` live in the node's flash and survive uploading new firmware. The page shows them once the node has connected (it reports them in its status message); until then, and with older firmware, the form shows the defaults (50%, 80%, 0.0083 and 0.5 cm/s).
- Retained status messages survive on the broker. Old test devices can reappear after an ingest restart until their retained message is cleared (last command above).
- `gunicorn -w 1` is verified only by reasoning and by the Flask dev server so far; it gets tested on the Linux VM in Phase 4.
