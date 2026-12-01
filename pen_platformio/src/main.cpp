/*
  PEN - NPCC SMART BOX - final firmware + moody OLED eyes (PlatformIO: src/main.cpp)
  Board: ESP32 Dev Module  |  needs library U8g2
  Hold the TALK button, speak, release. The server answers; the box speaks.
*/
#include <Arduino.h>
#include <WiFi.h>
#include <WiFiMulti.h>
#include <WiFiUdp.h>
#include <WebServer.h>
#include <Preferences.h>
#include <ArduinoOTA.h>
#include <Wire.h>
#include <U8g2lib.h>
#include <ESP_I2S.h>
#include "driver/dac_continuous.h"
#include "esp_timer.h"

// ============ 1. EDIT THESE SETTINGS ============
const char*    WIFI_SSID      = "Student";
const char*    WIFI_PASS      = "";
const char*    SERVER_IP      = "172.17.0.121";   // your laptop's IP (hostname -I)
const uint16_t SERVER_PORT    = 8000;
const int      VOLUME_PERCENT = 80;              // 0..100 speaker volume

// ============ 2. OPTIONAL SETTINGS ============
const int SAMPLE_RATE        = 16000;  // do not change unless you know why
const int MIN_RECORD_MS      = 3;    // ignore taps shorter than this

// ============ 3. PINS (match your wiring table) ============
const int PIN_I2S_BCLK = 32;  // SPH0645 BCLK (SCK)
const int PIN_I2S_WS   = 33;  // SPH0645 LRCLK (WS)
const int PIN_I2S_DIN  = 34;  // SPH0645 DOUT (SD) - GPIO34 is input-only
const int PIN_SPK      = 25;  // to amplifier input (DAC1)
const int PIN_BTN_TALK = 4;
const int PIN_BTN_MODE = 27;
const int PIN_LED_R    = 16;
const int PIN_LED_G    = 17;
const int PIN_LED_B    = 18;

enum Color { C_OFF, C_RED, C_GREEN, C_BLUE, C_YELLOW, C_WHITE };

int      currentMode   = 0;   // 0 = Auto (EN/FR/Kreol), 1 = French, 2 = Kreol
String   serverHost    = SERVER_IP;
int      volumePercent = VOLUME_PERCENT;
I2SClass i2sMic;
WiFiMulti wifiMulti;
Preferences prefs;

// ================================================================ OLED EYES (PEN)
// Runs on its OWN task (core 0) so it never disturbs recording / playback.
// Everything the rest of the program has to do is: set eyeState (and maybe eyeShake()).
U8G2_SSD1306_128X64_NONAME_F_HW_I2C oled(U8G2_R0, U8X8_PIN_NONE);

enum EyeState { ES_IDLE = 0, ES_LISTEN = 1, ES_THINK = 2, ES_SPEAK = 3, ES_ERROR = 4, ES_BOOT = 5 };
enum Mood {
  M_NORMAL, M_HAPPY, M_SAD, M_ANGRY, M_SURPRISED,
  M_WINK, M_SLEEPY, M_LOVE, M_CONFUSED, M_THINKING
};

volatile int      eyeState   = ES_BOOT;
volatile uint32_t shakeUntil = 0;
volatile int      shakeAmp   = 0;

// Make both eyes shake for 'ms' milliseconds, 'amp' pixels (1 = tremble, 4 = furious)
void eyeShake(uint32_t ms, int amp) { shakeAmp = amp; shakeUntil = millis() + ms; }

static inline int cl0(int v) { return v < 0 ? 0 : v; }   // U8g2 coordinates are unsigned
static inline float clampf(float v, float lo, float hi) { return v < lo ? lo : (v > hi ? hi : v); }

struct EyePose {
  float w[2], h[2];    // per-eye sclera size (allows confused mismatched eyes)
  float gx, gy;        // pupil gaze offset inside the eye
  float ox, oy;        // subtle whole-eye socket shift
  float pupilR;        // pupil radius (dilation)
  float lid[2];        // upper lid coverage (0..1)
  float slant[2];      // >0 angry (inner lower), <0 sad/tired (outer lower), pixels
  float lift[2];       // lower lid raise (happy squint / smile), pixels
};
static EyePose cur = {{38, 38}, {6, 6}, 0, 0, 0, 0, 9, {0.65f, 0.65f}, {-4, -4}, {0, 0}};
static EyePose tgt = cur;

