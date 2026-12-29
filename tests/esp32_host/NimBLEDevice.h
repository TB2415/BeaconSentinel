#pragma once
#include <stdint.h>

#include <string>
#include <vector>

class NimBLEAddress {
public:
    std::string a;
    std::string toString() const { return a; }
};

class NimBLEAdvertisedDevice {
public:
    const std::vector<uint8_t>& getPayload() const { return payload; }
    int8_t getRSSI() const { return rssi; }
    const NimBLEAddress& getAddress() const { return address; }
    std::vector<uint8_t> payload;
    NimBLEAddress address;
    int8_t rssi = 0;
};

class NimBLEScanResults {};

class NimBLEScanCallbacks {
public:
    virtual ~NimBLEScanCallbacks() {}
    virtual void onDiscovered(const NimBLEAdvertisedDevice*) {}
    virtual void onResult(const NimBLEAdvertisedDevice*) {}
    virtual void onScanEnd(const NimBLEScanResults&, int) {}
};

class NimBLEScan {
public:
    void setScanCallbacks(NimBLEScanCallbacks* c, bool wantDuplicates = false);
    void setActiveScan(bool) {}
    void setMaxResults(uint8_t) {}
    void setInterval(uint16_t) {}
    void setWindow(uint16_t) {}
    bool start(uint32_t duration, bool isContinue = false, bool restart = true);
    bool stop();
    bool isScanning();
};

class NimBLEDevice {
public:
    static bool init(const std::string& name);
    static NimBLEScan* getScan();
};
