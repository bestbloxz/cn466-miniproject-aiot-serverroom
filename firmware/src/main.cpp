// Server-room monitor node for the Cucumber RIS.
// MQTT contract (base topic cn466/srv/<DEVICE_ID>):
//   telemetry  board -> gateway  {"temperature_c","humidity_pct","pressure_hpa","vibration_g","interval_s","rssi_dbm"}
//   cmd        gateway -> board  {"id":7,"action":"locate","seconds":10}
//                                {"id":8,"action":"set_interval","seconds":10}
//                                {"id":9,"action":"alarm","on":true}
//   ack        board -> gateway  {"id":7,"ok":true,"detail":"..."}
//   status     retained "online" / "offline" (offline is the broker-sent last will)
#include <Arduino.h>
#include <Wire.h>
#include <WiFi.h>
#include <PubSubClient.h>
#include <ArduinoJson.h>
#include <Adafruit_HTS221.h>
#include <Adafruit_BMP280.h>
#include <Adafruit_MPU6050.h>
#include "secret.h"

const char* DEVICE_ID = "rack-01";
const uint16_t MQTT_PORT = 1883;
const int I2C_SDA = 41;
const int I2C_SCL = 40;
const int LED_PIN = 2;
// The Cucumber's user LED is active-low (CircuitPython names GPIO2 "LED_INVERTED").
const uint8_t LED_ON = LOW;
const uint8_t LED_OFF = HIGH;

const unsigned long VIBRATION_SAMPLE_MS = 10;
const unsigned long MQTT_RETRY_MS = 5000;
// The gateway enforces the same limits; the board re-checks because MQTT input is untrusted.
const long MIN_INTERVAL_S = 2;
const long MAX_INTERVAL_S = 60;
const long MAX_LOCATE_S = 60;

WiFiClient wifiClient;
PubSubClient mqtt(wifiClient);
Adafruit_HTS221 hts;
Adafruit_BMP280 bmp;
Adafruit_MPU6050 mpu;

bool htsOk = false;
bool bmpOk = false;
bool mpuOk = false;

char topicTelemetry[64];
char topicCmd[64];
char topicAck[64];
char topicStatus[64];

unsigned long publishIntervalMs = 5000;
unsigned long lastPublish = 0;
unsigned long lastMqttAttempt = 0;
unsigned long lastVibrationSample = 0;

float restAccelG = 1.0f;
float peakVibrationG = 0.0f;

bool alarmOn = false;
unsigned long locateStart = 0;
unsigned long locateMs = 0;

// An upload or reset can land in the middle of a sensor read. The sensors stay powered, so one may
// keep holding SDA low, waiting for clock pulses that never come, and every later I2C call stalls.
// Standard bus clear: pulse SCL (up to 9 times, one byte plus ACK) until SDA is released, then send a STOP.
void clearI2cBus() {
  pinMode(I2C_SDA, INPUT_PULLUP);
  pinMode(I2C_SCL, INPUT_PULLUP);
  int sdaBefore = digitalRead(I2C_SDA);
  int sclBefore = digitalRead(I2C_SCL);

  // Set the level before switching to output; otherwise the pin briefly drives LOW, which is an
  // uncounted clock pulse (seen on the real board: SDA released with "0 pulses").
  digitalWrite(I2C_SCL, HIGH);
  pinMode(I2C_SCL, OUTPUT_OPEN_DRAIN);
  int pulses = 0;
  while (digitalRead(I2C_SDA) == LOW && pulses < 9) {
    digitalWrite(I2C_SCL, LOW);
    delayMicroseconds(5);
    digitalWrite(I2C_SCL, HIGH);
    delayMicroseconds(5);
    pulses++;
  }
  // STOP condition: SDA rises while SCL is high.
  digitalWrite(I2C_SDA, LOW);
  pinMode(I2C_SDA, OUTPUT_OPEN_DRAIN);
  delayMicroseconds(5);
  digitalWrite(I2C_SDA, HIGH);
  delayMicroseconds(5);

  Serial.printf("I2C bus at boot: SDA=%d SCL=%d, clock pulses to release=%d, SDA now=%d\n",
                sdaBefore, sclBefore, pulses, digitalRead(I2C_SDA));
}

void printI2cDevices() {
  Serial.print("I2C devices:");
  for (uint8_t addr = 1; addr < 127; addr++) {
    Wire.beginTransmission(addr);
    if (Wire.endTransmission() == 0) {
      Serial.printf(" 0x%02X", addr);
    }
  }
  Serial.println();
}