static void applyMood(EyePose& t, int m, int dir) {
  t.w[0] = t.w[1] = 38; t.h[0] = t.h[1] = 42;
  t.gx = 0; t.gy = 0; t.ox = 0; t.oy = 0; t.pupilR = 9.5f;
  for (int i = 0; i < 2; i++) { t.lid[i] = 0.04f; t.slant[i] = 0; t.lift[i] = 0; }
  switch (m) {
    case M_HAPPY:
      t.h[0] = t.h[1] = 40; t.pupilR = 11.0f;
      t.lift[0] = t.lift[1] = 15;
      break;
    case M_SAD:
      t.h[0] = t.h[1] = 38; t.oy = 3; t.gy = 3; t.pupilR = 8.5f;
      t.lid[0] = t.lid[1] = 0.24f; t.slant[0] = t.slant[1] = -12;
      break;
    case M_ANGRY:
      t.h[0] = t.h[1] = 38; t.pupilR = 7.0f;
      t.lid[0] = t.lid[1] = 0.14f; t.slant[0] = t.slant[1] = 16;
      break;
    case M_SURPRISED:
      t.w[0] = t.w[1] = 42; t.h[0] = t.h[1] = 46; t.oy = -1; t.pupilR = 11.5f;
      t.lid[0] = t.lid[1] = 0.0f;
      break;
    case M_WINK:
      t.lid[0] = 0.04f;
      t.lid[1] = 0.85f; t.lift[1] = 10;
      break;
    case M_SLEEPY:
      t.h[0] = t.h[1] = 36; t.oy = 2; t.pupilR = 8.0f;
      t.lid[0] = t.lid[1] = 0.50f;
      break;
    case M_CONFUSED:
      t.w[0] = 32; t.h[0] = 34;
      t.w[1] = 42; t.h[1] = 44;
      t.lid[0] = 0.14f; t.lid[1] = 0.0f;
      break;
    case M_THINKING:
      t.h[0] = t.h[1] = 40; t.gx = 6.5f * dir; t.gy = -5.0f; t.ox = 2.5f * dir;
      t.lid[0] = 0.18f; t.slant[0] = 13;
      t.lid[1] = 0.02f; t.slant[1] = -3;
      break;
    default: break;
  }
}

// Draw filled rounded-oval eye (sclera + pupil + catchlights + organic lids + brow/lash)
static void drawStyledEye(int idx, int cx, int cy, int w, int h, float gx, float gy,
                          float pupilR, float lid, float slant, float lift, float blink) {
  int x0 = cx - w / 2, y0 = cy - h / 2;
  int r = (w < h ? w : h) / 2 - 2;
  if (r > 15) r = 15;

  // 1. Sclera (filled rounded oval)
  oled.setDrawColor(1);
  if (r >= 2 && w > 2 * r + 2 && h > 2 * r + 2) oled.drawRBox(cl0(x0), cl0(y0), w, h, r);
  else oled.drawBox(cl0(x0), cl0(y0), w, h);

  // 2. Pupil + glossy catchlights
  int pr = (int)(pupilR + 0.5f);
  if (pr < 4) pr = 4;
  int maxGx = w / 2 - pr - 2; if (maxGx < 0) maxGx = 0;
  int maxGy = h / 2 - pr - 2; if (maxGy < 0) maxGy = 0;
  int px = cx + (int)clampf(gx, -maxGx, maxGx);
  int py = cy + (int)clampf(gy, -maxGy, maxGy);

  oled.setDrawColor(0);
  oled.drawDisc(cl0(px), cl0(py), pr);

  oled.setDrawColor(1);
  int hlOff = pr >= 9 ? 3 : 2;
  int hlR   = pr >= 9 ? 2 : 1;
  oled.drawDisc(cl0(px - hlOff), cl0(py - hlOff), hlR);
  if (pr >= 7) oled.drawPixel(cl0(px + hlOff - 1), cl0(py + hlOff - 1));

  // 3. Upper & lower eyelids (blink closes top-down + slight bottom rise)
  oled.setDrawColor(0);
  float effLid = lid + blink * (0.84f - lid * 0.6f);
  if (effLid > 0.92f) effLid = 0.92f;
  int lidH = (int)(h * effLid);
  if (lidH > 1) oled.drawBox(cl0(x0 - 2), cl0(y0 - 2), w + 4, lidH + 2);

  int s = (int)slant;
  int syBase = y0 + (lidH > 4 ? lidH / 2 : 0);
  if (s > 0) {
    if (idx == 0) oled.drawTriangle(cl0(x0 - 2), cl0(y0 - 2), x0 + w + 2, cl0(y0 - 2), x0 + w + 2, cl0(syBase + s));
    else          oled.drawTriangle(cl0(x0 - 2), cl0(y0 - 2), x0 + w + 2, cl0(y0 - 2), cl0(x0 - 2), cl0(syBase + s));
  } else if (s < 0) {
    int t = -s;
    if (idx == 0) oled.drawTriangle(cl0(x0 - 2), cl0(y0 - 2), x0 + w + 2, cl0(y0 - 2), cl0(x0 - 2), cl0(syBase + t));
    else          oled.drawTriangle(cl0(x0 - 2), cl0(y0 - 2), x0 + w + 2, cl0(y0 - 2), x0 + w + 2, cl0(syBase + t));
  }

  float effLift = lift + blink * (h * 0.16f);
  if (effLift > 1.5f) {
    int ry = (int)(h * 0.72f);
    oled.drawFilledEllipse(cl0(cx), cl0(y0 + h - (int)effLift + ry), w / 2 + 6, ry);
  }

  // 4. Lash line on blink/wink, or crisp angry/suspicious brow
  oled.setDrawColor(1);
  if (effLid > 0.78f) {
    int lashY = y0 + (int)(h * 0.76f);
    oled.drawLine(cl0(x0 + 3), cl0(lashY), cl0(x0 + w - 4), cl0(lashY));
    oled.drawLine(cl0(x0 + 5), cl0(lashY + 1), cl0(x0 + w - 6), cl0(lashY + 1));
  } else if (s >= 10) {
    int browY0 = cl0(y0 - 3);
    int browY1 = cl0(y0 + (s / 2) - 2);
    if (idx == 0) {
      oled.drawLine(cl0(x0 + 2), browY0, cl0(x0 + w - 2), browY1);
      oled.drawLine(cl0(x0 + 2), browY0 + 1, cl0(x0 + w - 2), browY1 + 1);
    } else {
      oled.drawLine(cl0(x0 + 2), browY1, cl0(x0 + w - 2), browY0);
      oled.drawLine(cl0(x0 + 2), browY1 + 1, cl0(x0 + w - 2), browY0 + 1);
    }
  }
}

