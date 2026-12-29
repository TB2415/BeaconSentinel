// Stand-ins for the ESP32 libraries, so test_esp32.py can run the receiver
// firmware as an ordinary program and point it at a real station.  They cover
// only what main.cpp uses, with the signatures the real libraries document.
// This checks the firmware's logic; it says nothing about the radio, and it
// is not a build for the board.
//
// Standard input is the USB cable.  A line starting with "@" is the outside
// world instead:  @adv <rssi> <address> <raw advertisement in hex>
//                 @wifi off | @wifi on
#pragma once
#include <ctype.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include <string>

class String {
public:
    String(const char* s = "") : s_(s ? s : "") {}
    String operator+(const char* o) const { return String((s_ + o).c_str()); }
    const char* c_str() const { return s_.c_str(); }
    size_t length() const { return s_.size(); }

private:
    std::string s_;
};

class HostSerial {
public:
    void begin(unsigned long) {}
    void setTxTimeoutMs(uint32_t) {}
    int available();
    int read();
    size_t print(const char* s);
    size_t print(char c);
    size_t println(const char* s = "");
};
extern HostSerial Serial;

class HostEsp {
public:
    uint32_t getFreeHeap() { return 100000; }
};
extern HostEsp ESP;

void delay(uint32_t ms);
void neopixelWrite(uint8_t pin, uint8_t r, uint8_t g, uint8_t b);
