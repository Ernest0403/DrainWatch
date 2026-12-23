#include <Arduino.h>
#include <WiFi.h>
#include <PubSubClient.h>
#include <ArduinoJson.h>
#include <Preferences.h>
#include <DHT.h>
#include <esp_task_wdt.h>
#include <algorithm>
#include <cmath>
#include <time.h>

// ============================================================
// 1. CONFIGURATION (Update Wi-Fi & MQTT host here)
// ============================================================

// ---- Wi-Fi (must be 2.4 GHz) ----
#define WIFI_SSID       "YOUR_WIFI_SSID"     // set your 2.4 GHz network name here
#define WIFI_PASS       "YOUR_WIFI_PASSWORD" // set your Wi-Fi password here

// ---- MQTT Broker ----
//#define MQTT_HOST       "10.55.185.11" // Local Docker testing
#define MQTT_HOST     "34.31.238.119" // Person 1's GCP VM
#define MQTT_PORT       1883
#define DEVICE_ID       "dw-node-01"
#define SITE_ID         "drain-a"

// ---- Pin Assignment (Maker Feather AIoT S3) ----
#define RAIN_DO_PIN     4
#define SERVO_PIN       5
#define SOIL_PIN        6
#define RAIN_AO_PIN     7
#define LEVEL_PWR_PIN   9    // D9:  HW-038 '+' (VCC)
#define LEVEL_PIN       10   // D10: HW-038 'S' (Signal)
#define BUZZER_PIN      12   // D12: Onboard Piezo Buzzer (ensure PIEZO switch is ON)
#define LED_RED_PIN     38
#define LED_YELLOW_PIN  39
#define LED_GREEN_PIN   40
#define DHT_PIN         42

// ---- DHT Sensor Type ----
#define DHT_TYPE        DHT11

// ---- SG90 Servo Angles & Smooth Ramp ----
#define SERVO_OPEN_DEG    15
#define SERVO_CLOSED_DEG  105
#define SERVO_STEP_DEG    3    // 3 deg every 20 ms -> 90 deg in 0.6 s (low current spike)

// ---- Calibration (HW-038: ~600 dry, ~1200 yellow, ~1500 red) ----
#define DRAIN_DEPTH_CM  4.0f
#define LEVEL_DRY       600    // Raw ADC when dry (0%)
#define LEVEL_FULL      1600   // Raw ADC just above full (1500 = 90%)
#define SOIL_DRY        4095   // Raw ADC reading in air
#define SOIL_WET        2170   // Raw ADC reading in water
#define RAIN_HEAVY_ADC  1800   // Below this ADC value = heavy rain

// ============================================================
// 2. DATA TYPES & GLOBALS
// ============================================================

enum State : uint8_t { NORMAL = 0, WATCH = 1, DANGER = 2 };
enum BarrierMode : uint8_t { BARRIER_AUTO = 0, BARRIER_OPEN = 1, BARRIER_CLOSE = 2 };

struct Config {
  float watchPct      = 50.0f;   // Level >= 50% -> WATCH
  float dangerPct     = 80.0f;   // Level >= 80% -> DANGER
  float watchRise     = 0.0083f; // cm/s (raining, soil < 80%)
  float watchRiseWet  = 0.0042f; // cm/s (raining, soil >= 80%)
  float dangerRise    = 0.5f;    // cm/s -> DANGER
  int   soilSaturated = 80;      // % soil moisture threshold
};

struct Reading {
  uint32_t ts;      // Unix seconds, or 0 if the clock was not synced when the reading was taken
  uint32_t seq;
  uint32_t ms;      // millis() when taken: lets a reading buffered before NTP sync get its real time later
  float    lvlCm, lvlPct, rise, temp, rh;
  uint16_t rainRaw;
  uint8_t  rain, soil, state, buf;
  uint8_t  bm, sil; // barrier mode (BarrierMode) and buzzer-silenced flag, as the node was at that moment
};

static Config      cfg;
static bool        buzzerSilenced = false;
static uint32_t    testAlarmUntil = 0;
static BarrierMode barrierMode    = BARRIER_AUTO;
static const char* STATE_NAMES[3] = { "NORMAL", "WATCH", "DANGER" };
static const char* BARRIER_NAMES[3] = { "auto", "open", "close" };