float readAccelG() {
  sensors_event_t accel, gyro, temp;
  mpu.getEvent(&accel, &gyro, &temp);
  const sensors_vec_t& a = accel.acceleration;
  return sqrtf(a.x * a.x + a.y * a.y + a.z * a.z) / SENSORS_GRAVITY_STANDARD;
}

// The magnitude does not depend on how the board is mounted. Subtracting the at-rest value
// removes gravity and the sensor's static offset, leaving only motion. Keep the board still at boot.
void calibrateVibration() {
  const int samples = 50;
  float sum = 0.0f;
  for (int i = 0; i < samples; i++) {
    sum += readAccelG();
    delay(VIBRATION_SAMPLE_MS);
  }
  restAccelG = sum / samples;
}

void sampleVibration() {
  if (!mpuOk || millis() - lastVibrationSample < VIBRATION_SAMPLE_MS) return;
  lastVibrationSample = millis();
  float deviation = fabsf(readAccelG() - restAccelG);
  if (deviation > peakVibrationG) peakVibrationG = deviation;
}

void updateLed() {
  unsigned long now = millis();
  bool on = false;
  // Different blink rates so "locate" (5 Hz) and "alarm" (1 Hz) can be told apart at a glance.
  if (now - locateStart < locateMs) {
    on = (now / 100) % 2;
  } else if (alarmOn) {
    on = (now / 500) % 2;
  }
  digitalWrite(LED_PIN, on ? LED_ON : LED_OFF);
}

void publishAck(long id, bool ok, const char* detail) {
  JsonDocument ack;
  ack["id"] = id;
  ack["ok"] = ok;
  ack["detail"] = detail;
  char payload[160];
  serializeJson(ack, payload);
  mqtt.publish(topicAck, payload);
  Serial.printf("ack: %s\n", payload);
}

void onCommand(char* topic, byte* payload, unsigned int length) {
  JsonDocument cmd;
  DeserializationError err = deserializeJson(cmd, payload, length);
  if (err) {
    Serial.printf("cmd ignored, invalid JSON: %s\n", err.c_str());
    return;
  }
  // Without an id the gateway cannot match an ack to its request, so there is no one to answer.
  long id = cmd["id"] | -1L;
  if (id < 0) {
    Serial.println("cmd ignored, missing id");
    return;
  }

  const char* action = cmd["action"] | "";
  bool ok = false;
  char detail[64] = "unknown action";

  if (strcmp(action, "locate") == 0) {
    long seconds = cmd["seconds"] | 10L;
    if (seconds >= 1 && seconds <= MAX_LOCATE_S) {
      locateStart = millis();
      locateMs = seconds * 1000UL;
      ok = true;
      snprintf(detail, sizeof(detail), "LED blinking for %ld s", seconds);
    } else {
      snprintf(detail, sizeof(detail), "seconds must be 1..%ld", MAX_LOCATE_S);
    }
  } else if (strcmp(action, "set_interval") == 0) {
    long seconds = cmd["seconds"] | -1L;
    if (seconds >= MIN_INTERVAL_S && seconds <= MAX_INTERVAL_S) {
      publishIntervalMs = seconds * 1000UL;
      ok = true;
      snprintf(detail, sizeof(detail), "telemetry every %ld s", seconds);
    } else {
      snprintf(detail, sizeof(detail), "seconds must be %ld..%ld", MIN_INTERVAL_S, MAX_INTERVAL_S);
    }
  } else if (strcmp(action, "alarm") == 0) {
    if (cmd["on"].is<bool>()) {
      alarmOn = cmd["on"];
      ok = true;
      snprintf(detail, sizeof(detail), "alarm LED %s", alarmOn ? "on" : "off");
    } else {
      snprintf(detail, sizeof(detail), "on must be true or false");
    }
  }

  publishAck(id, ok, detail);
}

void connectMqtt() {
  if (millis() - lastMqttAttempt < MQTT_RETRY_MS) return;
  lastMqttAttempt = millis();
  String clientId = "cucumber-" + WiFi.macAddress();
  Serial.print("MQTT connect... ");
  // Last will: the broker publishes "offline" for us if the board loses power or Wi-Fi.
  if (!mqtt.connect(clientId.c_str(), topicStatus, 1, true, "offline")) {
    Serial.printf("failed, state=%d\n", mqtt.state());
    return;
  }
  Serial.println("ok");
  // Subscribe before announcing "online": the gateway reacts to "online" by sending the alarm
  // state at once, and the broker handles our packets in order, so the command cannot arrive early.
  mqtt.subscribe(topicCmd);
  mqtt.publish(topicStatus, "online", true);
}

