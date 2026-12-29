// Runs the firmware's setup() and loop() on a PC. See Arduino.h here.
#include <netdb.h>
#include <sys/socket.h>
#include <unistd.h>

#include <atomic>
#include <chrono>
#include <deque>
#include <fstream>
#include <iostream>
#include <mutex>
#include <thread>

#include "HTTPClient.h"
#include "NimBLEDevice.h"
#include "Preferences.h"
#include "esp_timer.h"

void setup();
void loop();

HostSerial Serial;
HostEsp ESP;
HostWiFi WiFi;

static std::mutex lock;
static std::deque<char> usb;
static std::atomic<bool> air{true}, joined{false}, scanning{false}, ended{false};
static NimBLEScanCallbacks* callbacks = nullptr;

int64_t esp_timer_get_time() {
    static const auto start = std::chrono::steady_clock::now();
    return std::chrono::duration_cast<std::chrono::microseconds>(std::chrono::steady_clock::now() - start).count();
}
void delay(uint32_t ms) { std::this_thread::sleep_for(std::chrono::milliseconds(ms)); }
void neopixelWrite(uint8_t, uint8_t r, uint8_t g, uint8_t b) { printf("[light %d %d %d]\n", r, g, b); }

int HostSerial::available() {
    std::lock_guard<std::mutex> l(lock);
    return (int)usb.size();
}
int HostSerial::read() {
    std::lock_guard<std::mutex> l(lock);
    if (usb.empty()) return -1;
    unsigned char c = (unsigned char)usb.front();
    usb.pop_front();
    return c;
}
size_t HostSerial::print(const char* s) { return (size_t)printf("%s", s); }
size_t HostSerial::print(char c) { return (size_t)printf("%c", c); }
size_t HostSerial::println(const char* s) { return (size_t)printf("%s\n", s); }

// ---- settings
bool Preferences::begin(const char*, bool) {
    std::ifstream f(getenv("PREFS_FILE"));
    std::string k, v;
    while (std::getline(f, k) && std::getline(f, v)) v_[k] = v;
    return true;
}
void Preferences::save() {
    std::ofstream f(getenv("PREFS_FILE"));
    for (auto& x : v_) f << x.first << "\n" << x.second << "\n";
}
String Preferences::getString(const char* k, const String d) { return v_.count(k) ? String(v_[k].c_str()) : d; }
size_t Preferences::putString(const char* k, const char* v) { v_[k] = v; save(); return strlen(v); }
bool Preferences::getBool(const char* k, bool d) { return v_.count(k) ? v_[k] == "1" : d; }
size_t Preferences::putBool(const char* k, bool v) { v_[k] = v ? "1" : "0"; save(); return 1; }
bool Preferences::clear() { v_.clear(); save(); return true; }

// ---- Wi-Fi
static std::string wantSsid, wantPass;
static int power = WIFI_POWER_19_5dBm;
static wifi_mode_t wifiMode = WIFI_OFF;
bool HostWiFi::mode(wifi_mode_t m) { wifiMode = m; if (m == WIFI_OFF) joined = false; return true; }
bool HostWiFi::setHostname(const char* n) { printf("[hostname %s%s]\n", n, wifiMode == WIFI_OFF ? "" : " TOO LATE"); return true; }
bool HostWiFi::disconnect(bool, bool) { wantSsid.clear(); joined = false; return true; }
bool HostWiFi::setTxPower(wifi_power_t p) { power = p; return true; }
wl_status_t HostWiFi::begin(const char* s, const char* p) {
    if (scanning) printf("[joining while Bluetooth listens]\n");
    wantSsid = s;
    wantPass = p ? p : "";
    return WL_IDLE_STATUS;
}
wl_status_t HostWiFi::status() {
    bool ok = wifiMode == WIFI_STA && air && wantSsid == "TestNet" && wantPass == "correct horse" &&
              (joined || !getenv("ONLY_LOW_POWER") || power == WIFI_POWER_8_5dBm);
    joined = ok;
    return ok ? WL_CONNECTED : WL_DISCONNECTED;
}