// ---- Hardware Objects ----
static DHT dht(DHT_PIN, DHT_TYPE);

// ---- Rise-Rate Buffer (one sample every 250 ms) ----
static const int WIN      = 40;  // 10 s: the reported rise and the WATCH rule (long, to average out sensor noise)
static const int WIN_FAST = 12;  // 3 s: only to catch a sudden DANGER rise, which 10 s would average away
static float     hBuf[WIN];
static uint32_t  tBuf[WIN];
static int       hCount = 0, hHead = 0;
static int       lastLevelRaw = 0;

// ---- Alarm / Actuator State ----
static uint32_t clearSince     = 0;
static int      curServoDeg    = SERVO_OPEN_DEG;
static int      targetServoDeg = SERVO_OPEN_DEG;

// ---- Network & PSRAM Offline Buffer ----
static WiFiClient   netClient;
static PubSubClient mqtt(netClient);
static Preferences  prefs;

static char telemetryTopic[64];
static char eventTopic[64];
static char statusTopic[64];
static char cmdTopic[64];

static const size_t BUF_CAP    = 4000; // 4000 x sizeof(Reading) = about 160 KB in PSRAM
static Reading*     ring       = nullptr;
static size_t       ringHead   = 0, ringCount = 0;
static uint32_t     bootId     = 0, seqNo = 0;
static bool         ntpStarted = false;
static uint32_t     lastWifiTry = 0;

// ---- Main Loop State ----
static State    curState    = NORMAL;
static float    lastLvlCm   = NAN, lastLvlPct = 0.0f, lastRise = 0.0f;
static float    lastTemp    = NAN, lastRh = NAN;   // NaN until the first good DHT11 read; sent as null
static uint8_t  lastRain    = 0, lastSoil = 0;
static uint16_t lastRainRaw = 4095;

static uint32_t tSense = 0, tDht = 0, tOut = 0, tPub = 0, tReconn = 0;

// ============================================================
// 3. SENSORS (HW-038 Analog Water Level)
// ============================================================

void sensorsInit() {
  pinMode(LEVEL_PWR_PIN, OUTPUT);
  digitalWrite(LEVEL_PWR_PIN, LOW);
  pinMode(RAIN_DO_PIN, INPUT);
  analogReadResolution(12);
  dht.begin();
}

static float readRawLevelCm() {
  int s[7];
  digitalWrite(LEVEL_PWR_PIN, HIGH);
  delay(5);
  for (int i = 0; i < 7; i++) {
    s[i] = analogRead(LEVEL_PIN);
    delay(2);
  }
  digitalWrite(LEVEL_PWR_PIN, LOW); // Unpowered between reads (less corrosion)

  std::sort(s, s + 7);
  lastLevelRaw = s[3];

  float frac = (float)(lastLevelRaw - LEVEL_DRY) / (float)(LEVEL_FULL - LEVEL_DRY);
  return constrain(frac, 0.0f, 1.0f) * DRAIN_DEPTH_CM;
}

// The median of the last LEVEL_SMOOTH reads. The sensor sometimes jumps for a read or two (a splash, a
// poor contact), which looked like a sudden flood. A real change shows up about half a second later.
static const int LEVEL_SMOOTH = 5;

float readLevelCm() {
  static float last[LEVEL_SMOOTH];
  static int   count = 0, head = 0;
  last[head] = readRawLevelCm();
  head = (head + 1) % LEVEL_SMOOTH;
  if (count < LEVEL_SMOOTH) count++;

  float s[LEVEL_SMOOTH];
  std::copy(last, last + count, s);
  std::sort(s, s + count);
  return s[count / 2];
}

void pushLevel(float levelCm, uint32_t tMs) {
  hBuf[hHead] = levelCm;
  tBuf[hHead] = tMs;
  hHead = (hHead + 1) % WIN;
  if (hCount < WIN) hCount++;
}

