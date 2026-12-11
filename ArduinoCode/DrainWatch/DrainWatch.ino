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
#define WIFI_SSID       "POCO X8 Pro Max"
#define WIFI_PASS       "koh040108"

// ---- MQTT Broker ----
#define MQTT_HOST       "10.55.185.11" // Local Docker testing
//#define MQTT_HOST     "34.31.238.119" // Person 1's GCP VM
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

// ---- SG90 Servo Angles ----
#define SERVO_OPEN_DEG   15
#define SERVO_CLOSED_DEG 105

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
  float watchPct      = 55.0f;  // Triggers Yellow at raw ~1150 (1200 = 60%)
  float dangerPct     = 85.0f;  // Triggers Red + Servo at raw ~1450 (1500 = 90%)
  float watchRise     = 0.05f;
  float watchRiseWet  = 0.025f;
  float dangerRise    = 0.15f;
  int   soilSaturated = 80;
};

struct Reading {
  uint32_t ts;
  uint32_t seq;
  float    lvlCm, lvlPct, rise, temp, rh;
  uint16_t rainRaw;
  uint8_t  rain, soil, state, buf;
};

static Config      cfg;
static bool        buzzerSilenced = false;
static uint32_t    testAlarmUntil = 0;
static BarrierMode barrierMode    = BARRIER_AUTO;
static const char* STATE_NAMES[3] = { "NORMAL", "WATCH", "DANGER" };

// ---- Hardware Objects ----
static DHT dht(DHT_PIN, DHT_TYPE);

// ---- Rise-Rate Buffer (3 s window: 12 samples x 250 ms) ----
static const int WIN = 12;
static float     hBuf[WIN];
static uint32_t  tBuf[WIN];
static int       hCount = 0, hHead = 0;
static int       lastLevelRaw = 0;

// ---- Alarm / Actuator State ----
static uint32_t clearSince     = 0;
static int      lastServoAngle = -1;
static uint32_t servoMoveMs    = 0;
static bool     servoActive    = false;

// ---- Network & PSRAM Offline Buffer ----
static WiFiClient   netClient;
static PubSubClient mqtt(netClient);
static Preferences  prefs;

static char telemetryTopic[64];
static char eventTopic[64];
static char statusTopic[64];
static char cmdTopic[64];

static const size_t BUF_CAP    = 4000; // ~112 KB in PSRAM
static Reading*     ring       = nullptr;
static size_t       ringHead   = 0, ringCount = 0;
static uint32_t     bootId     = 0, seqNo = 0;
static bool         ntpStarted = false;

// ---- Main Loop State ----
static State    curState    = NORMAL;
static float    lastLvlCm   = NAN, lastLvlPct = 0.0f, lastRise = 0.0f;
static float    lastTemp    = 0.0f, lastRh = 0.0f;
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

float readLevelCm() {
  return readRawLevelCm();
}

void pushLevel(float levelCm, uint32_t tMs) {
  hBuf[hHead] = levelCm;
  tBuf[hHead] = tMs;
  hHead = (hHead + 1) % WIN;
  if (hCount < WIN) hCount++;
}

float riseRateCmPerSec() {
  if (hCount < 4) return 0.0f;
  double tMean = 0.0, hMean = 0.0;
  for (int i = 0; i < hCount; i++) {
    tMean += tBuf[i] / 1000.0;
    hMean += hBuf[i];
  }
  tMean /= hCount;
  hMean /= hCount;

  double num = 0.0, den = 0.0;
  for (int i = 0; i < hCount; i++) {
    double dt = tBuf[i] / 1000.0 - tMean;
    num += dt * (hBuf[i] - hMean);
    den += dt * dt;
  }
  return den > 0.0 ? (float)(num / den) : 0.0f;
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
  float t = dht.readTemperature();
  float h = dht.readHumidity();
  if (!isnan(t)) tempC = t;
  if (!isnan(h)) rhPct = h;
}