// ---- HTTP, on real sockets
bool HTTPClient::begin(WiFiClient&, String url) {
    std::string u = url.c_str();
    if (u.compare(0, 7, "http://")) return false;
    u = u.substr(7);
    size_t slash = u.find('/');
    path_ = slash == std::string::npos ? "/" : u.substr(slash);
    std::string hp = u.substr(0, slash);
    size_t colon = hp.find(':');
    host_ = hp.substr(0, colon);
    port_ = colon == std::string::npos ? "80" : hp.substr(colon + 1);
    return !host_.empty();
}
void HTTPClient::addHeader(const String& n, const String& v, bool, bool) {
    headers_ += std::string(n.c_str()) + ": " + v.c_str() + "\r\n";
}
int HTTPClient::POST(uint8_t* payload, size_t size) {
    addrinfo hints = {}, *res = nullptr;
    hints.ai_socktype = SOCK_STREAM;
    if (getaddrinfo(host_.c_str(), port_.c_str(), &hints, &res)) return -1;
    int fd = socket(res->ai_family, res->ai_socktype, 0);
    bool ok = connect(fd, res->ai_addr, res->ai_addrlen) == 0;
    freeaddrinfo(res);
    if (!ok) { close(fd); return -1; }
    std::string req = "POST " + path_ + " HTTP/1.1\r\nHost: " + host_ + "\r\nUser-Agent: " + agent_ +
                      "\r\nConnection: close\r\n" + headers_ + "Content-Length: " + std::to_string(size) + "\r\n\r\n" +
                      std::string((char*)payload, size);
    for (size_t i = 0; i < req.size();) {
        ssize_t n = send(fd, req.data() + i, req.size() - i, MSG_NOSIGNAL);
        if (n <= 0) { close(fd); return -3; }
        i += (size_t)n;
    }
    std::string got;
    char b[4096];
    for (ssize_t n; (n = recv(fd, b, sizeof b, 0)) > 0;) got.append(b, (size_t)n);
    close(fd);
    size_t end = got.find("\r\n\r\n");
    if (end == std::string::npos || got.size() < 12) return -11;
    answer_ = got.substr(end + 4);
    return atoi(got.c_str() + 9);
}

// ---- Bluetooth
void NimBLEScan::setScanCallbacks(NimBLEScanCallbacks* c, bool dup) { if (dup) callbacks = c; }
bool NimBLEScan::start(uint32_t, bool, bool) { scanning = true; return true; }
bool NimBLEScan::stop() { scanning = false; return true; }
bool NimBLEScan::isScanning() { return scanning; }
bool NimBLEDevice::init(const std::string&) { return true; }
NimBLEScan* NimBLEDevice::getScan() { static NimBLEScan s; return &s; }

static void outside() {  // runs beside the main loop, as the Bluetooth task does
    std::string line;
    while (std::getline(std::cin, line)) {
        if (line.empty() || line[0] != '@') {
            std::lock_guard<std::mutex> l(lock);
            usb.insert(usb.end(), line.begin(), line.end());
            usb.push_back('\r');
            usb.push_back('\n');
        } else if (line == "@wifi off") {
            air = false;
        } else if (line == "@wifi on") {
            air = true;
        } else if (line.compare(0, 5, "@adv ") == 0 && scanning && callbacks) {
            int rssi;
            char addr[32], hex[256];
            if (sscanf(line.c_str(), "@adv %d %31s %255s", &rssi, addr, hex) != 3) continue;
            NimBLEAdvertisedDevice d;
            d.rssi = (int8_t)rssi;
            d.address.a = addr;
            for (size_t i = 0; hex[i] && hex[i + 1]; i += 2) {
                unsigned v;
                sscanf(hex + i, "%2x", &v);
                d.payload.push_back((uint8_t)v);
            }
            callbacks->onResult(&d);
        }
    }
    ended = true;
}

int main() {
    setvbuf(stdout, nullptr, _IONBF, 0);
    std::thread(outside).detach();
    setup();
    while (!ended) loop();
    _exit(0);
}
