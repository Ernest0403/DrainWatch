# DrainWatch

CPC357 group project (SDG 11). A flash-flood early-warning node for monsoon drains. An ESP32-S3 node measures water level, rise rate, rain, soil saturation, temperature and humidity, and publishes JSON over MQTT. The cloud side stores the readings, serves a live dashboard, estimates the time until the Danger level and warns of a possible blocked drain.

```
node (ESP32-S3)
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
| 1. Data pipeline | MQTT, ingest, MongoDB (handles replays, duplicates, an unsynced clock and a crashed node) | Done |
| 2. Dashboard API | Flask routes, MQTT bus, history buckets, commands | Done |
| 3. Frontend on live data | Page shows live readings, events and node status | Done |
| 4. Deployment | Everything on the Google Cloud VM | Done |
| 5. Real node | Real firmware messages accepted | Done |

No security yet by design: no TLS, logins, broker auth or Nginx. Plain HTTP on port 5000, anonymous MQTT.

## Repo layout

```
ArduinoCode/DrainWatch/  node firmware (DrainWatch.ino)
deploy/                  systemd units and Mosquitto config for the VM
cloud/
  mongo/init.js          indexes and the 30-day TTL
  mongo/seed.py          fills MongoDB with 7 days of sample readings (local testing)
  ingest/ingest.py       MQTT subscriber, writes MongoDB
  ingest/logic.py        validation and database writes (no MQTT)
  sim/simulator.py       a fake node (dw-sim-01) for testing the cloud without hardware
dashboard/
  app.py  bus.py  history.py  wsgi.py    Flask API, MQTT bus, history queries, entry point
  templates/index.html  static/          the page (app.js, style.css, vendor/chart.umd.js)
mosquitto.conf           broker config for the local Docker setup
```

## Dependencies

| Where | What |
| --- | --- |
| Node | Arduino IDE, the **esp32** board package by Espressif Systems (3.x), and the libraries **PubSubClient**, **ArduinoJson** (7 or newer), **DHT sensor library** and **Adafruit Unified Sensor** |
| Cloud and dashboard | Python 3.11 or newer, the packages in `cloud/ingest/requirements.txt` and `dashboard/requirements.txt`, Mosquitto, MongoDB |

The dashboard uses Chart.js, which is included in `dashboard/static/vendor/`.

Setting up the whole system takes three steps: [wire and flash the node](#node-setup), [set up the Google Cloud VM](#vm-setup), and open `http://<VM IP>:5000`. The VM comes first, because the node needs its IP address. To run the cloud software on your own computer instead of a VM, use the [local setup](#local-setup).

## Node setup

### Parts

| Part | Qty | Used for |
| --- | --- | --- |
| Cytron Maker Feather AIoT S3 and USB-C cable | 1 | Controller, Wi-Fi, onboard buzzer |
| Water level sensor (HW-038, analog) | 1 | Water level, over the length of its traces (about 4 cm) |
| Rain sensor (plate and board) | 1 | Rain and intensity |
| Soil moisture sensor | 1 | Ground saturation |
| DHT11 | 1 | Temperature and humidity |
| SG90 servo | 1 | Road barrier |
| LEDs: red, yellow, green | 1 each | Danger, Watch and Normal lights |
| 220 Ω resistor | 3 | One per LED |
| 10 kΩ resistor | 1 | DHT pull-up, if the module has none |
| Breadboard and jumper wires | 1 set | Wiring |

### Wiring

Wire with USB unplugged. The ESP32-S3 pins take only 3.3 V. The names printed on the board differ from the GPIO numbers for some pins.

| Part | Pin on the part | Connect to |
| --- | --- | --- |
| Water level sensor | `+` | GPIO9, printed A1 (powered only while reading, to slow corrosion) |
| | `-` | GND |
| | `S` | GPIO10, printed A0 |
| Rain sensor | VCC, GND | 3V3, GND |
| | DO | GPIO4, printed A4 |
| | AO | GPIO7, printed A5 |
| Soil moisture sensor | VCC, GND | 3V3, GND |
| | AO | GPIO6, printed A2 |
| DHT11 | VCC, GND | 3V3, GND |
| | DATA | GPIO42, printed SDA |
| SG90 servo | orange (signal) | GPIO5, printed A3 |
| | red, brown | 5 V (VUSB), GND |
| LEDs | long leg, through 220 Ω | red GPIO38, yellow GPIO39, green GPIO40 |
| Buzzer | onboard (GPIO12) | nothing to wire; set the board's PIEZO switch to ON |

