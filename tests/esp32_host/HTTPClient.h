#pragma once
#include "WiFi.h"

class HTTPClient {
public:
    bool begin(WiFiClient& client, String url);
    void end() {}
    void setReuse(bool) {}
    void setConnectTimeout(int32_t) {}
    void setTimeout(uint16_t) {}
    void setUserAgent(const String& a) { agent_ = a.c_str(); }
    void addHeader(const String& name, const String& value, bool first = false, bool replace = true);
    int POST(uint8_t* payload, size_t size);
    int getSize() { return (int)answer_.size(); }
    String getString() { return String(answer_.c_str()); }
    static String errorToString(int) { return String("connection refused"); }

private:
    std::string host_, port_, path_, agent_, headers_, answer_;
};
