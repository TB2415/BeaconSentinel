// BeaconSentinel receiver for ESP32 boards.
//
// Listens for Find Hub tags over Bluetooth and sends what it hears to the main
// station over Wi-Fi, exactly as a receiver PC does (findmy_station/receiver.py).
// The board holds no tag keys.  Set it up over USB: open a serial monitor and
// press Enter.  Nothing secret is in this source; the Wi-Fi password and the
// receiver key are typed in there and kept on the board.
#include <Arduino.h>
#include <HTTPClient.h>
#include <NimBLEDevice.h>
#include <Preferences.h>
#include <WiFi.h>
#include <esp_timer.h>

#include <cstdarg>

#include "core.h"

using namespace beacon;

static const char VERSION[] = "esp32-0.4.0";

// Times below are in tenths of a second, like every time in this file.
#ifndef SEND_EVERY
#define SEND_EVERY 50        // between sends
#endif
#ifndef WIFI_TRY
#define WIFI_TRY 200         // how long one attempt to join the Wi-Fi may take
#endif
#ifndef RETRY_FIRST
#define RETRY_FIRST 100      // wait after a failed attempt; doubles up to RETRY_MAX
#endif
#define RETRY_MAX 600
#define GAP_ONLINE 10        // at most one reading a second from one tag, as on a PC
#define GAP_OFFLINE 300      // one every 30 s while the station is out of reach, to save memory
#define SCAN_QUIET 1200      // nothing at all heard for this long: start listening afresh
#define BATCH 50             // readings per request
#define QUEUE_SIZE 1000      // 48 bytes each

// Wi-Fi and Bluetooth share one radio, so listen for part of each interval and
// leave the rest to Wi-Fi.
#define SCAN_INTERVAL_MS 100
#define SCAN_WINDOW_MS 70

static Config cfg;
static Preferences prefs;
static Queue<QUEUE_SIZE> queue;
static Repeats<128> repeats;      // only touched by the Bluetooth task, except for a count
static const int64_t timeBase = yearStart(__DATE__);

static volatile uint32_t lastAdvert = 0;  // any Bluetooth advertisement
static volatile uint32_t heard = 0;       // readings queued
static volatile bool linked = false;      // the station took the last batch

static Setup* dialog = nullptr;
static uint32_t sentTotal = 0;
static std::string lastProblem;

static uint32_t nowTenths() { return (uint32_t)(esp_timer_get_time() / 100000); }

static bool due(uint32_t now, uint32_t at) { return (int32_t)(now - at) >= 0; }

static void say(const char* fmt, ...) {
    if (dialog) return;  // don't write over the setup questions
    char b[320];
    va_list args;
    va_start(args, fmt);
    vsnprintf(b, sizeof b, fmt, args);
    va_end(args);
    Serial.println(b);
}

// --------------------------------------------------------------------- light
// The Plus has a colour LED.  Blue: not set up. Yellow: no Wi-Fi. Red: the
// station isn't answering or refuses the board. A short green flash: sent.
static uint32_t flashUntil = 0;

static void light(uint8_t r, uint8_t g, uint8_t b) {
#ifdef LED_RGB_PIN
    static int shown = -1;
    int want = (r << 16) | (g << 8) | b;
    if (want == shown) return;
    shown = want;
    neopixelWrite(LED_RGB_PIN, r, g, b);
#else
    (void)r, (void)g, (void)b;
#endif
}

static void lightTick(uint32_t now) {
    if (!cfg.complete()) light(0, 0, 12);
    else if (WiFi.status() != WL_CONNECTED) light(12, 8, 0);
    else if (!linked) light(12, 0, 0);
    else if (!due(now, flashUntil)) light(0, 12, 0);
    else light(0, 0, 0);
}

