/*
 * JANATICS bearing-cell camera node.
 *
 * Serves the picture the HMI needs:
 *   http://<ip>:81/stream   MJPEG stream (multipart/x-mixed-replace)
 *   http://<ip>:81/capture  one JPEG still
 *
 * At boot it tries four known camera pin maps. The first one that works is
 * used, and the name is printed on the serial port (115200 baud). This lets
 * one sketch run on an ESP32-CAM (AI Thinker), a WROVER-KIT, an ESP-EYE or an
 * M5STACK camera, without a rebuild.
 */
#include "esp_camera.h"
#include <WiFi.h>
#include "esp_http_server.h"

// ---- set these to the machine network ----
const char *WIFI_SSID = "CMF";
const char *WIFI_PASS = "123456789";

// ---- fixed address ----
// The HMI must always find the camera at one address, so no DHCP here.
// 10.123.4.97 is the address this camera first got; the gateway of the CMF
// network is 10.123.4.5. If the address is ever taken by another device,
// change CAM_IP and set the same address in the HMI vision config.
#define USE_STATIC_IP 1
IPAddress CAM_IP(10, 123, 4, 97);
IPAddress CAM_GW(10, 123, 4, 5);
IPAddress CAM_MASK(255, 255, 255, 0);
IPAddress CAM_DNS(10, 123, 4, 5);

// ---- onboard flash LED (AI-Thinker: GPIO4, lit by HIGH) ----
// It is the light for the bearing cell: the ring and the steel balls need it.
#define FLASH_LED 4
static bool LED_ON = true;

// ---- steady picture ----
// The LED light is constant, but auto exposure hunts from frame to frame, so the
// video looks like it flickers. A fixed exposure and a small fixed gain stop
// that; the LED is always on, so the light does not change either.
#define FIXED_EXPOSURE 0
#define EXPOSURE_VALUE 120   // 0..1200, higher is longer
#define GAIN_VALUE 2         // 0..30

// ---- camera pin maps ----
struct PinMap {
  const char *name;
  int pwdn, reset, xclk, siod, sioc, y9, y8, y7, y6, y5, y4, y3, y2,
      vsync, href, pclk, d0, d1, d2, d3, d4, d5, d6, d7, led;
};

// AI Thinker ESP32-CAM
static const PinMap AI_THINKER = {
    "AI_THINKER_ESP32CAM", 32, -1, 0, 26, 27, 35, 34, 39, 36, 21, 19, 18, 5,
    25, 23, 22, 36, 37, 38, 39, 35, 14, 15, 13, 4};

// ESP32-WROVER-KIT camera header
static const PinMap WROVER_KIT = {
    "WROVER_KIT", -1, -1, 21, 26, 27, 35, 34, 39, 36, 19, 18, 5, 25, 23, 22,
    21, 22, 23, 24, 25, 26, 27, 28, -1};

// ESP-EYE (no external pins)
static const PinMap ESP_EYE = {
    "ESP_EYE", -1, -1, 4, 18, 23, 36, 37, 38, 39, 35, 34, 14, 5, 25, 21, 22,
    26, 27, 13, 19, 20, 32, 33, -1};

// M5STACK PSRAM camera
static const PinMap M5STACK = {
    "M5STACK_PSRAM", -1, 15, 27, 25, 23, 19, 36, 18, 5, 0, 26, 17, 35, 22, 21,
    19, 36, 18, 5, 0, 26, 17, 35, 22, -1};

static const PinMap *MODELS[] = {&AI_THINKER, &WROVER_KIT, &ESP_EYE, &M5STACK};
static const char *ACTIVE_MODEL = "none";

