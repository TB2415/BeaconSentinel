#pragma once
#include "Arduino.h"

typedef enum { WL_IDLE_STATUS = 0, WL_CONNECTED = 3, WL_DISCONNECTED = 6 } wl_status_t;
typedef enum { WIFI_OFF = 0, WIFI_STA = 1 } wifi_mode_t;
typedef enum { WIFI_POWER_19_5dBm = 78, WIFI_POWER_8_5dBm = 34 } wifi_power_t;
typedef enum { WIFI_FAST_SCAN = 0, WIFI_ALL_CHANNEL_SCAN } wifi_scan_method_t;
typedef enum { WIFI_CONNECT_AP_BY_SIGNAL = 0, WIFI_CONNECT_AP_BY_SECURITY } wifi_sort_method_t;

class IPAddress {
public:
    String toString() const { return String("127.0.0.1"); }
};

// Joins only the network "TestNet" with the password "correct horse", and,
// with ONLY_LOW_POWER set, only at 8.5 dBm like a C3 board with a poor antenna.
class HostWiFi {
public:
    void persistent(bool) {}
    bool mode(wifi_mode_t m);
    bool setHostname(const char* name);
    void setScanMethod(wifi_scan_method_t) {}
    void setSortMethod(wifi_sort_method_t) {}
    wl_status_t begin(const char* ssid, const char* pass = nullptr);
    bool disconnect(bool wifioff = false, bool eraseap = false);
    bool setTxPower(wifi_power_t p);
    wl_status_t status();
    IPAddress localIP() { return IPAddress(); }
    int8_t RSSI() { return -55; }
};
extern HostWiFi WiFi;

class WiFiClient {};