// ----------------------------------------------------------------- Bluetooth
class Listener : public NimBLEScanCallbacks {
    void onResult(const NimBLEAdvertisedDevice* dev) override {
        uint32_t now = nowTenths();
        lastAdvert = now;
        const std::vector<uint8_t>& adv = dev->getPayload();
        const uint8_t* frame = nullptr;
        size_t n = findHubFrame(adv.data(), adv.size(), &frame);
        if (!n || !repeats.fresh(frame, n, now, linked ? GAP_ONLINE : GAP_OFFLINE)) return;
        Reading r;
        memset(&r, 0, sizeof r);
        r.t = now;
        int rssi = dev->getRSSI();
        r.rssi = (int8_t)(rssi < -127 ? -127 : rssi > 20 ? 20 : rssi);
        r.len = (uint8_t)n;
        memcpy(r.data, frame, n);
        parseAddress(dev->getAddress().toString().c_str(), r.addr);
        queue.add(r);
        heard = heard + 1;
    }
};
static Listener listener;

static void scanTick(uint32_t now, bool wanted) {
    NimBLEScan* scan = NimBLEDevice::getScan();
    if (!wanted) {
        if (scan->isScanning()) scan->stop();
        return;
    }
    if (scan->isScanning() && (int32_t)(now - lastAdvert) > SCAN_QUIET) scan->stop();
    if (!scan->isScanning()) {
        lastAdvert = now;
        scan->start(0, false, true);  // 0 = until stopped
    }
}

// --------------------------------------------------------------------- Wi-Fi
static bool wifiTrying = false, wifiUp = false, lowPower = false;
static uint32_t wifiSince = 0, wifiNext = 0, wifiSettled = 0, wifiWait = RETRY_FIRST;

static void wifiRestart(uint32_t now) {
    WiFi.disconnect();
    wifiTrying = wifiUp = false;
    linked = false;
    wifiNext = wifiSettled = now + 5;  // it takes a moment to notice it was cut off
    wifiWait = RETRY_FIRST;
}

static void wifiTick(uint32_t now) {
    if (!cfg.complete() || !due(now, wifiSettled)) return;
    if (WiFi.status() == WL_CONNECTED) {
        if (!wifiUp) {
            say("Connected to Wi-Fi \"%s\" as %s, signal %d dBm.", cfg.ssid.c_str(), WiFi.localIP().toString().c_str(),
                (int)WiFi.RSSI());
            if (prefs.getBool("low", false) != lowPower) prefs.putBool("low", lowPower);
            wifiWait = RETRY_FIRST;
        }
        wifiUp = true;
        wifiTrying = false;
        return;
    }
    if (wifiUp) {
        say("Lost the Wi-Fi. Readings are saved and sent when it's back.");
        wifiRestart(now);
    }
    if (wifiTrying && now - wifiSince > WIFI_TRY) {
        say("Couldn't join the Wi-Fi \"%s\". Check its name and password and that it has 2.4 GHz. Trying again.",
            cfg.ssid.c_str());
        WiFi.disconnect();
        wifiTrying = false;
        wifiNext = now + wifiWait;
        wifiWait = wifiWait * 2 > RETRY_MAX ? RETRY_MAX : wifiWait * 2;
        lowPower = !lowPower;  // many small C3 boards only join at lower power
    }
    if (!wifiTrying && due(now, wifiNext)) {
        scanTick(now, false);  // joining gets the radio to itself
        WiFi.begin(cfg.ssid.c_str(), cfg.pass.c_str());
        WiFi.setTxPower(lowPower ? WIFI_POWER_8_5dBm : WIFI_POWER_19_5dBm);
        wifiTrying = true;
        wifiSince = now;
    }
}

// ------------------------------------------------------------------- sending
static uint32_t sendNext = 0, sendWait = SEND_EVERY;

static void sendFailed(const std::string& why) {
    if (linked || why != lastProblem) say("%s Readings are saved and sent when it's back.", why.c_str());
    linked = false;
    lastProblem = why;
    sendWait = sendWait * 2 > RETRY_MAX ? RETRY_MAX : sendWait * 2;
}

