// The parts of the ESP32 receiver that don't touch the hardware: recognising
// Find Hub advertisements, the queue, the clock, the JSON the main station
// takes, and the setup questions.  Plain C++11, so tests/test_esp32.py can
// check them on a PC.
#pragma once

#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <mutex>
#include <string>

namespace beacon {

// ---------------------------------------------------------------- adverts
// A Find Hub frame is service data for UUID 0xFEAA: a type byte (0x40, or 0x41
// when separated from its owner), a 20 or 32 byte identifier and sometimes one
// byte of flags.  Same rules as findmy_station/adparse.py.
const size_t MAX_FRAME = 34;

inline bool isFindHub(const uint8_t* d, size_t n) {
    if (n < 1 || (d[0] != 0x40 && d[0] != 0x41)) return false;
    return n == 21 || n == 22 || n == 33 || n == 34;
}

// Finds the Find Hub frame in a raw advertisement. Returns its length, or 0.
inline size_t findHubFrame(const uint8_t* adv, size_t n, const uint8_t** frame) {
    size_t i = 0;
    while (i < n) {
        size_t len = adv[i];
        if (len == 0 || i + 1 + len > n) break;
        const uint8_t* f = adv + i + 1;  // type, then len-1 bytes
        if (f[0] == 0x16 && len >= 3 && f[1] == 0xAA && f[2] == 0xFE && isFindHub(f + 3, len - 3)) {
            *frame = f + 3;
            return len - 3;
        }
        i += 1 + len;
    }
    return 0;
}

// "aa:bb:cc:dd:ee:ff" to 6 bytes.
inline bool parseAddress(const char* s, uint8_t out[6]) {
    unsigned v[6];
    if (std::sscanf(s, "%2x:%2x:%2x:%2x:%2x:%2x", &v[0], &v[1], &v[2], &v[3], &v[4], &v[5]) != 6) return false;
    for (int i = 0; i < 6; i++) out[i] = (uint8_t)v[i];
    return true;
}

// ------------------------------------------------------------------ clock
// The board has no clock of its own and needs none: the main station moves
// every reading by the difference between "sent" and its own time.  It only
// does that when the two are within 10 years, so uptime is counted from
// 1 January of the year this firmware was built.
inline int64_t yearStart(const char* date) {  // __DATE__, "Dec 29 2026"
    int64_t y = std::atoi(date + std::strlen(date) - 4) - 1;
    return (y * 365 + y / 4 - y / 100 + y / 400 - 719162) * 86400;
}

// ------------------------------------------------------------------ queue
struct Reading {
    uint32_t t;        // tenths of a second since the board started
    uint8_t addr[6];
    int8_t rssi;
    uint8_t len;
    uint8_t data[MAX_FRAME];
};

// Readings waiting to be sent, in memory, oldest first.  When it is full the
// oldest is dropped.  Bluetooth adds from its own task while the main loop
// sends, so readings are numbered: done(n) forgets everything before number n
// even if some of it was already dropped to make room.
template <size_t N>
class Queue {
public:
    void add(const Reading& r) {
        std::lock_guard<std::mutex> l(lock_);
        if (next_ - first_ == N) {
            first_++;
            dropped_++;
        }
        items_[next_ % N] = r;
        next_++;
    }
    size_t count() {
        std::lock_guard<std::mutex> l(lock_);
        return (size_t)(next_ - first_);
    }
    uint32_t dropped() {
        std::lock_guard<std::mutex> l(lock_);
        return dropped_;
    }
    // Reads the oldest reading numbered `seq` or later. False at the end.
    bool from(uint64_t seq, Reading& out, uint64_t& at) {
        std::lock_guard<std::mutex> l(lock_);
        at = seq > first_ ? seq : first_;
        if (at >= next_) return false;
        out = items_[at % N];
        return true;
    }
    void done(uint64_t before) {
        std::lock_guard<std::mutex> l(lock_);
        if (before > next_) before = next_;
        if (before > first_) first_ = before;
    }

private:
    Reading items_[N];
    uint64_t first_ = 0, next_ = 0;
    uint32_t dropped_ = 0;
    std::mutex lock_;
};

// Skips repeats of one identifier: one reading per `gap` tenths of a second.
template <size_t N>
class Repeats {
public:
    bool fresh(const uint8_t* d, size_t n, uint32_t now, uint32_t gap) {
        uint32_t h = 2166136261u;  // FNV-1a
        for (size_t i = 0; i < n; i++) h = (h ^ d[i]) * 16777619u;
        size_t oldest = 0;
        for (size_t i = 0; i < N; i++) {
            if (seen_[i].used && seen_[i].hash == h) {
                if (now - seen_[i].t < gap) return false;
                seen_[i].t = now;
                return true;
            }
            if (!seen_[i].used) {
                if (seen_[oldest].used) oldest = i;
            } else if (seen_[oldest].used && now - seen_[i].t > now - seen_[oldest].t) {
                oldest = i;
            }
        }
        seen_[oldest].hash = h;
        seen_[oldest].t = now;
        seen_[oldest].used = true;
        return true;
    }
    size_t heardWithin(uint32_t now, uint32_t age) const {
        size_t c = 0;
        for (size_t i = 0; i < N; i++) c += seen_[i].used && now - seen_[i].t < age;
        return c;
    }

private:
    struct Seen {
        uint32_t hash, t;
        bool used;
    };
    Seen seen_[N] = {};
};

// ------------------------------------------------------------------- JSON
inline void jsonString(std::string& out, const std::string& s) {
    out += '"';
    for (size_t i = 0; i < s.size(); i++) {
        unsigned char c = (unsigned char)s[i];
        if (c == '"' || c == '\\') {
            out += '\\';
            out += (char)c;
        } else if (c < 0x20) {
            char b[8];
            std::snprintf(b, sizeof b, "\\u%04x", c);
            out += b;
        } else {
            out += (char)c;
        }
    }
    out += '"';
}

inline void jsonTime(std::string& out, int64_t base, uint32_t tenths) {
    char b[32];
    std::snprintf(b, sizeof b, "%lld.%u", (long long)(base + tenths / 10), (unsigned)(tenths % 10));
    out += b;
}

inline void jsonReading(std::string& out, const Reading& r, int64_t base) {
    static const char HEX_DIGITS[] = "0123456789abcdef";
    char b[48];
    out += "{\"t\":";
    jsonTime(out, base, r.t);
    std::snprintf(b, sizeof b, ",\"a\":\"%02X:%02X:%02X:%02X:%02X:%02X\",\"r\":%d,\"d\":\"", r.addr[0], r.addr[1],
                  r.addr[2], r.addr[3], r.addr[4], r.addr[5], (int)r.rssi);
    out += b;
    for (size_t i = 0; i < r.len; i++) {
        out += HEX_DIGITS[r.data[i] >> 4];
        out += HEX_DIGITS[r.data[i] & 15];
    }
    out += "\"}";
}

// What POST /api/receiver takes, with up to `limit` readings. `upTo` is what
// to pass to queue.done() once the station has them.
template <size_t N>
std::string body(Queue<N>& q, size_t limit, const std::string& site, const std::string& version, int64_t base,
                 uint32_t now, uint64_t& upTo, size_t& sending) {
    std::string out;
    size_t waiting = q.count();
    sending = 0;
    upTo = 0;
    out.reserve(160 + (waiting < limit ? waiting : limit) * 136);
    out += "{\"readings\":[";
    Reading r;
    uint64_t at;
    while (sending < limit && q.from(upTo, r, at)) {
        if (sending) out += ',';
        jsonReading(out, r, base);
        upTo = at + 1;
        sending++;
    }
    out += "],\"site\":";
    jsonString(out, site);
    out += ",\"version\":";
    jsonString(out, version);
    out += ",\"sent\":";
    jsonTime(out, base, now);
    char b[32];
    std::snprintf(b, sizeof b, ",\"queued\":%u}", (unsigned)(waiting > sending ? waiting - sending : 0));
    out += b;
    return out;
}

// The "error" text in the station's answer, or "".
inline std::string errorText(const std::string& answer) {
    size_t i = answer.find("\"error\"");
    if (i == std::string::npos) return "";
    i = answer.find('"', i + 7);
    if (i == std::string::npos) return "";
    std::string out;
    for (i++; i < answer.size() && answer[i] != '"' && out.size() < 160; i++) {
        if (answer[i] == '\\' && i + 1 < answer.size()) i++;
        out += answer[i];
    }
    return out;
}

// ------------------------------------------------------------------ setup
struct Config {
    std::string ssid, pass, main, site, key;
    bool complete() const { return !ssid.empty() && !main.empty() && !site.empty() && !key.empty(); }
};

inline std::string trim(const std::string& s) {
    size_t a = s.find_first_not_of(" \t\r\n"), b = s.find_last_not_of(" \t\r\n");
    return a == std::string::npos ? "" : s.substr(a, b - a + 1);
}

// The main station's address as typed, made complete: "192.168.1.10" becomes
// "http://192.168.1.10:8090".  Returns what's wrong with it, or "".
inline std::string cleanMain(std::string s, std::string& out) {
    s = trim(s);
    while (!s.empty() && s[s.size() - 1] == '/') s.erase(s.size() - 1);
    std::string low = s;
    for (size_t i = 0; i < low.size(); i++)
        if (low[i] >= 'A' && low[i] <= 'Z') low[i] += 32;
    if (low.compare(0, 8, "https://") == 0)
        return "boards can't use https://; give the station's address on your own network, starting http://";
    bool typed = low.compare(0, 7, "http://") == 0;
    std::string rest = typed ? s.substr(7) : s;
    if (rest.empty() || rest.find_first_of(" \t/\\?#@\"") != std::string::npos)
        return "that doesn't look like an address; try e.g. 192.168.1.10:8090";
    size_t colon = rest.find(':');
    if (colon == 0) return "that doesn't look like an address; try e.g. 192.168.1.10:8090";
    if (colon != std::string::npos) {
        std::string port = rest.substr(colon + 1);
        if (port.empty() || port.size() > 5 || port.find_first_not_of("0123456789") != std::string::npos ||
            std::atoi(port.c_str()) < 1 || std::atoi(port.c_str()) > 65535)
            return "the port after the colon must be a number, e.g. 192.168.1.10:8090";
    } else if (!typed) {
        rest += ":8090";
    }
    out = "http://" + rest;
    return "";
}

// The setup questions, one line of typing at a time.
class Setup {
public:
    explicit Setup(const Config& saved) : old_(saved), new_(saved) {}
    bool finished() const { return step_ == 5; }
    bool hidden() const { return step_ == 1 || step_ == 4; }  // don't show what's typed
    const Config& config() const { return new_; }