void eyesTask(void* arg) {
  const int LX = 36, RX = 92, CY = 33;
  int      lastState = -1, mood = M_NORMAL, moodDir = 1;
  uint32_t stateSince = 0, nextMood = 0, nextGlance = 0, nextSaccade = 0;
  uint32_t nextBlink = 1800, blinkStart = 0, blinkDur = 0;
  uint32_t nextBounce = 0, nextThinkLook = 0;
  float    glX = 0, glY = 0, sacX = 0, sacY = 0, bounceH = 0, thinkDir = 1;

  for (;;) {
    uint32_t now = millis();
    int st = eyeState;
    if (st != lastState) {
      lastState = st; stateSince = now; nextMood = 0; nextGlance = 0;
      glX = glY = sacX = sacY = 0; bounceH = 0;
    }

    // ---------- 1. select emo-bot expression & smooth target ----------
    switch (st) {
      case ES_IDLE:
        if (now >= nextMood) {
          int r = random(100);
          mood = r < 30 ? M_NORMAL : r < 46 ? M_HAPPY : r < 58 ? M_WINK
               : r < 68 ? M_SLEEPY : r < 78 ? M_CONFUSED : r < 86 ? M_LOVE
               : r < 93 ? M_SURPRISED : M_SAD;
          moodDir = random(2) ? 1 : -1;
          nextMood = now + random(3500, 7500);
          if (mood == M_SURPRISED) eyeShake(200, 1);
        }
        if (now >= nextGlance) {
          glX = random(-8, 9); glY = random(-4, 5);
          nextGlance = now + random(1300, 3400);
        }
        if (now >= nextSaccade) {
          sacX = random(-2, 3); sacY = random(-1, 2);
          nextSaccade = now + random(350, 900);
        }
        applyMood(tgt, mood, moodDir);
        tgt.gx += glX + sacX; tgt.gy += glY + sacY;
        tgt.ox += glX * 0.25f; tgt.oy += glY * 0.20f + 0.8f * sinf(now / 1300.0f);
        break;

      case ES_LISTEN:
        mood = M_SURPRISED;
        applyMood(tgt, M_SURPRISED, 1);
        if (now >= nextSaccade) { sacX = random(-1, 2); sacY = random(-1, 2); nextSaccade = now + random(400, 800); }
        tgt.gx = sacX; tgt.gy = sacY;
        break;

      case ES_THINK:
        mood = M_THINKING;
        if (now >= nextThinkLook) { thinkDir = -thinkDir; nextThinkLook = now + 750; }
        applyMood(tgt, M_THINKING, (int)thinkDir);
        break;

      case ES_SPEAK:
        mood = M_HAPPY;
        applyMood(tgt, M_HAPPY, 1);
        if (now >= nextBounce) { bounceH = random(0, 4) * 2.5f; nextBounce = now + 125; }
        tgt.h[0] = tgt.h[1] = 36 + bounceH;
        tgt.gx = 4.0f * sinf(now / 380.0f);
        tgt.ox = 2.0f * sinf(now / 400.0f);
        break;

      case ES_ERROR:
        mood = M_ANGRY;
        applyMood(tgt, M_ANGRY, 1);
        break;

      default: // ES_BOOT
        if (now - stateSince < 1400) {
          mood = M_SLEEPY;
          applyMood(tgt, M_SLEEPY, 1);
        } else {
          mood = M_NORMAL;
          applyMood(tgt, M_NORMAL, 1);
          if (now - stateSince < 1700) eyeShake(250, 1);
        }
        break;
    }
    tgt.ox = clampf(tgt.ox, -6, 6);
    tgt.oy = clampf(tgt.oy, -5, 5);
    tgt.gx = clampf(tgt.gx, -10, 10);
    tgt.gy = clampf(tgt.gy, -6, 6);

    // ---------- 2. blinking ----------
    bool canBlink = (st == ES_IDLE || st == ES_SPEAK || st == ES_THINK || st == ES_BOOT) && mood != M_LOVE;
    if (canBlink && now >= nextBlink) {
      blinkStart = now;
      blinkDur = (mood == M_SLEEPY || mood == M_SAD) ? 300 : 165;
      nextBlink = now + (random(5) == 0 ? 360 : random(2400, 5200));
    }
    float blink = 0;
    if (now < blinkStart + blinkDur) {
      float ph = (float)(now - blinkStart) / blinkDur;
      blink = ph < 0.35f ? (ph / 0.35f) : (1.0f - (ph - 0.35f) / 0.65f);
    }

    // ---------- 3. smooth glide ----------
    const float kShape = 0.24f, kGaze = 0.44f;
    cur.ox += (tgt.ox - cur.ox) * kShape; cur.oy += (tgt.oy - cur.oy) * kShape;
    cur.gx += (tgt.gx - cur.gx) * kGaze;  cur.gy += (tgt.gy - cur.gy) * kGaze;
    cur.pupilR += (tgt.pupilR - cur.pupilR) * kShape;
    for (int i = 0; i < 2; i++) {
      cur.w[i]     += (tgt.w[i]     - cur.w[i])     * kShape;
      cur.h[i]     += (tgt.h[i]     - cur.h[i])     * kShape;
      cur.lid[i]   += (tgt.lid[i]   - cur.lid[i])   * kShape;
      cur.slant[i] += (tgt.slant[i] - cur.slant[i]) * kShape;
      cur.lift[i]  += (tgt.lift[i]  - cur.lift[i])  * kShape;
    }

    // ---------- 4. shaking ----------
    int amp = (now < shakeUntil) ? shakeAmp : 0;
    if (st == ES_ERROR) amp = 3;
    if (st == ES_THINK && amp < 1) amp = 1;
    int sx = 0, sy = 0;
    if (amp > 0) { sx = random(-amp, amp + 1); sy = random(-(amp / 2), amp / 2 + 1); }

    // ---------- 5. draw ----------
    int ox = (int)cur.ox + sx, oy = (int)cur.oy + sy;
    oled.clearBuffer();
    if (mood == M_LOVE) {
      int pulse = (int)(2.0f * sinf(now / 180.0f));
      for (int i = 0; i < 2; i++) {
        int cx = (i == 0 ? LX : RX) + ox;
        int cy = CY + oy + pulse;
        oled.setDrawColor(1);
        oled.drawDisc(cl0(cx - 7), cl0(cy - 5), 8);
        oled.drawDisc(cl0(cx + 7), cl0(cy - 5), 8);
        oled.drawTriangle(cl0(cx - 15), cl0(cy - 2), cl0(cx + 15), cl0(cy - 2), cl0(cx), cl0(cy + 14));
      }
    } else {
      drawStyledEye(0, LX + ox, CY + oy, (int)cur.w[0], (int)cur.h[0], cur.gx, cur.gy,
                    cur.pupilR, cur.lid[0], cur.slant[0], cur.lift[0], blink);
      drawStyledEye(1, RX + ox, CY + oy, (int)cur.w[1], (int)cur.h[1], cur.gx, cur.gy,
                    cur.pupilR, cur.lid[1], cur.slant[1], cur.lift[1], blink);

      // emo-bot accents (cheeks, tear, z z z, ?, . . ., surprised brows)
      oled.setDrawColor(1);
      if (mood == M_HAPPY) {
        oled.drawDisc(cl0(LX + ox + 16), cl0(CY + oy + 16), 2);
        oled.drawDisc(cl0(RX + ox + 16), cl0(CY + oy + 16), 2);
      } else if (mood == M_SAD) {
        oled.drawDisc(cl0(RX + ox + 14), cl0(CY + oy + 20), 2);
      } else if (mood == M_SURPRISED) {
        oled.drawHLine(cl0(LX + ox - 14), cl0(CY + oy - 27), 28);
        oled.drawHLine(cl0(RX + ox - 14), cl0(CY + oy - 27), 28);
      } else if (mood == M_SLEEPY) {
        oled.setFont(u8g2_font_6x10_tf);
        oled.drawStr(50, 63, "z z z");
      } else if (mood == M_CONFUSED) {
        oled.setFont(u8g2_font_10x20_tf);
        oled.drawStr(59, 63, "?");
      } else if (mood == M_THINKING) {
        oled.setFont(u8g2_font_6x10_tf);
        oled.drawStr(50, 63, ". . .");
      }
    }
    oled.sendBuffer();
    vTaskDelay(pdMS_TO_TICKS(25));
  }
}