### Flash the firmware

1. In the Arduino IDE, install the board package and libraries listed under [Dependencies](#dependencies).
2. Under Tools, pick **Cytron Maker Feather AIoT S3** (or ESP32S3 Dev Module) with PSRAM enabled and USB CDC On Boot enabled.
3. Fill in the configuration block at the top of `ArduinoCode/DrainWatch/DrainWatch.ino`. Git tracks this file, so do not commit a real Wi-Fi password.

| Setting | Value |
| --- | --- |
| `WIFI_SSID`, `WIFI_PASS` | A 2.4 GHz network that allows port 1883 (the ESP32-S3 has no 5 GHz) |
| `MQTT_HOST`, `MQTT_PORT` | The VM's static IP, `1883` |
| `DEVICE_ID`, `SITE_ID` | For example `dw-node-01`, `drain-a`; each node needs its own ID |
| `DRAIN_DEPTH_CM` | Depth that counts as 100%, at most the sensor's trace length (4) |
| `LEVEL_DRY`, `LEVEL_FULL` | Raw readings when dry and when full |
| `SOIL_DRY`, `SOIL_WET` | Raw readings with the soil probe in air and in water |

4. Upload, then open the Serial Monitor at 115200 baud. It should show Wi-Fi connected, NTP started, MQTT connected, then a `Telemetry [MQTT OK]` line every second (every 0.5 s in Watch or Danger).

To check the level sensor, it should read 0% when dry and about 25% with 1 cm of water. The default thresholds are Watch at 50% level or 0.0083 cm/s rise while raining (0.0042 if the soil is at least 80% wet), and Danger at 80% level or 0.5 cm/s. They can be changed from the dashboard without flashing again. Sensor noise can exceed the default Watch rise, so for the 4 cm model we use 0.1 cm/s.

## How the firmware works

`DrainWatch.ino` runs one loop. Each task has its own timer, so the alarm keeps working while the node is offline.

| When | Task |
| --- | --- |
| Every 250 ms | Read rain, soil and level, work out the rise rate, choose the state |
| Every 20 ms | Drive the LEDs, buzzer and servo |
| Every 1 s (0.5 s in Watch and Danger) | Send a reading, or buffer it while offline |
| Every 5 s | Read the DHT11 |
| Every 5 s while offline | Retry Wi-Fi (at most every 15 s), then MQTT |
| Every loop | Reset the watchdog, keep MQTT alive, send up to 10 buffered readings |

**State.** The node chooses the state itself and never waits for the cloud. It moves up at once, but moves down only after the lower state has held for 2 s, so the alarm does not flicker near a limit.

| State | Starts when (default limits) | LED | Buzzer | Barrier in `auto` |
| --- | --- | --- | --- | --- |
| Normal | No rule below is met | Green, steady | Off | Open |
| Watch | Level at least 50%, or raining and rising at 0.0083 cm/s or more (half of that if the soil is at least 80% wet) | Yellow, blinks once a second | Beeps with the LED | Open |
| Danger | Level at least 80%, or rising at 0.5 cm/s or more | Red, blinks about 3 times a second | Beeps with the LED | Closed |

`silence` lasts until the next change of state or a `test_alarm`. `test_alarm` runs the Danger outputs for 5 s without changing the state. The servo moves 3° every 20 ms and the buzzer pauses while it moves, to avoid a current spike on the USB supply.

**Offline buffer.** While MQTT is down, readings go into a ring buffer in PSRAM. It holds 4,000 readings (about 67 minutes in Normal, 33 in Watch or Danger) and overwrites the oldest when full. After reconnecting, they are sent oldest first with `buf` = 1 and their original time. The buffer is lost if the node loses power.

**Reconnecting.** A connection attempt to an unreachable broker blocks the loop for about 3 s, and the node tries every 5 s, so the alarm can react about 3 s late during that time.

**Restart.** A 30 s watchdog restarts the node if the loop hangs. Thresholds are kept in flash; the barrier mode goes back to `auto`.

## VM setup

One Compute Engine VM runs everything. There is no security (see [Known limitations](#known-limitations)), so anyone who knows the address can read the data and send commands.

### 1. VM, static IP and firewall

In the Google Cloud Console, create a VM instance:

- Machine configuration: keep the default, `e2-medium`. Ours is in zone `us-central1-c`.
- Operating system: Ubuntu, version **Ubuntu 26.04 LTS Minimal** (x86/64, amd64), disk size 20 GB.
- External IPv4 address: **Reserve static external IP address**, name it `drainwatch-ip`.

Then create two firewall rules for all instances, with source `0.0.0.0/0`:

| Name | Allows |
| --- | --- |
| `allow-mqtt-1883` | TCP 1883 |
| `allow-dashboard-5000` | TCP 5000 |

Note the static IP, then open SSH-in-browser on the VM for the next steps.

### 2. Mosquitto and MongoDB

```
sudo apt-get update && sudo apt-get upgrade -y
sudo apt-get install -y mosquitto mosquitto-clients gnupg curl python3-venv git
curl -fsSL https://pgp.mongodb.com/server-9.asc | sudo gpg -o /usr/share/keyrings/mongodb-server-9.gpg --dearmor
echo "deb [ arch=amd64,arm64 signed-by=/usr/share/keyrings/mongodb-server-9.gpg ] https://repo.mongodb.org/apt/ubuntu resolute/mongodb-org/9.0 multiverse" \
  | sudo tee /etc/apt/sources.list.d/mongodb-org-9.0.list
sudo apt-get update && sudo apt-get install -y mongodb-org
sudo systemctl enable --now mongod
```

MongoDB listens on `127.0.0.1` only, so it needs no users and no firewall rule.

### 3. Code and services

```
sudo mkdir -p /opt/drainwatch && sudo chown $USER /opt/drainwatch
git clone https://github.com/Ernest0403/DrainWatch.git /opt/drainwatch
cd /opt/drainwatch
python3 -m venv venv && venv/bin/pip install -r cloud/ingest/requirements.txt -r dashboard/requirements.txt
mongosh cloud/mongo/init.js

# declare port 1883 once, in conf.d only, or Mosquitto refuses to start
sudo sed -i.bak -E 's/^(listener|allow_anonymous)/# moved to conf.d: \1/' /etc/mosquitto/mosquitto.conf
sudo cp deploy/mosquitto-drainwatch.conf /etc/mosquitto/conf.d/drainwatch.conf
sudo systemctl restart mosquitto

sudo cp deploy/drainwatch-*.service /etc/systemd/system/ && sudo systemctl daemon-reload
sudo systemctl enable --now drainwatch-ingest drainwatch-dashboard
```

The ingest unit sets `BLOCK_AFTER_S=30`, which suits the 4 cm model. Remove that line on a real drain to use the default of 600 s. For a shorter wait in a demo, override it without editing the unit:

```
sudo mkdir -p /etc/systemd/system/drainwatch-ingest.service.d
printf '[Service]\nEnvironment=BLOCK_AFTER_S=10\n' | sudo tee /etc/systemd/system/drainwatch-ingest.service.d/demo.conf
sudo systemctl daemon-reload && sudo systemctl restart drainwatch-ingest
```

### 4. Check

```
systemctl is-active mosquitto mongod drainwatch-ingest drainwatch-dashboard   # active four times
curl -s localhost:5000/healthz                                               # mongo and mqtt both true
journalctl -u drainwatch-ingest -f                                           # logs
```

Then open `http://<VM IP>:5000`.

To update the VM later: `cd /opt/drainwatch && git pull && sudo systemctl restart drainwatch-ingest drainwatch-dashboard`.

## Local setup

To run the cloud software on one computer instead of the VM. Python 3.11 or newer.

```
python -m venv venv
source venv/Scripts/activate          # Git Bash on Windows; on Linux: . venv/bin/activate
pip install -r cloud/ingest/requirements.txt -r dashboard/requirements.txt
```

You also need a MongoDB on `127.0.0.1:27017` and a Mosquitto broker on `127.0.0.1:1883`. Docker is the easiest way:

```
docker run -d --name dw-mongo -p 127.0.0.1:27017:27017 mongo:7
docker exec -i dw-mongo mongosh drainwatch < cloud/mongo/init.js        # indexes, safe to repeat

# uses mosquitto.conf from the repo root:  listener 1883 0.0.0.0  and  allow_anonymous true
docker run -d --name dw-mosquitto -p 1883:1883 \
  -v /absolute/path/to/mosquitto.conf:/mosquitto/config/mosquitto.conf eclipse-mosquitto:2
```

Later: `docker start dw-mongo dw-mosquitto`, `docker stop ...`, `docker logs dw-mosquitto`.

## Running the dashboard (full local stack)

Mosquitto, MongoDB, ingest and the Flask app, all on your machine, with the real node sending the readings. In the firmware, set `MQTT_HOST` to your computer's IP address. The node and the computer must be on the same network, and the computer's firewall must allow port 1883.

With the containers running, use two terminals from the repo root (venv active):

```
python cloud/ingest/ingest.py
cd dashboard && MQTT_HOST=127.0.0.1 python -c "from wsgi import app; app.run(host='127.0.0.1', port=5000, threaded=True)"
```

Open **`http://localhost:5000`**. The page shows `dw-node-01` by default. For another node, add `?dev=<id>` to the address or set `DW_DEV`.

On Linux use gunicorn instead of the last command. It must run with **one worker**, because the process holds a single MQTT client that fans messages out to every browser:

```
cd dashboard && MQTT_HOST=127.0.0.1 gunicorn -w 1 -k gthread --threads 16 -b 127.0.0.1:5000 wsgi:app
```

Gunicorn cannot run on Windows (it needs `fcntl`), so the Flask dev server above is the local substitute.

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

## Database

MongoDB database `drainwatch`. `cloud/mongo/init.js` creates the indexes.

| Collection | One document per | Main fields |
| --- | --- | --- |
| `readings` | Telemetry message | `dev`, `site`, `boot`, `seq`, `ts`, `rx` (time received), `lvl_cm`, `lvl_pct`, `rise`, `rain`, `rain_raw`, `soil`, `temp`, `rh`, `state`, `si` (state as 0 to 2), `rssi`, `buf`, `bm`, `sil` |
| `events` | State change, command, `cmd_ack`, online or offline change, or blockage warning | `dev`, `ts`, `type`, and depending on the type `from`, `to`, `lvl_pct`, `rise`, `cmd`, `ok`, `detail`, `on` |
| `devices` | Node | `_id` (device ID), `site`, `online`, `last_seen`, `state`, `latest` (newest reading), `thresholds`, `drain` (blockage check progress) |

`boot` is a random number picked at every start and `seq` counts up from 0. The unique index on `dev`, `boot` and `seq` drops a reading that arrives twice. A late reading is stored, but it does not replace a newer `latest`.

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
- The node sends telemetry with MQTT QoS 0 and only starts keeping readings once it notices the connection has dropped. Readings sent just before that can be lost.
- Only readings are deleted after 30 days. Events are kept until removed by hand.
- A state change that happens while the node is offline is not sent afterwards: it is missing from the event log and from the warning summary. The charts are still right, because every buffered reading carries its state.
- A hard-killed node shows offline within seconds on one machine, but a silent network drop takes about 1.5 times the node's keepalive (about 51 s measured with a 30 s keepalive).
- Thresholds saved with `set_thresholds` live in the node's flash and survive uploading new firmware. The page shows them once the node has connected (it reports them in its status message); until then, and with older firmware, the form shows the defaults (50%, 80%, 0.0083 and 0.5 cm/s).
- Retained status messages survive on the broker. Old devices can reappear after an ingest restart until their retained message is cleared (last command above).
- The dashboard runs as one gunicorn worker with 16 threads, and each open page holds one thread, so about 15 pages can be open at once.