// Least-squares slope over the newest `samples` readings
static float slopeCmPerSec(int samples) {
  int n = min(samples, hCount);
  if (n < 4) return 0.0f;
  double tMean = 0.0, hMean = 0.0;
  for (int k = 1; k <= n; k++) {
    int i = (hHead - k + WIN) % WIN;
    tMean += tBuf[i] / 1000.0;
    hMean += hBuf[i];
  }
  tMean /= n;
  hMean /= n;

  double num = 0.0, den = 0.0;
  for (int k = 1; k <= n; k++) {
    int i = (hHead - k + WIN) % WIN;
    double dt = tBuf[i] / 1000.0 - tMean;
    num += dt * (hBuf[i] - hMean);
    den += dt * dt;
  }
  return den > 0.0 ? (float)(num / den) : 0.0f;
}

// The 10 s slope, unless the last 3 s already rise fast enough for DANGER
float riseRateCmPerSec() {
  float fast = slopeCmPerSec(WIN_FAST);
  return fast >= cfg.dangerRise ? fast : slopeCmPerSec(WIN);
}

void readRain(uint8_t &rainLevel, uint16_t &rainRaw) {
  bool raining = (digitalRead(RAIN_DO_PIN) == LOW); // Active LOW
  rainRaw = (uint16_t)analogRead(RAIN_AO_PIN);
  if (!raining) {
    rainLevel = 0;
  } else {
    rainLevel = (rainRaw <= RAIN_HEAVY_ADC) ? 2 : 1;
  }
}

uint8_t readSoilPct() {
  int raw = analogRead(SOIL_PIN);
  long pct = map(raw, SOIL_DRY, SOIL_WET, 0, 100);
  return (uint8_t)constrain(pct, 0, 100);
}

void readDht(float &tempC, float &rhPct) {
  static uint8_t fails = 0;
  float t = dht.readTemperature();
  float h = dht.readHumidity();
  if (isnan(t) || isnan(h)) {
    if (fails < 255) fails++;
    if (fails >= 3) { tempC = NAN; rhPct = NAN; } // 3 failed reads in a row (15 s): sensor missing, show no value
    return;                                       // a single failed read keeps the last good value
  }
  fails = 0;
  tempC = t;
  rhPct = h;
}

// ============================================================
// 4. STATE MACHINE & OUTPUTS (R/Y/G LEDs + Soft-Start SG90 + Piezo)
// ============================================================

// Drives SG90 directly on LEDC Channel 0 (Timer 0, 50 Hz, 14-bit)
static void writeServoDeg(int deg) {
  deg = constrain(deg, 0, 180);
  uint32_t us   = 500UL + ((uint32_t)deg * 2000UL) / 180UL; // 500–2500 us
  uint32_t duty = (us * 16384UL) / 20000UL;                 // 20,000 us = 50 Hz
  ledcWrite(SERVO_PIN, duty);
}

void alarmInit() {
  pinMode(LED_RED_PIN, OUTPUT);
  pinMode(LED_YELLOW_PIN, OUTPUT);
  pinMode(LED_GREEN_PIN, OUTPUT);
  digitalWrite(LED_RED_PIN, LOW);
  digitalWrite(LED_YELLOW_PIN, LOW);
  digitalWrite(LED_GREEN_PIN, LOW);

  // 1. SG90 Servo attached ONCE to Channel 0 (continuous 50 Hz PWM)
  ledcAttachChannel(SERVO_PIN, 50, 14, 0);
  curServoDeg    = SERVO_OPEN_DEG;
  targetServoDeg = SERVO_OPEN_DEG;
  writeServoDeg(curServoDeg);

  // 2. Piezo Buzzer fixed at 2000 Hz on Channel 4 (Timer 2 — separate timer)
  ledcAttachChannel(BUZZER_PIN, 2000, 8, 4);
  ledcWrite(BUZZER_PIN, 0);
}

// Flowchart Conditions + Fast 2 s Demo Downgrade Hold:
//   DANGER: lvl >= 80% OR rise >= 0.5 cm/s
//   WATCH : lvl >= 50%, OR (raining AND rise >= riseLimit)
//           where riseLimit = 0.0042 cm/s (soil >= 80%) else 0.0083 cm/s
//   NORMAL: otherwise
State evaluateState(float pct, float rise, bool raining, int soilPct, State cur) {
  State target = NORMAL;

  if (pct >= cfg.dangerPct || rise >= cfg.dangerRise) {
    target = DANGER;
  } else if (pct >= cfg.watchPct) {
    target = WATCH;
  } else if (raining) {
    float riseLimit = (soilPct >= cfg.soilSaturated) ? cfg.watchRiseWet : cfg.watchRise;
    if (rise >= riseLimit) {
      target = WATCH;
    }
  }

  // Escalate immediately
  if (target > cur) {
    clearSince = 0;
    return target;
  }

  // Downgrade only after lower state holds for 2 s
  if (target < cur) {
    if (clearSince == 0) clearSince = millis();
    if (millis() - clearSince >= 2000UL) {
      clearSince = 0;
      return target;
    }
    return cur;
  }

  clearSince = 0;
  return cur;
}