// ---------------------------------------------------------------- LED helpers
void ledRaw(Color c) {                       // drives the LED pins only (red disabled; green+blue when talking)
  digitalWrite(PIN_LED_R, LOW);
  digitalWrite(PIN_LED_G, (c == C_GREEN || c == C_BLUE || c == C_WHITE));
  digitalWrite(PIN_LED_B, (c == C_BLUE || c == C_WHITE));
}

void setLed(Color c) {                       // LED + matching eye expression
  ledRaw(c);
  switch (c) {
    case C_BLUE:   eyeState = ES_LISTEN; break;
    case C_YELLOW: eyeState = ES_THINK;  break;
    case C_GREEN:  eyeState = ES_SPEAK;  break;
    case C_RED:    eyeState = ES_ERROR;  break;
    case C_WHITE:  eyeState = ES_BOOT;   break;
    default:       eyeState = ES_IDLE;   break;
  }
}

void blinkLed(Color c, int times, int ms) {  // status blinks: eyes show the mood for the whole sequence
  setLed(c);
  for (int i = 0; i < times; i++) {
    ledRaw(c); delay(ms);
    ledRaw(C_OFF); delay(ms);
  }
  setLed(C_OFF);
}

// ---------------------------------------------------------------- speaker DMA / anti-pop helpers
static dac_continuous_handle_t dacHandle = nullptr;