    std::string prompt() const {
        switch (step_) {
            case 0: return "Wi-Fi name (2.4 GHz)" + keep(old_.ssid) + ": ";
            case 1:
                return old_.ssid == new_.ssid && !old_.pass.empty()
                           ? "Wi-Fi password (Enter keeps the saved one): "
                           : "Wi-Fi password (Enter if it has none): ";
            case 2: return "Main station's address, e.g. 192.168.1.10:8090" + keep(old_.main) + ": ";
            case 3: return "This board's site name, e.g. Garage" + keep(old_.site) + ": ";
            case 4:
                return old_.key.empty() ? "Receiver key (from receiver-key on the main station): "
                                        : "Receiver key (Enter keeps the saved one): ";
        }
        return "";
    }

    // Takes an answer. Returns what's wrong with it, or "" and moves on.
    std::string answer(const std::string& line) {
        std::string s = trim(line);
        switch (step_) {
            case 0:
                if (s.empty()) s = old_.ssid;
                if (s.empty() || s.size() > 32) return "a Wi-Fi name is 1 to 32 characters";
                new_.ssid = s;
                break;
            case 1:
                if (line.empty()) {
                    new_.pass = old_.ssid == new_.ssid ? old_.pass : "";
                    break;
                }
                if (line.size() < 8 || line.size() > 63) return "a Wi-Fi password is 8 to 63 characters";
                new_.pass = line;
                break;
            case 2: {
                if (s.empty()) s = old_.main;
                std::string bad = cleanMain(s, new_.main);
                if (!bad.empty()) return bad;
                break;
            }
            case 3:
                if (s.empty()) s = old_.site;
                if (s.empty() || s.size() > 40) return "a site name is 1 to 40 characters";
                new_.site = s;
                break;
            case 4:
                if (s.empty()) s = old_.key;
                if (s.size() < 16 || s.find_first_of(" \t") != std::string::npos)
                    return "that isn't a receiver key; it is one word of 16 characters or more";
                new_.key = s;
                break;
        }
        step_++;
        return "";
    }

private:
    static std::string keep(const std::string& v) { return v.empty() ? "" : " [" + v + "]"; }
    Config old_, new_;
    int step_ = 0;
};

}  // namespace beacon