void publishTelemetry() {
  JsonDocument doc;
  // serialized(String(v, n)) fixes the number of decimals sent; a raw float prints as 25.3799991.
  sensors_event_t temp, humidity;
  if (htsOk && hts.getEvent(&humidity, &temp) &&
      isfinite(temp.temperature) && isfinite(humidity.relative_humidity)) {
    doc["temperature_c"] = serialized(String(temp.temperature, 2));
    doc["humidity_pct"] = serialized(String(humidity.relative_humidity, 2));
  }
  if (bmpOk) {
    float pressurePa = bmp.readPressure();
    if (isfinite(pressurePa)) {
      doc["pressure_hpa"] = serialized(String(pressurePa / 100.0f, 2));
    }
  }
  if (mpuOk) {
    doc["vibration_g"] = serialized(String(peakVibrationG, 3));
    peakVibrationG = 0.0f;
  }
  doc["interval_s"] = publishIntervalMs / 1000;
  doc["rssi_dbm"] = WiFi.RSSI();

  char payload[256];
  serializeJson(doc, payload);
  bool ok = mqtt.publish(topicTelemetry, payload);
  Serial.printf("publish %s: %s\n", ok ? "ok" : "FAILED", payload);
}

void setup() {
  pinMode(LED_PIN, OUTPUT);
  // pinMode() drives the pin LOW, which would light the LED until loop() takes over after Wi-Fi.
  digitalWrite(LED_PIN, LED_OFF);
  Serial.begin(115200);
  clearI2cBus();
  Wire.begin(I2C_SDA, I2C_SCL);

  snprintf(topicTelemetry, sizeof(topicTelemetry), "cn466/srv/%s/telemetry", DEVICE_ID);
  snprintf(topicCmd, sizeof(topicCmd), "cn466/srv/%s/cmd", DEVICE_ID);
  snprintf(topicAck, sizeof(topicAck), "cn466/srv/%s/ack", DEVICE_ID);
  snprintf(topicStatus, sizeof(topicStatus), "cn466/srv/%s/status", DEVICE_ID);

  printI2cDevices();
  // ESP-IDF 4.4 bug on the ESP32-S2: after 10 NACKs in a row (the scan above gets ~120) or a timeout, the
  // driver resets the I2C block, which switches its clock source from APB (80 MHz) to REF_TICK (1 MHz) but
  // keeps the dividers set for 80 MHz. The bus then runs 80x slower (~1.25 kHz). Re-init restores it.
  Wire.end();
  Wire.begin(I2C_SDA, I2C_SCL);
  // Keep running with whichever sensors respond. A missing sensor shows up as missing fields
  // in telemetry, instead of the whole rack monitor going dark.
  htsOk = hts.begin_I2C();
  bmpOk = bmp.begin(BMP280_ADDRESS_ALT) || bmp.begin(BMP280_ADDRESS);
  mpuOk = mpu.begin(MPU6050_I2CADDR_DEFAULT) || mpu.begin(0x69);
  Serial.printf("HTS221 %s\n", htsOk ? "ok" : "NOT FOUND");
  Serial.printf("BMP280 %s (chip id 0x%02X)\n", bmpOk ? "ok" : "NOT FOUND", bmp.sensorID());
  Serial.printf("MPU6050 %s\n", mpuOk ? "ok" : "NOT FOUND");

  if (mpuOk) {
    // +/-4 g keeps a knock on the rack from clipping and still resolves about 0.01 g.
    // The 44 Hz filter stays below the 50 Hz Nyquist limit of 100 Hz sampling.
    mpu.setAccelerometerRange(MPU6050_RANGE_4_G);
    mpu.setFilterBandwidth(MPU6050_BAND_44_HZ);
    calibrateVibration();
    Serial.printf("MPU6050 at rest: %.3f g\n", restAccelG);
  }

  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  while (WiFi.status() != WL_CONNECTED) {
    delay(500);
    Serial.print(".");
  }
  Serial.print("\nWi-Fi connected, IP: ");
  Serial.println(WiFi.localIP());

  mqtt.setServer(MQTT_HOST, MQTT_PORT);
  mqtt.setCallback(onCommand);
}

void loop() {
  updateLed();
  sampleVibration();

  if (WiFi.status() != WL_CONNECTED) {
    delay(10);
    return;
  }
  // Non-blocking reconnect so the LED and vibration sampling keep running without a broker.
  if (!mqtt.connected()) {
    connectMqtt();
    return;
  }
  mqtt.loop();

  if (millis() - lastPublish >= publishIntervalMs) {
    lastPublish = millis();
    publishTelemetry();
  }
}