void speakerWake() {
  if (!dacHandle) {
    dac_continuous_config_t cfg = {
      .chan_mask = DAC_CHANNEL_MASK_CH0,   // GPIO 25 = DAC channel 0
      .desc_num  = 6,
      .buf_size  = 1024,
      .freq_hz   = (uint32_t)SAMPLE_RATE,
      .offset    = 0,
      .clk_src   = DAC_DIGI_CLK_SRC_APLL,  // APLL supports 16 kHz cleanly
      .chan_mode = DAC_CHANNEL_MODE_SIMUL,
    };
    if (dac_continuous_new_channels(&cfg, &dacHandle) == ESP_OK) {
      dac_continuous_enable(dacHandle);
    }
  }
  if (dacHandle) {
    uint8_t ramp[32];
    for (int i = 0; i < 32; i++) ramp[i] = (uint8_t)((i + 1) * 4);  // 4..128
    size_t w = 0;
    dac_continuous_write(dacHandle, ramp, sizeof(ramp), &w, 500);
  }
}

void speakerMute(bool ramp = true) {
  if (dacHandle) {
    if (ramp) {
      uint8_t rbuf[32];
      for (int i = 0; i < 32; i++) rbuf[i] = (uint8_t)(124 - i * 4);  // 124..0
      size_t w = 0;
      dac_continuous_write(dacHandle, rbuf, sizeof(rbuf), &w, 500);
      delay(80);                                                      // let DMA flush tail
    }
    dac_continuous_disable(dacHandle);
    dac_continuous_del_channels(dacHandle);
    dacHandle = nullptr;
  }
  dacDisable(PIN_SPK);
  pinMode(PIN_SPK, INPUT);                  // high-Z: isolate D25 from L-in so the amp's GND resistor keeps it silent
}

// ---------------------------------------------------------------- setup helpers
void startWifiPortal() {
  Serial.println("\nStarting WiFi setup AP: SmartBox-Setup (http://192.168.4.1)");
  eyeState = ES_THINK;
  WiFi.mode(WIFI_AP);
  WiFi.softAP("SmartBox-Setup");
  WebServer portal(80);
  bool saved = false;

  portal.on("/", HTTP_GET, [&]() {
    portal.send(200, "text/html",
      "<html><body style='font-family:sans-serif;max-width:360px;margin:40px auto'>"
      "<h2>SmartBox WiFi Setup</h2>"
      "<form method='POST' action='/save'>"
      "SSID:<br><input name='s' style='width:100%;padding:8px'><br><br>"
      "Password:<br><input name='p' type='password' style='width:100%;padding:8px'><br><br>"
      "<button style='padding:10px 20px'>Save & Reboot</button>"
      "</form></body></html>");
  });
  portal.on("/save", HTTP_POST, [&]() {
    String s = portal.arg("s"), p = portal.arg("p");
    s.trim();
    if (s.length() > 0) {
      prefs.begin("smartbox", false);
      prefs.putString("ssid", s);
      prefs.putString("pass", p);
      prefs.end();
      portal.send(200, "text/html", "<h3>Saved! Rebooting...</h3>");
      saved = true;
    } else {
      portal.send(400, "text/plain", "SSID required");
    }
  });
  portal.begin();
  unsigned long t0 = millis();
  while (!saved && millis() - t0 < 180000) {
    portal.handleClient();
    delay(5);
  }
  delay(500);
  ESP.restart();
}