// ============================================================
// 4. STATE MACHINE & OUTPUTS (R/Y/G LEDs + Native SG90 + Piezo)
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

  // 1. SG90 Servo locked to Channel 0 (Timer 0, 50 Hz, 14-bit)
  ledcAttachChannel(SERVO_PIN, 50, 14, 0);
  writeServoDeg(SERVO_OPEN_DEG);
  lastServoAngle = SERVO_OPEN_DEG;
  servoMoveMs    = millis();
  servoActive    = true;

  // 2. Piezo Buzzer fixed at 2000 Hz on Channel 4 (Timer 2)
  ledcAttachChannel(BUZZER_PIN, 2000, 8, 4);
  ledcWrite(BUZZER_PIN, 0);
}

// Level-only state mapping:
//   < 55%       -> NORMAL (Green)
//   55% – 84%   -> WATCH  (Yellow)
//   >= 85%      -> DANGER (Red + Servo Closed)
State evaluateState(float pct, float rise, bool raining, int soilPct, State cur) {
  (void)rise; (void)raining; (void)soilPct;

  // Escalate immediately
  if (pct >= 85.0f) { clearSince = 0; return DANGER; }
  if (cur == NORMAL && pct >= 55.0f) { clearSince = 0; return WATCH; }

  // Hysteresis: must drop well below threshold for 2 s before going down
  State target = cur;
  if (cur == DANGER && pct < 70.0f) target = (pct >= 55.0f) ? WATCH : NORMAL;
  if (cur == WATCH  && pct < 40.0f) target = NORMAL;

  if (target < cur) {
    if (clearSince == 0) clearSince = millis();
    if (millis() - clearSince >= 2000UL) { clearSince = 0; return target; }
  } else {
    clearSince = 0;
  }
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

  // 2. Built-in Piezo Buzzer (toggle duty only — no frequency-change glitches)
  static bool lastBuzzOn = false;
  bool buzzOn = false;
  if (!buzzerSilenced && eff != NORMAL) {
    buzzOn = (eff == WATCH) ? yellowOn : redOn;
  }
  if (buzzOn != lastBuzzOn) {
    ledcWrite(BUZZER_PIN, buzzOn ? 128 : 0);
    lastBuzzOn = buzzOn;
  }

  // 3. Simple SG90 Servo (attaches only to move, then detaches completely)
  int angle = (barrierMode == BARRIER_OPEN)  ? SERVO_OPEN_DEG :
              (barrierMode == BARRIER_CLOSE) ? SERVO_CLOSED_DEG :
              (eff == DANGER)                ? SERVO_CLOSED_DEG : SERVO_OPEN_DEG;

  if (angle != lastServoAngle) {
    Serial.printf(">>> SERVO MOVE: %d -> %d deg\n", lastServoAngle, angle);
    ledcAttachChannel(SERVO_PIN, 50, 14, 0);
    writeServoDeg(angle);
    lastServoAngle = angle;
    servoMoveMs    = nowMs;
    servoActive    = true;
  } else if (servoActive && (nowMs - servoMoveMs >= 600UL)) {
    ledcDetach(SERVO_PIN);       // Completely disconnect PWM
    pinMode(SERVO_PIN, OUTPUT);
    digitalWrite(SERVO_PIN, LOW);
    servoActive = false;
  }

}

// ============================================================
// 5. NETWORKING, MQTT, PSRAM BUFFER & WATCHDOG
// ============================================================

void loadConfig() {
  prefs.begin("drainwatch_cal", true); // Fresh namespace for 55% / 85% defaults
  cfg.watchPct   = prefs.getFloat("wPct",  cfg.watchPct);
  cfg.dangerPct  = prefs.getFloat("dPct",  cfg.dangerPct);
  cfg.watchRise  = prefs.getFloat("wRise", cfg.watchRise);
  cfg.dangerRise = prefs.getFloat("dRise", cfg.dangerRise);
  prefs.end();
  cfg.watchRiseWet = cfg.watchRise / 2.0f;

  snprintf(telemetryTopic, sizeof telemetryTopic, "drainwatch/%s/telemetry", DEVICE_ID);
  snprintf(eventTopic,     sizeof eventTopic,     "drainwatch/%s/event",     DEVICE_ID);
  snprintf(statusTopic,    sizeof statusTopic,    "drainwatch/%s/status",    DEVICE_ID);
  snprintf(cmdTopic,       sizeof cmdTopic,       "drainwatch/%s/cmd",       DEVICE_ID);
}