void driveOutputs(State state, uint32_t nowMs) {
  bool testing = (testAlarmUntil != 0 && (int32_t)(testAlarmUntil - nowMs) > 0);
  State eff = testing ? DANGER : state;

  // 1. Traffic Light LEDs (R / Y / G)
  bool redOn = false, yellowOn = false, greenOn = false;
  if (eff == NORMAL) {
    greenOn = true;                          // Steady green
  } else if (eff == WATCH) {
    yellowOn = ((nowMs / 500) % 2 == 0);     // 1 Hz yellow blink
  } else {
    redOn = ((nowMs / 150) % 2 == 0);        // Fast red blink
  }

  digitalWrite(LED_RED_PIN,    redOn    ? HIGH : LOW);
  digitalWrite(LED_YELLOW_PIN, yellowOn ? HIGH : LOW);
  digitalWrite(LED_GREEN_PIN,  greenOn  ? HIGH : LOW);

  // 2. Smooth Soft-Start SG90 Servo (steps 3 deg every 20 ms to prevent VUSB brownout)
  int desiredDeg = (barrierMode == BARRIER_OPEN)  ? SERVO_OPEN_DEG :
                   (barrierMode == BARRIER_CLOSE) ? SERVO_CLOSED_DEG :
                   (eff == DANGER)                ? SERVO_CLOSED_DEG : SERVO_OPEN_DEG;

  if (desiredDeg != targetServoDeg) {
    Serial.printf(">>> SERVO TARGET: %d -> %d deg\n", curServoDeg, desiredDeg);
    targetServoDeg = desiredDeg;
  }

  bool servoMoving = (curServoDeg != targetServoDeg);
  if (servoMoving) {
    if (curServoDeg < targetServoDeg) {
      curServoDeg = min(curServoDeg + SERVO_STEP_DEG, targetServoDeg);
    } else {
      curServoDeg = max(curServoDeg - SERVO_STEP_DEG, targetServoDeg);
    }
    writeServoDeg(curServoDeg);
  }

  // 3. Built-in Piezo Buzzer (paused briefly while servo steps to avoid combined current spike)
  static bool lastBuzzOn = false;
  bool buzzOn = false;
  if (!buzzerSilenced && !servoMoving && eff != NORMAL) {
    buzzOn = (eff == WATCH) ? yellowOn : redOn;
  }
  if (buzzOn != lastBuzzOn) {
    ledcWrite(BUZZER_PIN, buzzOn ? 128 : 0);
    lastBuzzOn = buzzOn;
  }
}

// ============================================================
// 5. NETWORKING, MQTT, PSRAM BUFFER & WATCHDOG
// ============================================================

void loadConfig() {
  prefs.begin("drainwatch_demo", true);
  cfg.watchPct     = prefs.getFloat("wPct",     cfg.watchPct);
  cfg.dangerPct    = prefs.getFloat("dPct",     cfg.dangerPct);
  cfg.watchRise    = prefs.getFloat("wRise",    cfg.watchRise);
  cfg.watchRiseWet = prefs.getFloat("wRiseWet", cfg.watchRiseWet);
  cfg.dangerRise   = prefs.getFloat("dRise",    cfg.dangerRise);
  prefs.end();

  snprintf(telemetryTopic, sizeof telemetryTopic, "drainwatch/%s/telemetry", DEVICE_ID);
  snprintf(eventTopic,     sizeof eventTopic,     "drainwatch/%s/event",     DEVICE_ID);
  snprintf(statusTopic,    sizeof statusTopic,    "drainwatch/%s/status",    DEVICE_ID);
  snprintf(cmdTopic,       sizeof cmdTopic,       "drainwatch/%s/cmd",       DEVICE_ID);
}