void connectWifi() {
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);                 // lower latency

  prefs.begin("smartbox", true);
  String savedSsid = prefs.getString("ssid", "");
  String savedPass = prefs.getString("pass", "");
  String savedSrv  = prefs.getString("srv", "");
  prefs.end();
  if (savedSrv.length() > 0) serverHost = savedSrv;

  if (savedSsid.length() > 0) wifiMulti.addAP(savedSsid.c_str(), savedPass.c_str());
  if (strlen(WIFI_SSID) > 0)  wifiMulti.addAP(WIFI_SSID, WIFI_PASS);
  wifiMulti.addAP("Edith", "12345678");

  Serial.print("Connecting to WiFi ");
  eyeState = ES_THINK;                  // "hmm..." while searching for Wi-Fi
  unsigned long t0 = millis();
  while (wifiMulti.run() != WL_CONNECTED) {
    ledRaw(C_RED); delay(250);
    ledRaw(C_OFF); delay(250);
    Serial.print(".");
    if (millis() - t0 > 20000) {
      startWifiPortal();
      return;
    }
  }
  Serial.printf("\nConnected to '%s'. Box IP: %s\n",
                WiFi.SSID().c_str(), WiFi.localIP().toString().c_str());
  eyeState = ES_IDLE;
}

bool checkServerHost(const char* host, int timeoutMs = 1500) {
  WiFiClient client;
  if (!client.connect(host, SERVER_PORT, timeoutMs)) return false;
  client.printf("GET /health HTTP/1.1\r\nHost: %s\r\nConnection: close\r\n\r\n", host);
  unsigned long t0 = millis();
  while (!client.available() && millis() - t0 < (unsigned long)timeoutMs) delay(5);
  String line = client.readStringUntil('\n');
  client.stop();
  return line.indexOf(" 200 ") > 0;
}

bool checkServer() {
  if (checkServerHost(serverHost.c_str(), 1500)) return true;

  // Auto-discover laptop server via UDP broadcast on port 8001
  WiFiUDP udp;
  udp.begin(0);
  IPAddress bcast = WiFi.localIP();
  bcast[3] = 255;
  for (int attempt = 0; attempt < 3; attempt++) {
    udp.beginPacket(bcast, 8001);
    udp.print("SMARTBOX_DISCOVER");
    udp.endPacket();
    udp.beginPacket(IPAddress(255, 255, 255, 255), 8001);
    udp.print("SMARTBOX_DISCOVER");
    udp.endPacket();

    unsigned long t0 = millis();
    while (millis() - t0 < 600) {
      int pkt = udp.parsePacket();
      if (pkt > 0) {
        String msg = udp.readString();
        msg.trim();
        if (msg == "SMARTBOX_HERE") {
          String found = udp.remoteIP().toString();
          if (checkServerHost(found.c_str(), 1500)) {
            serverHost = found;
            prefs.begin("smartbox", false);
            prefs.putString("srv", serverHost);
            prefs.end();
            Serial.printf("Auto-discovered server at %s\n", serverHost.c_str());
            udp.stop();
            return true;
          }
        }
      }
      delay(10);
    }
  }
  udp.stop();
  return false;
}

// ---------------------------------------------------------------- recording + streaming (SPH0645 I2S)
bool initMic() {
  i2sMic.end();
  i2sMic.setPins(PIN_I2S_BCLK, PIN_I2S_WS, -1, PIN_I2S_DIN);
  if (!i2sMic.begin(I2S_MODE_STD, SAMPLE_RATE, I2S_DATA_BIT_WIDTH_32BIT, I2S_SLOT_MODE_MONO, I2S_STD_SLOT_LEFT)) {
    Serial.println("I2S mic init failed!");
    return false;
  }
  return true;
}

static bool writeChunk(WiFiClient& client, const uint8_t* data, size_t len) {
  if (len == 0) return true;
  char hdr[16];
  int hlen = snprintf(hdr, sizeof(hdr), "%x\r\n", (unsigned)len);
  if (client.write((const uint8_t*)hdr, hlen) != (size_t)hlen) return false;
  size_t sent = 0;
  while (sent < len) {
    size_t w = client.write(data + sent, len - sent);
    if (w == 0) {
      if (!client.connected()) return false;
      delay(1);
    } else {
      sent += w;
    }
  }
  return client.write((const uint8_t*)"\r\n", 2) == 2;
}

static void playSamples(uint8_t* buf, int n) {
  for (int i = 0; i < n; i++) {
    int v = 128 + ((int)buf[i] - 128) * volumePercent / 100;
    if (v < 0) v = 0; else if (v > 255) v = 255;
    buf[i] = (uint8_t)v;
  }
  if (dacHandle) {
    size_t w = 0;
    dac_continuous_write(dacHandle, buf, (size_t)n, &w, 2000);
  }
}

