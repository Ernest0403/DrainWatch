# DrainWatch

CPC357 group project (SDG 11). A flash-flood early-warning node for monsoon drains. An ESP32-S3 node measures water level, rise rate, rain, soil saturation, temperature and humidity, and publishes JSON over MQTT. The cloud side stores the readings and serves a live dashboard.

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
| Frontend | Dashboard page (HTML, CSS, JS, Chart.js), demo mode and live mode | Done |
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
  mock_api.py            fake API the page was built against (development only)
  reference/sample.html  the original single-file demo page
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

## Running the dashboard

### 1. Demo mode (no backend)

Serves the page statically and plays a simulated storm entirely in the browser.

```
cd dashboard
python -m http.server 8000 --bind 127.0.0.1
```

Open `http://localhost:8000/templates/index.html`. The console shows one expected `SyntaxError` on the `{{ cfg|tojson }}` line because the template is not rendered; the page then uses its demo defaults.

### 2. Mock backend

Runs the page against `mock_api.py`, a fake Flask backend with the same API. Needs only Flask.

```
cd dashboard
python mock_api.py
```

Open `http://localhost:5001`. A storm peaks every 20 minutes. `/mock/offline` takes the node offline and `/mock/online` brings it back and replays the gap. Development only, never deployed.

### 3. Full local stack (Mosquitto, MongoDB, ingest, simulator, Flask)

With the containers running, use three terminals from the repo root (venv active):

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
| `--crash-at 10` | Die without a clean disconnect; the broker's last will marks the node offline |

## Environment variables

| Variable | Default | Used by |
| --- | --- | --- |
| `MQTT_HOST`, `MQTT_PORT` | `127.0.0.1`, `1883` | ingest, dashboard |
| `MONGO_URI` | `mongodb://127.0.0.1:27017/` | ingest, dashboard |
| `DW_DEV`, `DW_SITE`, `DW_DEPTH_CM` | `dw-node-01`, `DrainWatch`, `120` | dashboard page defaults |

## API

All timestamps are Unix seconds.

| Route | Returns |
| --- | --- |
| `GET /` | The page, with `window.DW_CONFIG = {live, dev, site, depthCm}`; `?dev=` selects the node |
| `GET /api/devices` | `[{dev, site, online, last_seen, state, latest}]`, plus `thresholds` when the node reported them |
| `GET /api/history?dev=&range=1h\|6h\|24h\|7d` | Oldest first. 1 h is raw readings with `state`; 6 h, 24 h and 7 d are 1, 5 and 30 minute buckets with `state_i` (0 to 2) |
| `GET /api/events?dev=&limit=` | Newest first, limit 1 to 200 |
| `GET /api/stream` | Server-Sent Events `telemetry`, `event`, `status` for every node |
| `POST /api/cmd` | `{dev, cmd, ...}`: 202 sent, 400 invalid, 503 when the broker is down |
| `GET /healthz` | `{mongo, mqtt}`; 200 only when both are up |

Commands: `silence`, `test_alarm`, `barrier` (`mode` = `auto`, `open`, `close`), `set_thresholds` (`watch_pct`, `danger_pct`, `watch_rise`, `danger_rise`). The page changes a control only after the node's `cmd_ack`, and reports "no reply" after 10 s.

## MQTT topics

| Topic | Direction | Retained |
| --- | --- | --- |
| `drainwatch/<dev>/telemetry` | node to cloud | no |
| `drainwatch/<dev>/event` (state change, `cmd_ack`) | node to cloud | no |
| `drainwatch/<dev>/status` (`{"online": true}`, last will `false`) | node to cloud | yes |
| `drainwatch/<dev>/cmd` | dashboard to node | no (QoS 1) |

Ingest also writes `online`, `offline` and `cmd` events itself. A reading with `ts` before 2020 or more than 5 minutes ahead is stored with server time. Readings are deleted after 30 days.

## Tests

```
python -m pytest -q tests          # 50 tests
python tests/e2e_pipeline.py       # ingest + 3 fake nodes on a Python test broker; prints ALL PASS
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

- The node does not report its barrier mode, so the page shows "Auto" after a reload and other tabs do not follow a change. Needs a decision with the firmware side.
- The simulator's `--offline-at` pauses publishing but stays connected, so no offline status is sent; only `--crash-at` or killing the process shows the node offline.
- A hard-killed node shows offline within seconds on one machine, but a silent network drop takes about 1.5 times the node's keepalive (about 51 s measured with a 30 s keepalive).
- Retained status messages survive on the broker. Old test devices can reappear after an ingest restart until their retained message is cleared (last command above).
- `gunicorn -w 1` is verified only by reasoning and by the Flask dev server so far; it gets tested on the Linux VM in Phase 4.
