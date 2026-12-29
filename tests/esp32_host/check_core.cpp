// Checks core.h on a PC. Prints what's wrong; no output means all is well.
#include <iostream>
#include <thread>
#include <vector>

#include "core.h"

using namespace beacon;

#define CHECK(x) do { if (!(x)) std::cout << "line " << __LINE__ << ": " #x "\n"; } while (0)

static Reading reading(uint32_t t) {
    Reading r;
    memset(&r, 0, sizeof r);
    r.t = t;
    r.rssi = -70;
    r.len = 21;
    r.data[0] = 0x40;
    r.data[1] = 0xAB;
    return r;
}

static std::vector<uint8_t> advert(size_t frame, uint8_t type = 0x40, uint8_t uuidLow = 0xAA) {
    std::vector<uint8_t> a = {2, 1, 6, (uint8_t)(frame + 3), 0x16, uuidLow, 0xFE, type};
    a.resize(7 + frame, 0x11);
    return a;
}

int main() {
    // adverts: the same sizes and types as adparse.py
    const uint8_t* f = nullptr;
    for (size_t n = 1; n < 40; n++) {
        std::vector<uint8_t> a = advert(n);
        bool good = n == 21 || n == 22 || n == 33 || n == 34;
        CHECK(findHubFrame(a.data(), a.size(), &f) == (good ? n : 0));
        if (good) CHECK(f == a.data() + 7);
        // cut short anywhere, it never reads past the end (run with the address sanitizer)
        for (size_t cut = 0; cut < a.size(); cut++) {
            std::vector<uint8_t> c(a.begin(), a.begin() + cut);
            CHECK(findHubFrame(c.data(), c.size(), &f) == 0);
        }
    }
    CHECK(findHubFrame(advert(21, 0x41).data(), 28, &f) == 21);
    CHECK(findHubFrame(advert(21, 0x10).data(), 28, &f) == 0);        // Eddystone
    CHECK(findHubFrame(advert(21, 0x40, 0x2C).data(), 28, &f) == 0);  // Fast Pair
    CHECK(sizeof(Reading) == 48);
    uint8_t mac[6];
    CHECK(parseAddress("c0:ff:ee:00:12:9a", mac) && mac[0] == 0xC0 && mac[5] == 0x9A);
    CHECK(!parseAddress("nope", mac));

    // clock
    CHECK(yearStart("Dec 29 2026") == 1767225600);
    CHECK(yearStart("Jan  1 2028") == 1830297600);
    CHECK(yearStart("Mar  9 2029") == 1861920000);

    // queue: full, and dropped readings while a batch is on its way
    static Queue<4> q;
    for (uint32_t i = 0; i < 3; i++) q.add(reading(i));
    uint64_t upTo;
    size_t sending;
    std::string b = body(q, 2, "Shed \"A\"\\", "v", 1000, 25, upTo, sending);
    CHECK(sending == 2 && upTo == 2);
    CHECK(b.find("\"queued\":1}") != std::string::npos && b.find("\"sent\":1002.5") != std::string::npos);
    CHECK(b.find("\"site\":\"Shed \\\"A\\\"\\\\\"") != std::string::npos);
    CHECK(b.find("{\"t\":1000.0,\"a\":\"00:00:00:00:00:00\",\"r\":-70,\"d\":\"40ab00") != std::string::npos);
    for (uint32_t i = 3; i < 7; i++) q.add(reading(i));  // 0 to 2 fall out
    CHECK(q.count() == 4 && q.dropped() == 3);
    q.done(upTo);  // already gone: must not take 3 and 4 with them
    CHECK(q.count() == 4);
    Reading r;
    uint64_t at;
    CHECK(q.from(0, r, at) && r.t == 3 && at == 3);
    q.done(99);
    CHECK(q.count() == 0 && !q.from(0, r, at));
    b = body(q, 2, "S", "v", 0, 0, upTo, sending);
    CHECK(sending == 0 && b == "{\"readings\":[],\"site\":\"S\",\"version\":\"v\",\"sent\":0.0,\"queued\":0}");
    q.add(reading(9));
    q.done(upTo);  // an empty batch forgets nothing
    CHECK(q.count() == 1);

    // two tasks at once lose nothing
    static Queue<5000> busy;
    std::thread adder([] { for (uint32_t i = 0; i < 4000; i++) busy.add(reading(i)); });
    uint32_t next = 0;
    while (next < 4000) {
        uint64_t seq = 0;
        while (busy.from(seq, r, at)) {
            CHECK(r.t == next);
            next++;
            seq = at + 1;
        }
        busy.done(seq);
    }
    adder.join();
    CHECK(busy.dropped() == 0);

    // repeats
    static Repeats<4> rep;
    const uint8_t x[] = {1, 2, 3}, y[] = {1, 2, 4};
    CHECK(rep.fresh(x, 3, 100, 10) && !rep.fresh(x, 3, 105, 10) && rep.fresh(y, 3, 105, 10));
    CHECK(rep.fresh(x, 3, 110, 10) && !rep.fresh(x, 3, 119, 10));
    CHECK(rep.heardWithin(120, 600) == 2 && rep.heardWithin(800, 600) == 0);
    for (uint8_t i = 10; i < 13; i++) CHECK(rep.fresh(&i, 1, 120 + i, 10));  // y, the oldest, makes room
    CHECK(!rep.fresh(x, 3, 119, 10));

    // the station's address
    std::string out;
    CHECK(cleanMain("192.168.1.10", out).empty() && out == "http://192.168.1.10:8090");
    CHECK(cleanMain(" HTTP://station.lan/ ", out).empty() && out == "http://station.lan");
    CHECK(cleanMain("192.168.1.10:80", out).empty() && out == "http://192.168.1.10:80");
    const char* bad[] = {"", "https://x", "a b", "x:99999", "x:", ":80", "x/settings", "http://", "ftp://x"};
    for (const char* s : bad) CHECK(!cleanMain(s, out).empty());

    // the station's answers
    CHECK(errorText("{\"error\": \"wrong receiver key\"}") == "wrong receiver key");
    CHECK(errorText("{\"error\": \"it's \\\"x\\\"\"}") == "it's \"x\"");
    CHECK(errorText("<html>").empty() && errorText("{\"error\"").empty() && errorText("{\"error\":\"x\\").size() < 4);

    // setup questions
    Setup s((Config()));
    CHECK(!s.answer("").empty() && s.answer("Home Net").empty());
    CHECK(s.hidden() && !s.answer("short").empty() && s.answer(" pass word ").empty());
    CHECK(!s.hidden() && s.answer("10.0.0.5").empty());
    CHECK(!s.answer("  ").empty() && s.answer("Garage").empty());
    CHECK(!s.answer("too-short").empty() && s.answer("abcdefghijklmnopqrst\t").empty() && s.finished());
    CHECK(s.config().pass == " pass word " && s.config().complete());
    // again, keeping everything with Enter; then a new network doesn't keep the old password
    Setup again(s.config());
    CHECK(again.prompt().find("[Home Net]") != std::string::npos);
    for (int i = 0; i < 5; i++) {
        CHECK(again.prompt().find("pass word") == std::string::npos && again.prompt().find("abcdef") == std::string::npos);
        CHECK(again.answer("").empty());
    }
    CHECK(again.finished() && again.config().pass == " pass word " && again.config().main == "http://10.0.0.5:8090");
    Setup moved(s.config());
    moved.answer("Other");
    moved.answer("");
    CHECK(moved.config().pass.empty());
    return 0;
}