static bool readLineTimeout(WiFiClient& client, String& out, unsigned long timeoutMs) {
  out = "";
  unsigned long t0 = millis();
  while (millis() - t0 < timeoutMs) {
    if (client.available()) {
      char c = (char)client.read();
      if (c == '\n') { out.trim(); return true; }
      if (c != '\r') out += c;
      t0 = millis();
    } else if (!client.connected()) {
      return out.length() > 0;
    } else {
      delay(1);
    }
  }
  return false;
}

bool recordAndTalk() {
  if (!initMic()) return false;

  WiFiClient client;
  client.setNoDelay(true);
  if (!client.connect(serverHost.c_str(), SERVER_PORT, 3000)) {
    if (!checkServer() || !client.connect(serverHost.c_str(), SERVER_PORT, 3000)) {
      i2sMic.end();
      Serial.println("Cannot reach the server (check IP, Wi-Fi, firewall)");
      return false;
    }
  }

  client.printf("POST /talk HTTP/1.1\r\nHost: %s:%u\r\n"
                "Content-Type: application/octet-stream\r\n"
                "Transfer-Encoding: chunked\r\n"
                "X-Sample-Rate: %d\r\nX-Mode: %d\r\n"
                "Connection: close\r\n\r\n",
                serverHost.c_str(), (unsigned)SERVER_PORT, SAMPLE_RATE, currentMode);

  // Discard ~60 ms of initial SPH0645 startup/DC-settle samples
  int32_t rawBuf[256];
  int16_t pcmBuf[256];
  for (int i = 0; i < 4; i++) i2sMic.readBytes((char*)rawBuf, sizeof(rawBuf));

  float prevX = 0.0f, prevY = 0.0f;
  size_t totalSamples = 0;
  bool streamOk = true;
  unsigned long highSince = 0;
  for (;;) {
    if (digitalRead(PIN_BTN_TALK) == LOW) {
      highSince = 0;
    } else {
      if (highSince == 0) highSince = millis();
      else if (millis() - highSince >= 50) break;        // require 50 ms continuous release (debounce)
    }
    size_t got = i2sMic.readBytes((char*)rawBuf, sizeof(rawBuf));
    size_t count = got / sizeof(int32_t);
    if (count == 0) { delay(1); continue; }
    for (size_t i = 0; i < count; i++) {
      float x = (float)(rawBuf[i] >> 14);
      float y = x - prevX + 0.995f * prevY;
      prevX = x;
      prevY = y;
      int32_t s = (int32_t)(y * 2.0f);
      if (s > 32767) s = 32767;
      else if (s < -32768) s = -32768;
      pcmBuf[i] = (int16_t)s;
    }
    if (!writeChunk(client, (const uint8_t*)pcmBuf, count * sizeof(int16_t))) {
      streamOk = false;
      break;
    }
    totalSamples += count;
  }
  i2sMic.end();
  unsigned long tRelease = millis();
  Serial.printf("Recorded %.1f seconds (%u bytes)\n",
                (float)totalSamples / SAMPLE_RATE, (unsigned)(totalSamples * sizeof(int16_t)));

  if (!streamOk) {
    client.stop();
    Serial.println("Upload stream failed");
    return false;
  }
  if (totalSamples < (size_t)SAMPLE_RATE * MIN_RECORD_MS / 1000) {
    client.stop();
    Serial.println("Too short - hold the button while you speak");
    setLed(C_OFF);
    return true;
  }

  client.print("0\r\n\r\n");
  setLed(C_YELLOW);

  // ---- wait for server response headers ----
  unsigned long t0 = millis();
  while (!client.available() && millis() - t0 < 90000) {
    if (!client.connected()) break;
    delay(5);
  }
  if (!client.available()) {
    Serial.println("No answer from server (timeout)");
    client.stop();
    return false;
  }

  String status = client.readStringUntil('\n');
  bool ok = status.indexOf(" 200 ") > 0;
  long contentLength = -1;
  bool isChunked = false;
  while (client.connected() || client.available()) {
    String line = client.readStringUntil('\n');
    line.trim();
    if (line.length() == 0) break;
    line.toLowerCase();
    if (line.startsWith("content-length:")) contentLength = line.substring(15).toInt();
    if (line.startsWith("transfer-encoding:") && line.indexOf("chunked") >= 0) isChunked = true;
    if (line.startsWith("x-volume:")) {
      int xv = line.substring(9).toInt();
      if (xv >= 0 && xv <= 100) volumePercent = xv;
    }
  }
  if (!ok) {
    Serial.printf("Server error: %s\n", status.c_str());
    Serial.println(client.readString().substring(0, 200));
    client.stop();
    return false;
  }

  // ---- wait briefly for first 1 KB (64 ms) of audio ----
  unsigned long tw = millis();
  while (client.available() < 1024 && client.connected() && millis() - tw < 15000) delay(2);

  Serial.printf("Reply starts %lu ms after you released the button\n", millis() - tRelease);
  setLed(C_GREEN);
  speakerWake();

  static uint8_t pbuf[2048];
  long played = 0;
  unsigned long lastData = millis();

  if (isChunked) {
    String lenLine;
    while (readLineTimeout(client, lenLine, 15000)) {
      if (lenLine.length() == 0) continue;
      int semi = lenLine.indexOf(';');
      if (semi >= 0) lenLine = lenLine.substring(0, semi);
      long chunkLen = strtol(lenLine.c_str(), nullptr, 16);
      if (chunkLen <= 0) break;
      long rem = chunkLen;
      while (rem > 0) {
        int avail = client.available();
        if (avail <= 0) {
          if (!client.connected() || millis() - lastData > 8000) break;
          delay(1);
          continue;
        }
        int want = rem > (long)sizeof(pbuf) ? (int)sizeof(pbuf) : (int)rem;
        if (avail < want) want = avail;
        int n = client.read(pbuf, want);
        if (n <= 0) continue;
        lastData = millis();
        playSamples(pbuf, n);
        rem -= n;
        played += n;
      }
      // consume trailing \r\n after chunk
      unsigned long tc = millis();
      while (client.available() < 2 && client.connected() && millis() - tc < 1000) delay(1);
      for (int k = 0; k < 2 && client.available(); k++) client.read();
    }
  } else {
    while ((contentLength < 0 || played < contentLength) &&
           (client.connected() || client.available())) {
      int avail = client.available();
      if (avail <= 0) {
        if (millis() - lastData > 4000) break;
        delay(1);
        continue;
      }
      int n = client.read(pbuf, avail > (int)sizeof(pbuf) ? (int)sizeof(pbuf) : avail);
      if (n <= 0) continue;
      lastData = millis();
      playSamples(pbuf, n);
      played += n;
    }
  }

  speakerMute(true);
  client.stop();
  Serial.printf("Played %ld bytes\n", played);
  return true;
}