static void sendTick(uint32_t now) {
    if (!wifiUp || !due(now, sendNext)) return;
    WiFiClient client;
    HTTPClient http;
    http.setReuse(false);
    http.setConnectTimeout(5000);
    http.setTimeout(10000);
    http.setUserAgent(String("beaconsentinel-receiver/") + VERSION);
    if (!http.begin(client, String((cfg.main + "/api/receiver").c_str()))) {
        sendFailed("The main station's address " + cfg.main + " doesn't work.");
        sendNext = nowTenths() + sendWait;
        return;
    }
    http.addHeader("Content-Type", "application/json");
    http.addHeader("Authorization", String("Bearer ") + cfg.key.c_str());
    uint64_t upTo;
    size_t sending;
    std::string b = body(queue, BATCH, cfg.site, VERSION, timeBase, nowTenths(), upTo, sending);
    int code = http.POST((uint8_t*)b.data(), b.size());
    std::string answer;
    if (code > 0 && http.getSize() < 4096) answer = http.getString().c_str();
    http.end();

    if (code == 200 && answer.find("\"ok\"") != std::string::npos) {
        queue.done(upTo);
        sentTotal += sending;
        if (!linked) say("The main station accepted this board as \"%s\".", cfg.site.c_str());
        linked = true;
        lastProblem = "";
        flashUntil = nowTenths() + 2;
        sendWait = SEND_EVERY;
        sendNext = nowTenths() + (queue.count() >= BATCH ? 1 : SEND_EVERY);
        return;
    }
    if (code <= 0) {
        sendFailed("Can't reach the main station at " + cfg.main + " (" + HTTPClient::errorToString(code).c_str() + ").");
    } else {
        std::string why = errorText(answer);
        if (why.empty()) why = "not the answer a BeaconSentinel station gives";
        sendFailed("The main station said: " + why + " (HTTP " + std::to_string(code) + ").");
    }
    sendNext = nowTenths() + sendWait;
}

// ---------------------------------------------------------- setup over USB
static std::string typed;

static void loadConfig() {
    cfg.ssid = prefs.getString("ssid", "").c_str();
    cfg.pass = prefs.getString("pass", "").c_str();
    cfg.main = prefs.getString("main", "").c_str();
    cfg.site = prefs.getString("site", "").c_str();
    cfg.key = prefs.getString("key", "").c_str();
    lowPower = prefs.getBool("low", false);
}

static void saveConfig() {
    prefs.putString("ssid", cfg.ssid.c_str());
    prefs.putString("pass", cfg.pass.c_str());
    prefs.putString("main", cfg.main.c_str());
    prefs.putString("site", cfg.site.c_str());
    prefs.putString("key", cfg.key.c_str());
}

static void applyConfig() {
    // The name the router shows: letters, digits and dashes only.
    std::string host = "beacon-";
    for (size_t i = 0; i < cfg.site.size() && host.size() < 31; i++) {
        char c = cfg.site[i];
        host += isalnum((unsigned char)c) ? c : '-';
    }
    WiFi.mode(WIFI_OFF);
    WiFi.setHostname(host.c_str());  // only taken while Wi-Fi is off
    WiFi.mode(WIFI_STA);
    WiFi.setScanMethod(WIFI_ALL_CHANNEL_SCAN);  // with several access points, join the strongest
    WiFi.setSortMethod(WIFI_CONNECT_AP_BY_SIGNAL);
    // Wi-Fi's power saving stays on: the chip needs it to share the radio with Bluetooth.
    wifiRestart(nowTenths());
    lastProblem = "";
    sendWait = SEND_EVERY;
    sendNext = nowTenths();
}

static void startDialog() {
    Serial.println();
    Serial.println("Setting up this board. Answer each question and press Enter.");
    dialog = new Setup(cfg);
    Serial.print(dialog->prompt().c_str());
}