void saveConfig() {
  prefs.begin("drainwatch_demo", false);
  prefs.putFloat("wPct",     cfg.watchPct);
  prefs.putFloat("dPct",     cfg.dangerPct);
  prefs.putFloat("wRise",    cfg.watchRise);
  prefs.putFloat("wRiseWet", cfg.watchRiseWet);
  prefs.putFloat("dRise",    cfg.dangerRise);
  prefs.end();
}

void bufferInit() {
  ring = (Reading*) ps_malloc(BUF_CAP * sizeof(Reading));
  if (!ring) Serial.println("PSRAM alloc failed: offline buffer disabled");
  bootId = esp_random();
}

void watchdogInit() {
  esp_task_wdt_config_t wdt = {
    .timeout_ms     = 30000,
    .idle_core_mask = 0,
    .trigger_panic  = true
  };
  esp_task_wdt_reconfigure(&wdt); // ESP32 Arduino core 3.x
  esp_task_wdt_add(NULL);
}

// Retained status: online plus the thresholds in force, so the dashboard shows the node's real values
// (they are saved in flash and survive a firmware upload). The last will stays {"online":false}.
static void publishStatus() {
  JsonDocument doc;
  doc["online"] = true;
  JsonObject thr = doc["thr"].to<JsonObject>();
  thr["watch_pct"]   = roundf(cfg.watchPct * 10.0f) / 10.0f;
  thr["danger_pct"]  = roundf(cfg.dangerPct * 10.0f) / 10.0f;
  thr["watch_rise"]  = roundf(cfg.watchRise * 10000.0f) / 10000.0f;
  thr["danger_rise"] = roundf(cfg.dangerRise * 10000.0f) / 10000.0f;

  char out[200];
  size_t n = serializeJson(doc, out, sizeof out);
  mqtt.publish(statusTopic, (const uint8_t*) out, n, true);
}

static void sendAck(const char* cmd, bool ok, const char* detail) {
  JsonDocument doc;
  doc["dev"]  = DEVICE_ID;
  doc["ts"]   = (uint32_t) time(nullptr);
  doc["type"] = "cmd_ack";
  doc["cmd"]  = cmd;
  doc["ok"]   = ok;
  if (detail) doc["detail"] = detail;

  char out[256];
  size_t n = serializeJson(doc, out, sizeof out);
  mqtt.publish(eventTopic, (const uint8_t*) out, n, false);
}

static void onCommand(char* topic, byte* payload, unsigned int len) {
  JsonDocument doc;
  if (deserializeJson(doc, payload, len)) {
    sendAck("?", false, "bad JSON");
    return;
  }
  const char* cmd = doc["cmd"] | "";

  if (!strcmp(cmd, "silence")) {
    buzzerSilenced = true;
    sendAck(cmd, true, nullptr);
  } else if (!strcmp(cmd, "test_alarm")) {
    buzzerSilenced = false;
    testAlarmUntil = millis() + 5000UL;
    sendAck(cmd, true, nullptr);
  } else if (!strcmp(cmd, "barrier")) {
    const char* m = doc["mode"] | "";
    if      (!strcmp(m, "auto"))  barrierMode = BARRIER_AUTO;
    else if (!strcmp(m, "open"))  barrierMode = BARRIER_OPEN;
    else if (!strcmp(m, "close")) barrierMode = BARRIER_CLOSE;
    else { sendAck(cmd, false, "mode must be auto, open or close"); return; }
    sendAck(cmd, true, m);
  } else if (!strcmp(cmd, "set_thresholds")) {
    float wp = doc["watch_pct"]   | cfg.watchPct;
    float dp = doc["danger_pct"]  | cfg.dangerPct;
    float wr = doc["watch_rise"]  | cfg.watchRise;
    float dr = doc["danger_rise"] | cfg.dangerRise;
    if (wp <= 0 || dp > 100 || wp >= dp || wr <= 0 || wr >= dr) {
      sendAck(cmd, false, "need 0 < watch < danger");
      return;
    }
    cfg.watchPct     = wp;
    cfg.dangerPct    = dp;
    cfg.watchRise    = wr;
    cfg.watchRiseWet = wr / 2.0f;
    cfg.dangerRise   = dr;
    saveConfig();
    sendAck(cmd, true, nullptr);
    publishStatus();
  } else {
    sendAck(cmd, false, "unknown command");
  }
}