// ---------------------------------------------------------------- mode button
void handleModeButton() {
  if (digitalRead(PIN_BTN_MODE) == LOW) {
    delay(30);
    if (digitalRead(PIN_BTN_MODE) == LOW) {
      currentMode = (currentMode + 1) % 3;
      const char* names[] = {"English", "French", "Kreol mix"};
      Serial.printf("Mode: %s\n", names[currentMode]);
      eyeShake(400, 3);                                 // startled by the button
      blinkLed(C_GREEN, currentMode + 1, 200);          // 1, 2 or 3 green blinks
      while (digitalRead(PIN_BTN_MODE) == LOW) delay(10);
    }
  }
}

// ---------------------------------------------------------------- Arduino entry points
void setup() {
  Serial.begin(115200);
  delay(500);
  pinMode(PIN_LED_R, OUTPUT);
  pinMode(PIN_LED_G, OUTPUT);
  pinMode(PIN_LED_B, OUTPUT);
  pinMode(PIN_BTN_TALK, INPUT_PULLUP);
  pinMode(PIN_BTN_MODE, INPUT_PULLUP);
  speakerMute(false);

  Wire.begin(21, 22);
  Wire.setClock(400000);
  oled.begin();
  xTaskCreatePinnedToCore(eyesTask, "eyes", 6144, NULL, 1, NULL, 0);
  setLed(C_WHITE);                       // eyes wake up

  connectWifi();
  ArduinoOTA.setHostname("smartbox-esp32");
  ArduinoOTA.onStart([]() {
    eyeState = ES_LISTEN;
    speakerMute(false);
  });
  ArduinoOTA.begin();
  Serial.println("OTA ready: smartbox-esp32.local");

  if (checkServer()) {
    Serial.printf("Server found at %s. READY!\n", serverHost.c_str());
    blinkLed(C_GREEN, 2, 200);
  } else {
    Serial.println("Server NOT reachable. Is it running? Is SERVER_IP correct?");
    blinkLed(C_RED, 3, 200);
  }
  Serial.printf("Free memory: %u bytes\n", (unsigned)ESP.getFreeHeap());
  setLed(C_OFF);
}

void loop() {
  if (WiFi.status() != WL_CONNECTED) connectWifi();
  ArduinoOTA.handle();
  handleModeButton();

  if (digitalRead(PIN_BTN_TALK) == LOW) {
    delay(30);
    if (digitalRead(PIN_BTN_TALK) != LOW) return;       // it was just a bounce
    Serial.println("Recording & streaming...");
    setLed(C_BLUE);
    bool ok = recordAndTalk();
    if (!ok) blinkLed(C_RED, 3, 250);
    setLed(C_OFF);
    while (digitalRead(PIN_BTN_TALK) == LOW) delay(10);  // wait for button release
  }
}