static bool cameraUp(const PinMap &m, pixformat_t fmt, bool withGrab) {
  camera_config_t c = {};
  c.ledc_channel = LEDC_CHANNEL_0;
  c.ledc_timer = LEDC_TIMER_0;
  c.pin_d0 = m.y2;
  c.pin_d1 = m.y3;
  c.pin_d2 = m.y4;
  c.pin_d3 = m.y5;
  c.pin_d4 = m.y6;
  c.pin_d5 = m.y7;
  c.pin_d6 = m.y8;
  c.pin_d7 = m.y9;
  c.pin_xclk = m.xclk;
  c.pin_pclk = m.pclk;
  c.pin_vsync = m.vsync;
  c.pin_href = m.href;
  c.pin_sccb_sda = m.siod;
  c.pin_sccb_scl = m.sioc;
  c.pin_pwdn = m.pwdn;
  c.pin_reset = m.reset;
  c.xclk_freq_hz = 20000000;
  c.pixel_format = fmt;
  c.frame_size = FRAMESIZE_VGA;
  c.jpeg_quality = 12;
  c.fb_count = 1;
  c.grab_mode = CAMERA_GRAB_WHEN_EMPTY;
  c.sccb_i2c_port = -1;

  if (esp_camera_init(&c) != ESP_OK) {
    return false;
  }
  if (withGrab) {
    camera_fb_t *fb = esp_camera_fb_get();
    if (!fb) {
      esp_camera_deinit();
      return false;
    }
    esp_camera_fb_return(fb);
  }
  return true;
}

static bool startCamera() {
  // Ask every map first for a real frame, then keep the first that gives one.
  for (const PinMap *m : MODELS) {
    esp_camera_deinit();
    if (!cameraUp(*m, PIXFORMAT_JPEG, true)) {
      Serial.printf("  %-20s init failed\n", m->name);
      continue;
    }
    sensor_t *s = esp_camera_sensor_get();
    if (s == nullptr) {
      Serial.printf("  %-20s no sensor\n", m->name);
      esp_camera_deinit();
      continue;
    }
    ACTIVE_MODEL = m->name;
    Serial.printf("  %-20s OK (sensor id 0x%04x, %s)\n", m->name, s->id.PID,
                  s->id.PID == OV2640_PID ? "OV2640"
                  : s->id.PID == OV3660_PID ? "OV3660"
                  : s->id.PID == OV5640_PID ? "OV5640"
                                            : "unknown");
    // A little less auto exposure, so the bright steel balls keep their shape
    // and do not turn into one white blob under the flash LED.
    s->set_brightness(s, 0);
    s->set_ae_level(s, -1);
    // The balls are small. More edge sharpness keeps them apart from the ring.
    s->set_sharpness(s, 2);
    if (FIXED_EXPOSURE) {
      s->set_exposure_ctrl(s, 0);
      s->set_aec_value(s, EXPOSURE_VALUE);
      s->set_gain_ctrl(s, 0);
      s->set_agc_gain(s, GAIN_VALUE);
    }
    return true;
  }
  return false;
}

// ---- MJPEG stream on :81/stream and still JPEG on :81/capture ----
#define PART_BOUNDARY "123456789000000000000987654321"
static const char *STREAM_CT =
    "multipart/x-mixed-replace;boundary=" PART_BOUNDARY;

static esp_err_t streamHandler(httpd_req_t *req) {
  esp_err_t res = httpd_resp_set_type(req, STREAM_CT);
  if (res != ESP_OK) return res;
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");

  // The part header is about 90 bytes with the 30-character boundary, so a
  // 64-byte buffer cut it short and the stream could not be decoded.
  char head[160];
  while (true) {
    camera_fb_t *fb = esp_camera_fb_get();
    if (!fb) {
      Serial.println("frame grab failed");
      return ESP_FAIL;
    }
    size_t hlen = snprintf(head, sizeof(head),
                           "\r\n--" PART_BOUNDARY "\r\n"
                           "Content-Type: image/jpeg\r\n"
                           "Content-Length: %u\r\n\r\n",
                           (unsigned)fb->len);
    res = httpd_resp_send_chunk(req, head, hlen);
    if (res == ESP_OK) {
      res = httpd_resp_send_chunk(req, (const char *)fb->buf, fb->len);
    }
    esp_camera_fb_return(fb);
    if (res != ESP_OK) break;  // client went away
  }
  return res;
}

static esp_err_t captureHandler(httpd_req_t *req) {
  camera_fb_t *fb = esp_camera_fb_get();
  if (!fb) {
    httpd_resp_send_500(req);
    return ESP_FAIL;
  }
  httpd_resp_set_type(req, "image/jpeg");
  httpd_resp_set_hdr(req, "Content-Disposition", "inline; filename=capture.jpg");
  esp_err_t res = httpd_resp_send(req, (const char *)fb->buf, fb->len);
  esp_camera_fb_return(fb);
  return res;
}