void saveConfig() {
  prefs.begin("drainwatch_cal", false);
  prefs.putFloat("wPct",  cfg.watchPct);
  prefs.putFloat("dPct",  cfg.dangerPct);
  prefs.putFloat("wRise", cfg.watchRise);
  prefs.putFloat("dRise", cfg.dangerRise);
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
  } else {
    sendAck(cmd, false, "unknown command");
  }
}

static bool mqttConnect() {
  mqtt.setServer(MQTT_HOST, MQTT_PORT);
  mqtt.setBufferSize(512);
  mqtt.setKeepAlive(30);
  mqtt.setCallback(onCommand);

  if (!mqtt.connect(DEVICE_ID, statusTopic, 1, true, "{\"online\":false}")) {
    return false;
  }
  mqtt.publish(statusTopic, "{\"online\":true}", true);
  mqtt.subscribe(cmdTopic, 1);
  Serial.println("MQTT connected");
  return true;
}

void netConnectLoop() {
  if (WiFi.status() != WL_CONNECTED) {
    Serial.println("Connecting Wi-Fi...");
    WiFi.mode(WIFI_STA);
    WiFi.begin(WIFI_SSID, WIFI_PASS);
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
  doc["ts"]       = r.ts;
  doc["lvl_cm"]   = roundf(r.lvlCm * 100.0f) / 100.0f;
  doc["lvl_pct"]  = roundf(r.lvlPct * 10.0f) / 10.0f;
  doc["rise"]     = roundf(r.rise * 1000.0f) / 1000.0f;
  doc["rain"]     = r.rain;
  doc["rain_raw"] = r.rainRaw;
  doc["soil"]     = r.soil;
  doc["temp"]     = roundf(r.temp * 10.0f) / 10.0f;
  doc["rh"]       = roundf(r.rh * 10.0f) / 10.0f;
  doc["state"]    = STATE_NAMES[r.state];
  doc["rssi"]     = WiFi.RSSI();
  doc["buf"]      = r.buf;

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
  doc["rise"]    = roundf(rise * 1000.0f) / 1000.0f;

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
  Serial.println("DrainWatch booting (calibrated + auto-relax SG90)...");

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
        Serial.printf("State: %s -> %s (lvl=%.1f%%, raw=%d)\n",
                      STATE_NAMES[curState], STATE_NAMES[next], lastLvlPct, lastLevelRaw);
        curState = next;
      }
    }
  }

  // 2. DHT11 (every 5 s)
  if (now - tDht >= 5000UL) {
    tDht = now;
    readDht(lastTemp, lastRh);
  }

  // 3. Drive LEDs, buzzer & servo (every 50 ms)
  if (now - tOut >= 50UL) {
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
        .lvlCm   = lastLvlCm,
        .lvlPct  = lastLvlPct,
        .rise    = lastRise,
        .temp    = lastTemp,
        .rh      = lastRh,
        .rainRaw = lastRainRaw,
        .rain    = lastRain,
        .soil    = lastSoil,
        .state   = (uint8_t)curState,
        .buf     = 0
      };
      sendOrBuffer(r);
      Serial.printf(
        "Telemetry [%s]: %.2f cm (%.1f%% raw=%d) | rain=%u (raw=%u) | soil=%u%% | DHT=%.1fC %.1f%% | state=%s servo=%d\n",
        mqtt.connected() ? "MQTT OK" : "BUFFERED",
        r.lvlCm, r.lvlPct, lastLevelRaw,
        r.rain, r.rainRaw, r.soil,
        r.temp, r.rh,
        STATE_NAMES[r.state], lastServoAngle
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