static bool mqttConnect() {
  mqtt.setServer(MQTT_HOST, MQTT_PORT);
  mqtt.setBufferSize(512);
  mqtt.setKeepAlive(30);
  mqtt.setSocketTimeout(2); // Prevents 15 s freeze if broker drops
  mqtt.setCallback(onCommand);

  if (!mqtt.connect(DEVICE_ID, statusTopic, 1, true, "{\"online\":false}")) {
    return false;
  }
  publishStatus();
  mqtt.subscribe(cmdTopic, 1);
  Serial.println("MQTT connected");
  return true;
}

void netConnectLoop() {
  uint32_t now = millis();
  if (WiFi.status() != WL_CONNECTED) {
    if (lastWifiTry == 0 || (now - lastWifiTry >= 15000UL)) {
      lastWifiTry = now;
      Serial.println("Connecting Wi-Fi...");
      WiFi.mode(WIFI_STA);
      WiFi.setTxPower(WIFI_POWER_13dBm); // Lower peak TX current to protect VUSB
      WiFi.begin(WIFI_SSID, WIFI_PASS);
    }
    return;
  }
  if (!ntpStarted) {
    configTime(8 * 3600, 0, "pool.ntp.org");
    ntpStarted = true;
    Serial.println("Wi-Fi connected, NTP started");
  }
  if (!mqtt.connected()) {
    mqttConnect();
  }
}

static void bufferPush(const Reading& r) {
  if (!ring) return;
  ring[ringHead] = r;
  ringHead = (ringHead + 1) % BUF_CAP;
  if (ringCount < BUF_CAP) ringCount++;
}

static bool publishReading(const Reading& r) {
  JsonDocument doc;
  doc["dev"]      = DEVICE_ID;
  doc["site"]     = SITE_ID;
  doc["boot"]     = bootId;
  doc["seq"]      = r.seq;
  uint32_t ts = r.ts;
  if (ts == 0) {                                    // taken before the clock synced: date it from how long ago it was
    time_t epoch = time(nullptr);
    if (epoch > 1700000000) ts = (uint32_t)epoch - (millis() - r.ms) / 1000UL;
  }
  doc["ts"]       = ts;
  doc["lvl_cm"]   = roundf(r.lvlCm * 100.0f) / 100.0f;
  doc["lvl_pct"]  = roundf(r.lvlPct * 10.0f) / 10.0f;
  doc["rise"]     = roundf(r.rise * 10000.0f) / 10000.0f;
  doc["rain"]     = r.rain;
  doc["rain_raw"] = r.rainRaw;
  doc["soil"]     = r.soil;
  doc["temp"]     = roundf(r.temp * 10.0f) / 10.0f;
  doc["rh"]       = roundf(r.rh * 10.0f) / 10.0f;
  doc["state"]    = STATE_NAMES[r.state];
  doc["rssi"]     = WiFi.RSSI();
  doc["buf"]      = r.buf;
  doc["bm"]       = BARRIER_NAMES[r.bm];
  doc["sil"]      = r.sil;

  char out[384];
  size_t n = serializeJson(doc, out, sizeof out);
  return mqtt.publish(telemetryTopic, (const uint8_t*) out, n, false);
}

void sendOrBuffer(Reading r) {
  r.seq = seqNo++;
  r.buf = mqtt.connected() ? 0 : 1;
  if (r.buf == 0 && ringCount == 0 && publishReading(r)) return;
  bufferPush(r);
}

void bufferFlush() {
  if (!ring || !mqtt.connected()) return;
  for (int i = 0; i < 10 && ringCount > 0; i++) {
    size_t tail = (ringHead + BUF_CAP - ringCount) % BUF_CAP;
    if (!publishReading(ring[tail])) return;
    ringCount--;
    mqtt.loop();
  }
}

