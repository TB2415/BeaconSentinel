#pragma once
#include <map>

#include "Arduino.h"

// Kept in the file named by PREFS_FILE, so a "reboot" keeps the settings.
class Preferences {
public:
    bool begin(const char* name, bool readOnly = false);
    String getString(const char* key, const String fallback);
    size_t putString(const char* key, const char* value);
    bool getBool(const char* key, bool fallback = false);
    size_t putBool(const char* key, bool value);
    bool clear();

private:
    void save();
    std::map<std::string, std::string> v_;
};