static void showStatus() {
    say("BeaconSentinel receiver %s", VERSION);
    if (!cfg.complete()) {
        say("Not set up yet. Type setup and press Enter.");
        return;
    }
    say("Site \"%s\", sending to %s", cfg.site.c_str(), cfg.main.c_str());
    if (wifiUp) say("Wi-Fi \"%s\", signal %d dBm", cfg.ssid.c_str(), (int)WiFi.RSSI());
    else say("Wi-Fi \"%s\": not connected", cfg.ssid.c_str());
    say("Main station: %s", linked ? "connected" : lastProblem.empty() ? "not connected yet" : lastProblem.c_str());
    say("Find Hub trackers heard in the last minute: %u", (unsigned)repeats.heardWithin(nowTenths(), 600));
    say("Readings: %u heard, %u sent, %u waiting, %u dropped", (unsigned)heard, (unsigned)sentTotal,
        (unsigned)queue.count(), (unsigned)queue.dropped());
    say("Free memory: %u bytes", (unsigned)ESP.getFreeHeap());
}

static void typedLine(const std::string& line) {
    if (dialog) {
        std::string bad = dialog->answer(line);
        if (!bad.empty()) {
            Serial.print("  ");
            Serial.println((bad + ".").c_str());
        }
        if (!dialog->finished()) {
            Serial.print(dialog->prompt().c_str());
            return;
        }
        cfg = dialog->config();
        delete dialog;
        dialog = nullptr;
        saveConfig();
        say("Saved. Trying the Wi-Fi and the main station now...");
        applyConfig();
        return;
    }
    std::string cmd = trim(line);
    if (cmd == "setup" || (cmd.empty() && !cfg.complete())) {
        startDialog();
    } else if (cmd == "status" || cmd.empty()) {
        showStatus();
    } else if (cmd == "forget") {
        prefs.clear();
        cfg = Config();
        wifiRestart(nowTenths());
        say("This board's settings are erased.");
    } else {
        say("Commands: setup, status, forget (erases the Wi-Fi password and receiver key)");
    }
}

static void serialTick(uint32_t now) {
    static uint32_t hintAt = 0;
    static bool afterCr = false;
    while (Serial.available() > 0) {
        int c = Serial.read();
        if (c < 0) break;
        bool wasCr = afterCr;
        afterCr = c == '\r';
        if (c == '\n' && wasCr) continue;  // CR LF is one Enter
        if (c == '\r' || c == '\n') {
            Serial.println();
            std::string line;
            line.swap(typed);
            typedLine(line);
        } else if (c == 8 || c == 127) {
            if (!typed.empty()) {
                typed.erase(typed.size() - 1);
                Serial.print("\b \b");
            }
        } else if (c >= 32 && typed.size() < 200) {
            typed += (char)c;
            Serial.print(dialog && dialog->hidden() ? '*' : (char)c);
        }
    }
    if (!cfg.complete() && !dialog && typed.empty() && due(now, hintAt)) {
        say("This BeaconSentinel board isn't set up yet. Press Enter to start.");
        hintAt = now + 50;
    }
}

// ----------------------------------------------------------------------------
void setup() {
    Serial.begin(115200);
#if ARDUINO_USB_CDC_ON_BOOT
    Serial.setTxTimeoutMs(50);  // don't wait for a PC that isn't there
#endif
    prefs.begin("beacon", false);
    loadConfig();

    WiFi.persistent(false);  // the settings above are the only copy

    NimBLEDevice::init("");
    NimBLEScan* scan = NimBLEDevice::getScan();
    scan->setScanCallbacks(&listener, true);  // true: every advertisement, not just the first
    scan->setActiveScan(false);               // only listen
    scan->setMaxResults(0);                   // don't keep a list
    scan->setInterval(SCAN_INTERVAL_MS);
    scan->setWindow(SCAN_WINDOW_MS);

    if (cfg.complete()) applyConfig();
}

void loop() {
    uint32_t now = nowTenths();
    serialTick(now);
    if (!dialog) {
        wifiTick(now);
        sendTick(now);
    }
    scanTick(now, cfg.complete() && !wifiTrying);
    lightTick(nowTenths());
    delay(10);
}