void publishStateEvent(State from, State to, float lvlPct, float rise) {
  if (!mqtt.connected()) return;
  JsonDocument doc;
  doc["dev"]     = DEVICE_ID;
  doc["ts"]      = (uint32_t) time(nullptr);
  doc["type"]    = "state";
  doc["from"]    = STATE_NAMES[from];
  doc["to"]      = STATE_NAMES[to];
  doc["lvl_pct"] = roundf(lvlPct * 10.0f) / 10.0f;
  doc["rise"]    = roundf(rise * 10000.0f) / 10000.0f;

  char out[256];
  size_t n = serializeJson(doc, out, sizeof out);
  mqtt.publish(eventTopic, (const uint8_t*) out, n, false);
}

// ============================================================
// 6. SETUP & MAIN LOOP
// ============================================================

void setup() {
  Serial.begin(115200);
  delay(500);
  Serial.println("DrainWatch booting (soft-start SG90 + power-safe mode)...");

  loadConfig();
  sensorsInit();
  alarmInit();
  bufferInit();
  netConnectLoop();
  watchdogInit();
}

void loop() {
  esp_task_wdt_reset();
  uint32_t now = millis();

  // 1. Sensors & state machine (every 250 ms = 4x/sec)
  if (now - tSense >= 250UL) {
    tSense = now;
    readRain(lastRain, lastRainRaw);
    lastSoil = readSoilPct();

    float cm = readLevelCm();
    if (!isnan(cm)) {
      lastLvlCm  = cm;
      lastLvlPct = (cm / DRAIN_DEPTH_CM) * 100.0f;
      pushLevel(cm, now);
      lastRise = riseRateCmPerSec();

      State next = evaluateState(lastLvlPct, lastRise, lastRain > 0, lastSoil, curState);
      if (next != curState) {
        buzzerSilenced = false;
        publishStateEvent(curState, next, lastLvlPct, lastRise);
        Serial.printf("State: %s -> %s (lvl=%.1f%%, rise=%.4f cm/s, raw=%d)\n",
                      STATE_NAMES[curState], STATE_NAMES[next], lastLvlPct, lastRise, lastLevelRaw);
        curState = next;
      }
    }
  }

  // 2. DHT11 (every 5 s)
  if (now - tDht >= 5000UL) {
    tDht = now;
    readDht(lastTemp, lastRh);
  }

  // 3. Drive LEDs, smooth-ramp servo & buzzer (every 20 ms)
  if (now - tOut >= 20UL) {
    tOut = now;
    driveOutputs(curState, now);
  }

  // 4. Publish telemetry (1 s in Normal, 0.5 s in Watch/Danger)
  uint32_t pubInterval = (curState == NORMAL) ? 1000UL : 500UL;
  if (now - tPub >= pubInterval) {
    tPub = now;
    if (!isnan(lastLvlCm)) {
      time_t epoch = time(nullptr);
      Reading r = {
        .ts      = (epoch > 1700000000) ? (uint32_t)epoch : 0,
        .seq     = 0,
        .ms      = now,
        .lvlCm   = lastLvlCm,
        .lvlPct  = lastLvlPct,
        .rise    = lastRise,
        .temp    = lastTemp,
        .rh      = lastRh,
        .rainRaw = lastRainRaw,
        .rain    = lastRain,
        .soil    = lastSoil,
        .state   = (uint8_t)curState,
        .buf     = 0,
        .bm      = (uint8_t)barrierMode,
        .sil     = (uint8_t)(buzzerSilenced ? 1 : 0)
      };
      sendOrBuffer(r);
      Serial.printf(
        "Telemetry [%s]: %.2f cm (%.1f%% raw=%d) rise=%.4f cm/s | rain=%u (raw=%u) | soil=%u%% | DHT=%.1fC %.1f%% | state=%s servo=%d\n",
        mqtt.connected() ? "MQTT OK" : "BUFFERED",
        r.lvlCm, r.lvlPct, lastLevelRaw, r.rise,
        r.rain, r.rainRaw, r.soil,
        r.temp, r.rh,
        STATE_NAMES[r.state], curServoDeg
      );
    }
  }

  // 5. Reconnect Wi-Fi / MQTT (every 5 s while down)
  if (!mqtt.connected() && (now - tReconn >= 5000UL)) {
    tReconn = now;
    netConnectLoop();
  }

  // 6. Keep MQTT alive and flush offline buffer
  if (mqtt.connected()) mqtt.loop();
  bufferFlush();
}