// GET /led?on=1 or /led?on=0 turns the light on or off. No parameter reports it.
static esp_err_t ledHandler(httpd_req_t *req) {
  char query[32];
  if (httpd_req_get_url_query_str(req, query, sizeof(query)) == ESP_OK) {
    char value[8];
    if (httpd_query_key_value(query, "on", value, sizeof(value)) == ESP_OK) {
      LED_ON = (value[0] == '1' || value[0] == 't');
      digitalWrite(FLASH_LED, LED_ON ? HIGH : LOW);
      Serial.printf("light %s\n", LED_ON ? "ON" : "OFF");
    }
  }
  char body[32];
  snprintf(body, sizeof(body), "{\"on\":%d}", LED_ON ? 1 : 0);
  httpd_resp_set_type(req, "application/json");
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
  return httpd_resp_send(req, body, HTTPD_RESP_USE_STRLEN);
}

static void startServer() {
  httpd_config_t cfg = HTTPD_DEFAULT_CONFIG();
  cfg.server_port = 81;
  cfg.ctrl_port = 32768;
  cfg.max_uri_handlers = 8;
  httpd_handle_t server = nullptr;
  esp_err_t started = httpd_start(&server, &cfg);
  if (started != ESP_OK) {
    Serial.printf("server start on :81 failed: %s\n", esp_err_to_name(started));
    return;
  }
  Serial.println("server listening on :81");
  httpd_uri_t streamUri = {.uri = "/stream",
                           .method = HTTP_GET,
                           .handler = streamHandler,
                           .user_ctx = nullptr};
  httpd_uri_t captureUri = {.uri = "/capture",
                            .method = HTTP_GET,
                            .handler = captureHandler,
                            .user_ctx = nullptr};
  httpd_uri_t ledUri = {.uri = "/led",
                        .method = HTTP_GET,
                        .handler = ledHandler,
                        .user_ctx = nullptr};
  Serial.printf("handlers: stream=%s capture=%s led=%s\n",
                esp_err_to_name(httpd_register_uri_handler(server, &streamUri)),
                esp_err_to_name(httpd_register_uri_handler(server, &captureUri)),
                esp_err_to_name(httpd_register_uri_handler(server, &ledUri)));
}

void setup() {
  Serial.begin(115200);
  delay(300);
  Serial.println("\nJANATICS camera node");

  // Light the cell before the first frame, so the ring and the balls are seen.
  pinMode(FLASH_LED, OUTPUT);
  digitalWrite(FLASH_LED, HIGH);

  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  if (USE_STATIC_IP) {
    if (!WiFi.config(CAM_IP, CAM_GW, CAM_MASK, CAM_DNS)) {
      Serial.println("static address rejected, falling back to DHCP");
    }
  }
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  Serial.printf("joining Wi-Fi \"%s\"", WIFI_SSID);
  uint32_t t0 = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - t0 < 30000) {
    delay(500);
    Serial.print(".");
  }
  Serial.println();
  if (WiFi.status() != WL_CONNECTED) {
    Serial.println("Wi-Fi failed. Check the SSID, the password and the 2.4 GHz band.");
    Serial.println("The camera starts anyway so the stream can be tested later.");
  } else {
    Serial.print("IP address: http://");
    Serial.println(WiFi.localIP());
  }

  Serial.println("trying camera pin maps:");
  // The camera pin maps move GPIO4, so light the LED again after the camera up.
  if (startCamera()) {
    pinMode(FLASH_LED, OUTPUT);
    digitalWrite(FLASH_LED, LED_ON ? HIGH : LOW);
    Serial.printf("CAMERA READY  model=%s  light=%d  ip=%s  fixed=%d  stream=http://%s:81/stream\n",
                  ACTIVE_MODEL, LED_ON ? 1 : 0, WiFi.localIP().toString().c_str(),
                  USE_STATIC_IP ? 1 : 0, WiFi.localIP().toString().c_str());
    startServer();
  } else {
    Serial.println("CAMERA INIT FAILED on every pin map.");
    Serial.println("Check the ribbon cable, the 5 V supply and the board type.");
  }
}

void loop() {
  delay(1000);
  static uint32_t last = 0;
  if (millis() - last > 10000) {
    last = millis();
    Serial.printf("alive  wifi=%d  rssi=%d dBm  free_heap=%u\n",
                  (int)WiFi.status(), WiFi.RSSI(), (unsigned)ESP.getFreeHeap());
  }
}
