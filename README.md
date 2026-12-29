# BeaconSentinel

A small Python program for a PC with Bluetooth that watches for **your own Google
Find Hub tags** (the network formerly called Find My Device: Tested on Pixel Tag, Chipolo CARD, Chipolo CARD Point, Chipolo ONE Point, Pebblebee Card, Pebblebee Clip, and Moto Tag) and logs when each one **arrives** and **leaves**, in a desktop window or as a background service. Tags still work on Google Find Hub.

```
2026-12-10T08:02:14-05:00  Keys                 ARRIVED  rssi -61 dBm
2026-12-10T08:40:51-05:00  Backpack             ARRIVED  rssi -74 dBm
2026-12-10T12:15:03-05:00  Keys                 LEFT     rssi -83 dBm  (present for 4h 12m)
```

It runs on Linux (BlueZ), Windows 10/11 and Raspberry Pi, through the
[bleak](https://github.com/hbldh/bleak) Bluetooth library. Everything stays on
the PC: nothing is sent to Google or anywhere else.

This is an independent project. It is not made, endorsed or supported by
Google. "Find Hub" and "Find My Device" are Google's names for their service.

## How it recognises your tags (and why it needs their keys)

A Find Hub tag broadcasts a Bluetooth advertisement at least every 2 seconds.
The part that identifies it is service data for UUID `0xFEAA`:

| byte | meaning |
|---|---|
| 0 | frame type: `0x40` normal, `0x41` "unwanted tracking protection" (separated from its owner) |
| 1–20 | ephemeral identifier (EID), 20 bytes (32 bytes on newer 256-bit tags) |
| 21 | hashed flags: battery level and the separated bit, masked per identifier (optional) |

The EID is **not** a fixed ID. About every 17 minutes (1024 s) the tag derives a
new one from its secret 32-byte **ephemeral identity key (EIK)** and its own
internal clock, and changes its Bluetooth MAC address at the same moment:

```
data = FF×11 | 0x0A | T | 00×11 | 0x0A | T      (T = tag clock, low 10 bits cleared)
r    = AES-256-ECB(EIK, data) mod n
EID  = x-coordinate of r·G on secp160r1 (or secp256r1)
```

So without the key, one tag looks like a brand-new stranger every 17 minutes,
and there is no way to say "my keys came back". **With** the key, the station
computes what each of your tags should be broadcasting right now and matches it
exactly, so a match is certain, not a guess.

Source: Google's
[Find Hub Network Accessory Specification](https://developers.google.com/nearby/fast-pair/specifications/extensions/fmdn).

### Getting the identity key for each tag

The Find Hub app does not show the key. Your account holds it encrypted, and
the open-source project
[GoogleFindMyTools](https://github.com/leonboe1/GoogleFindMyTools) (a separate project)
signs in to *your own* Google account and can decrypt it. Its `main.py` only
uses the key internally: the code it prints next to each tracker's name is the
tracker's device ID (looks like `xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx`), not
the key.
`tools/export_keys.py` writes the keys out for you.

After installing GoogleFindMyTools:

1. Copy `tools/export_keys.py` into your GoogleFindMyTools folder, next to its
   `main.py`.
2. In that folder, with the same Python you use for GoogleFindMyTools, run
   `python export_keys.py`. It signs in the same way `main.py` does and writes
   `findmy-keys.json` (readable only by you). It prints tag names, never keys.
3. Copy `findmy-keys.json` to the station and run
   `python -m findmy_station import-keys findmy-keys.json`.
4. Delete `findmy-keys.json` from both places.

The file also carries each tag's pairing date, which the station uses as a hint
to find the tag's clock faster. Treat the keys like passwords: anyone holding
one can follow that tag.

If you remove a tag from your account and add it again, it gets a new key, so
add it here again.

### The tag's clock

The identifier also depends on the tag's own seconds counter, which is not Unix
time and is not published anywhere. The station works it out once per tag by
**calibration**: it listens for a minute, then tries every 17-minute window over
the last few years until one produces an identifier it heard. That takes under
a minute on a 4-core PC (a few minutes on a Raspberry Pi). After that it keeps
the clock in step by itself, tolerating about ±50 minutes of drift. If a tag
with a clock hasn't matched for 10 minutes while other Find Hub trackers are
heard, the station checks (at most every 30 minutes per tag) whether its clock
jumped by up to 30 days or started again from zero, and fixes it; the log says
"found again". After a bigger change, such as some resets, recalibrate it.
A tag with no clock yet gets a quick check every few minutes and a full search
at most every 30 minutes, so tags that are out of range or have a wrong key
don't keep every CPU core busy.

After a restart, tags that were here stay here: the station picks up from the
log instead of logging every tag as arriving again. A tag that isn't heard
within the "away after" time leaves at the time it was last heard.

## Install

Python 3.10 or newer.

```bash
cd BeaconSentinel
python3 -m venv .venv
. .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

Linux needs BlueZ running (`systemctl status bluetooth`, `bluetoothctl power on`).
No root is needed; bleak talks to BlueZ over D-Bus.

## Does it update Find Hub?

No. The station only listens. It sends nothing to Google, so it doesn't change the location Find Hub
shows. Find Hub gets locations from your phone and other Android phones that hear the tag, and
that keeps working as before; this station adds its own arrive-and-leave log alongside it.

## Use from the command line

Run every command from the project folder.

```bash
# 1. Add your tags from the file tools/export_keys.py wrote (see above),
python -m findmy_station import-keys findmy-keys.json
#    or one at a time. Leave the key off to be prompted, so it stays out of shell history.
python -m findmy_station add-tag Keys
python -m findmy_station add-tag Backpack
python -m findmy_station tags

# 2. With the tags next to the PC, work out their clocks (or skip this:
#    `run` calibrates by itself the first time it hears an unmatched tag).
python -m findmy_station calibrate
#    --added 2025-08-14   date you added the tags to your account, speeds it up

# 3. Set a login for the web pages (needed for the web settings page).
python -m findmy_station set-password

# 4. Run the station with its web pages on your network.
python -m findmy_station run --http 0.0.0.0:8090
```

`run` prints each arrival and departure, stores them in `~/.findmy-station/station.db`
(SQLite), and with `--http` serves the web pages and API described below. Use
`127.0.0.1:8090` instead to keep them on the PC only.

```bash
python -m findmy_station events              # last 7 days
python -m findmy_station events --days 30 --csv arrivals.csv
python -m findmy_station scan                # live view of every Find Hub tracker in range
python -m findmy_station demo                # simulated run, no Bluetooth needed
```

### Settings

`run` reads `~/.findmy-station/settings.json`, which you can change on the web
settings page or in the window. Any option below given on the command line wins
over the file, and the web settings page shows it as fixed, so keep the command
line short (`--http` is usually enough) and change the rest on the page.

| option | default | what it does |
|---|---|---|
| `--away` | 180 | seconds without hearing a tag before it counts as **left**. PCs miss many packets, so keep this at a few minutes |
| `--min-rssi` | -100 | ignore sightings weaker than this. Raise to e.g. `-80` to count only tags in the same room as the PC |
| `--arrive-hits` | 2 | sightings within a minute needed before a tag counts as **arrived** |
| `--rssi-at-1m` | -60 | what your tag reads at 1 m from this PC; set it from `scan` to make distances less wrong |
| `--on-event CMD` | – | run a command on each arrival/departure, with `FINDMY_TAG`, `FINDMY_EVENT`, `FINDMY_TIME`, `FINDMY_RSSI`, `FINDMY_SITE` set (e.g. to send a message) |
| `--adapter hci1` | – | Linux: pick a Bluetooth adapter |
| `--data-dir` | `~/.findmy-station` | where `tags.json` (keys) and `station.db` (log) live |
| `--timezone` | this computer's | show times in this zone, e.g. `America/New_York` for EST/EDT (or set `FINDMY_TIMEZONE`) |
| `--keep-sightings-days` | 30 | delete signal readings older than this; `0` keeps them forever |
| `--keep-events-days` | 0 | delete arrivals/departures older than this; `0` keeps them forever |
| `--api-token` | – | require a token for `/api/` (or set `FINDMY_API_TOKEN`) |
| `--cors ORIGIN` | – | let a browser app at that address call `/api/` |
| `--webhook URL` | – | POST each arrival/departure to `URL` as JSON |
| `--webhook-secret` | – | sign webhook bodies (or set `FINDMY_WEBHOOK_SECRET`) |
| `--log-others` | off | also log anonymous sightings of trackers that aren't yours; see them on the web page `/others` |
| `--sighting-every` | 30 | store at most one signal reading per tag per this many seconds |
| `--max-years`, `--added` | 3, – | how far back calibration searches; the date you added the tags speeds it up |
| `--site-name` | Main | this PC's site name, when receivers send to it |
| `--receiver-token` | – | accept receivers that send this key (or set `FINDMY_RECEIVER_TOKEN`; usually made with `receiver-key`) |
| `--no-local-scan` | – | don't use this PC's Bluetooth; only receivers feed it |

### Log storage

Arrivals and departures are small and kept forever unless you set
`--keep-events-days`. The station also stores one signal reading per tag every
30 seconds while it's in range; with 10 tags always present that's roughly
1 GB a year, so by default readings older than 30 days are deleted (checked
hourly). The desktop window has the same two settings.

## Web pages and API

With `--http` (or the web page address setting), the station serves:

- `/` the dashboard: a card for each tag, then the sites (when receivers are in
  use) and the arrivals and departures. A card says whether the tag is **Here**
  or **Away**, for how long, how strong its signal is and at which site, and
  shows a battery icon only when the tag reports a low or critical battery.
  Pick a tag above the log to see only its arrivals and departures, or only
  arrivals or departures. The picture on a card comes from the tag's name (keys,
  bag, wallet, card, car, laptop).
![Web Dashboard](docs/web-dashboard.png)

### **Click a tag's card for its page.**

![Tags Dashboard](docs/web-tag.png)


- `/tag/<name>` one tag: status, how long it has been here or away, signal and
  distance, battery, visits and hours here and away in the last day and week,
  its full log and recent readings.
- `/others` **Other trackers**: Find Hub trackers that aren't yours. It lists
  the ones in range now, and, with **Also log trackers that aren't yours** on,
  the log of them one day at a time. See "Other trackers" below.

![Other trackers](docs/web-others.png)

- `/settings` every setting, the web login, and each tag's notes, with buttons
  to find a tag's clock again or remove it.

![Web Settings](docs/web-settings.png)


### Login

Until you set a login, the pages are open to anyone who can reach the port and
the settings page is off. Set one on the station, as the user the station runs
as:

```bash
python -m findmy_station set-password            # asks for a username and password (8+ characters)
python -m findmy_station set-password --clear    # removes it
```

or in the window under **Settings… > Web login**. A running station picks it up
on the next page load; no restart is needed. Change it later on the settings
page.

![Sign-in page](docs/web-login.png)

- The password is stored only as a salted PBKDF2-SHA256 hash in `settings.json`
  (readable only by the station's user).
- Signing in sets a cookie that lasts until you sign out, 7 days without a
  visit, or 30 days. Restarting the station signs everyone out, and so does
  changing the password.
- Five wrong passwords from one address within 10 minutes lock that address
  out for 10 minutes.
- Forms carry a per-session token and refuse posts from other sites.
- The `on_event` command can't be changed from the web, because it runs a
  program on the station. Tags are added on the station (`import-keys`,
  `add-tag` or the window) so the keys never cross the network.

The pages are served over plain HTTP. On a home network that's usually fine;
to reach them from outside, put them behind a reverse proxy with HTTPS (Caddy,
nginx) or a VPN rather than opening the port. When the proxy sends
`X-Forwarded-Proto: https`, the login cookie is marked `Secure`.


## Desktop window

```bash
python -m findmy_station gui            # Windows without a console window: pythonw -m findmy_station gui
python -m findmy_station gui --demo     # try it with simulated tags first, no Bluetooth needed
```

![Tags tab](docs/window-tags.png)

- **Tags**: each tag shows **Here** (with a distance band) or **Away** (with when it was last seen). Use
  **Add tag…** to paste a tag's name and identity key, and **Recalibrate** if a tag stops being recognised.
- **Arrivals and departures**: the log, filterable by tag, with **Export CSV…**.
- **Other trackers nearby**: Find Hub trackers that aren't yours, flagged when one is separated from its owner.
- **Messages**: calibration progress and Bluetooth problems.
- **Settings…**: every setting, in tabs (Detection, Log, Web and API, Sites, Advanced), plus the **Web login**
  tab for the web pages' username and password. They are saved in `~/.findmy-station/settings.json`.

![Log tab](docs/window-log.png)

The window and the `run` command use the same tags, log and settings folder, so use one or the other
at a time. Linux needs Tkinter (`sudo apt install python3-tk`); the python.org installer for Windows
includes it. To open the window at login on a Linux desktop, put a `.desktop` file running
`/path/to/.venv/bin/python -m findmy_station gui` (with `Path=` set to this folder) in `~/.config/autostart/`.


### API for apps and ERPs

All read-only JSON. Keys, the token and the password are never included.

- With an API token set, send it as `Authorization: Bearer <token>` (or
  `X-API-Key: <token>`). A browser that's signed in to the pages can also read
  the API.
- With no token, the API follows the pages: open when no login is set,
  otherwise only for a signed-in browser. Set a token for apps and ERPs.

| endpoint | returns |
|---|---|
| `GET /api/health` | `{"ok": true}`; no token needed |
| `GET /api/info` | version, uptime, log size and row counts, retention settings, webhook counts |
| `GET /api/status` | everything the dashboard shows |
| `GET /api/tags` | your tags with status, last seen, signal, battery, pairing date, notes |
| `GET /api/tags/<name>` | one tag plus `stats` (visits and hours here, day and week) and its last 20 events |
| `GET /api/events` | arrivals/departures, newest first |
| `GET /api/events.csv` | the same as a CSV file |
| `GET /api/sightings` | signal readings, newest first |
| `GET /api/sites` | this station and its receivers: online or not, last heard from, tags at each |

`/api/events` and `/api/events.csv` take `tag`, `event` (`arrived`, `left` or
`moved`), `site`,
`since` and `until` (Unix seconds or e.g. `2026-12-10T08:00`), `limit`
(default 200, max 5000) and `after_id`. `/api/sightings` takes `tag`, `since`,
`until` and `limit`.

Each event has an `id` that only ever goes up. To keep another system in step,
store the last `id` you received and ask for `/api/events?after_id=<id>`; that
returns only newer events, oldest first.

```bash
curl -H "Authorization: Bearer $TOKEN" "http://station.lan:8090/api/events?tag=Keys&since=2026-12-01"
```

```json
{"id": 41, "ts": 1765400000.0, "time": "2026-12-10T15:53:20-05:00", "tag": "Keys",
 "event": "left", "rssi": -82, "detail": "present for 2h 4m", "site": "Main"}
```

### Webhook (push instead of polling)

`--webhook https://erp.lan/hooks/tags` POSTs each arrival and departure as it
happens, with the same fields as `/api/events`. Delivery is retried 4 times
over about a minute, then dropped with a line in the log; the event is still in
`/api/events`, so a receiver can catch up with `after_id`. With
`--webhook-secret`, each request carries
`X-Findmy-Signature: sha256=<HMAC-SHA256 of the body>` so the receiver can check
it came from the station.

### Run it as a service (Linux)

`/etc/systemd/system/findmy-station.service`:

Replace `YOUR_USER` with the account that owns the tags and settings (its
`~/.findmy-station` folder is used).

```ini
[Unit]
Description=Find Hub tag station
After=bluetooth.target
Wants=bluetooth.target

[Service]
User=YOUR_USER
WorkingDirectory=/opt/findmy-tracker
ExecStart=/opt/findmy-tracker/.venv/bin/python -m findmy_station run --http 0.0.0.0:8090
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now findmy-station
journalctl -u findmy-station -f
sudo -u YOUR_USER /opt/findmy-tracker/.venv/bin/python -m findmy_station set-password
```

Settings changed on the web page apply at once, except the Bluetooth adapter and
the web page address, which need `sudo systemctl restart findmy-station`.

## More than one PC: receivers at other places

One station covers about one building. To cover more places (a garage, a
shop, a second house), run a **receiver** on a PC at each one. Receivers listen
and send what they hear to the **main station**, which keeps the tag keys, the
log and the web pages. You can still run everything on one PC; nothing changes
until you set a receiver key.

```
 Garage PC (receiver) ──┐
                        ├──>  main station: keys, log, dashboard, API
 Shop PC (receiver)  ───┘     (and its own Bluetooth, as the site "Main")
```

- **Receivers hold no keys.** A receiver can't tell whose tags it hears. It
  sends each Find Hub advertisement (the rotating identifier, the signal
  strength and the time) with its site name; the main station works out which
  tag it was. A lost or stolen receiver gives nobody your keys.
- **Each tag is at the site that hears it most strongly.** When two sites hear
  it, the current site keeps it unless another is 5 dB stronger (a setting), so
  it doesn't flip back and forth. A change is logged as **moved**, with
  "from Garage to Shop". A tag is *here* while any site hears it, and *left*
  when none has heard it for the away time.
- **Offline receivers catch up.** If a receiver can't reach the main station,
  it keeps its readings in a small local file (up to 7 days) and sends them
  when it can. While a receiver is offline, the tags it last had keep their
  status for up to an hour (silence from a dead network link isn't the tag
  leaving). Readings that arrive late fill in the log and the time a tag was
  last heard, but arrivals and moves are only worked out live.
- **Clocks.** The main station corrects for a receiver's clock being off.

### Set up the main station

```bash
python -m findmy_station receiver-key        # makes the key receivers use; prints it
```

or in the window under **Settings… > Sites > Make a new key** (or on the web
settings page, under Sites). The station's web page must be on (`--http
0.0.0.0:8090`), because receivers send to it. Give the main station's own site
a name there too (default **Main**). A running station picks up a new key
without a restart. A main station with no Bluetooth of its own (a server in a
cupboard) can run with `--no-local-scan`, or untick **Listen with this PC's
Bluetooth**.

The dashboard then shows each tag's **site** on its card and in the log, a **Sites** table (each receiver:
online or offline, when it was last heard from, tags there, readings received,
readings still waiting to be sent) and a filter for moves. Each tag's page
shows which sites hear it and how strongly.

### Set up a receiver

On each other PC, install the same way as above (Python, this folder, `pip
install -r requirements.txt`). No tags, no keys. Then:

```bash
python -m findmy_station receiver-setup      # asks for the main station's address, a site name and the key, and tests them
python -m findmy_station receiver            # run it
```

Or use the window, which does both and shows how it's going:

```bash
python -m findmy_station receiver-gui        # Windows without a console window: pythonw -m findmy_station receiver-gui
```

Each receiver needs its own site name. The main station's firewall must let
the receivers reach its web port.

A receiver as a Linux service (`/etc/systemd/system/beaconsentinel-receiver.service`,
after running `receiver-setup` as `YOUR_USER`):

```ini
[Unit]
Description=BeaconSentinel receiver
After=bluetooth.target network-online.target
Wants=bluetooth.target network-online.target

[Service]
User=YOUR_USER
WorkingDirectory=/opt/findmy-tracker
ExecStart=/opt/findmy-tracker/.venv/bin/python -m findmy_station receiver
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

On Windows, open the receiver window at sign-in: put a shortcut to
`pythonw -m findmy_station receiver-gui` (started in this folder) in the
Startup folder (Win+R, `shell:startup`).

### ESP32 boards as receivers

A small ESP32 board can take the place of a receiver PC. It listens over
Bluetooth, sends over Wi-Fi, and shows up under **Sites** like any other
receiver, with no change on the main station (0.3.0 or newer). It holds no tag
keys, and needs only USB power once it's set up.

Made for the **ESP32-C3 SuperMini Plus** (and the plain SuperMini). Classic
ESP32 and ESP32-S3 boards are included too; see "Other boards" below.

You need the main station's receiver key (`python -m findmy_station
receiver-key` on the station shows it) and its address on your network.

**1. Put the program on the board.** On a PC with Python, plug the board in with
a USB-C cable that carries data, then in this folder:

```bash
py -m pip install platformio             # once. Linux and Mac: python3 instead of py
cd esp32_receiver
py -m platformio run -t upload           # the first time also downloads the ESP32 tools
```

If it can't find or connect to the board: hold **BOOT**, press and release
**RESET** (**RST**), let go of BOOT, and run the last line again. Press RESET
when it's done.

**2. Set it up.** With the board still plugged in:

```bash
py -m platformio device monitor
```

Press Enter and answer five questions: the Wi-Fi name and password, the main
station's address (`192.168.1.10` is enough for the usual port 8090), a site
name for this board, and the receiver key. The password and key show as stars.
You should then see:

```
Connected to Wi-Fi "Home" as 192.168.1.57, signal -58 dBm.
The main station accepted this board as "Garage".
```

Ctrl+C closes the monitor. Move the board to its place on any USB charger; it
starts by itself.

**More boards:** repeat both steps with one board plugged in at a time, and
give each its own site name. Two boards with the same name would look like one.

In the monitor, `status` shows the signal and what's been heard and sent,
`setup` changes the settings (Enter keeps a saved answer) and `forget` erases
them.

The colour light on the Plus:

| light | meaning |
|---|---|
| blue | not set up yet |
| yellow | not on the Wi-Fi |
| red | on the Wi-Fi, but the main station isn't answering or refuses the board |
| short green flashes | sending; all is well |

Things to know:

- **2.4 GHz Wi-Fi only**, and on a network that can reach the main station
  (guest networks often can't). Use the station's IP address, and reserve it in
  your router so it doesn't change.
- **Antenna.** The Plus has a small antenna on the board and a socket for an
  external one. The external one usually does nothing until a solder pad next
  to the socket is changed; sellers differ, so check yours. Keep either away
  from metal. Some of these boards only join Wi-Fi at reduced power; the program
  tries that by itself.
- **One radio.** The chip shares it between Wi-Fi and Bluetooth, so a board
  misses more broadcasts than a PC. Tags broadcast at least every 2 seconds and
  the station waits 3 minutes before saying one has left, so that rarely shows.
- **When the station or Wi-Fi is away**, a board keeps up to 1,000 readings in
  memory, one per tracker every 30 seconds: close to an hour with 10 trackers
  around, counting strangers'. Then the oldest go. They're lost if the board
  loses power. A receiver PC keeps 7 days on disk.
- **Plain `http://` only**, so keep boards on your own network. For a place
  across the internet, use a receiver PC (below).
- **256-bit tags** aren't heard; the common 160-bit ones are.
- The Wi-Fi password and receiver key are stored on the board unencrypted.
  Type `forget` before you give one away; if one is stolen, make a new key with
  `receiver-key --new` and change the Wi-Fi password.

**Other boards:** `py -m platformio run -e esp32dev -t upload` for classic ESP32
boards, `-e esp32s3` for ESP32-S3 through its built-in USB port. They run the
same program without the light.

### Receivers over the internet

The receiver key travels with every request. On your own network that's fine;
between buildings over the internet, connect the PCs with a VPN (WireGuard,
Tailscale) or put the main station behind HTTPS (Caddy, nginx) and give
receivers the `https://` address. Don't open the main station's port to the
internet as plain HTTP.

## Limits, plainly

- **Your tags only, and only with their keys.** Without a key the station can
  see that *a* Find Hub tag is nearby, never *which* one across rotations.
- **Presence, not location.** It knows a tag is in Bluetooth range of this PC
  (typically 10–30 m indoors) and roughly how strong the signal is. It cannot
  say where a tag went; that needs Google's network and the Find Hub app.
- **Distance is rough.** Signal strength swings 10 dB with pockets, bodies and
  walls, about 2.5× in distance. The page shows bands ("very close", "in the
  room", "nearby", "edge of range") and a metre estimate to be read loosely.
- **"Left" is "not heard for `--away` seconds".** A tag in a metal box, a dead
  battery or a PC whose Bluetooth froze also looks like leaving. The time logged
  for a departure is when it was last heard.
- **256-bit tags** advertise with Bluetooth 5 extended advertising; the PC's
  adapter must support it to hear them. Most current tags use the 160-bit form.
- **Battery level** comes from the masked flags byte. Google publishes no test
  values for that step, so treat the battery reading as best effort.
- **Sites are "which PC hears it best", not a map.** Two receivers close
  together, or one with a better antenna, will take tags from each other. Space
  them out, and raise the switching margin if tags move back and forth.
- **Clock drift.** Matching allows about ±50 minutes and re-centres on every
  match, so a station that runs continuously stays in step. A tag that has been
  away for months may need `calibrate --tag NAME`.

## Other trackers

`scan` also lists Find Hub trackers that are not yours, by a short anonymous
identifier, and marks any that broadcast "separated from owner" (frame `0x41`),
which is what Android's unknown-tracker alerts look for. `run` keeps nothing
about other people's trackers unless you add `--log-others` (or tick **Also log
trackers that aren't yours** in the settings).

The log is on the web page `/others`: each identifier heard that day, from when
to when, its strongest signal, and whether it was separated from its owner.
Trackers change their identifier about every 17 minutes, so **one tracker shows
up as many rows**. The station doesn't try to work out which rows belong
together. A tag of yours whose clock hasn't been found yet is listed there too.
Entries are deleted with the other signal readings (`--keep-sightings-days`).

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest tests                  # window tests need a display; on a headless Linux box: xvfb-run python -m pytest tests
```

The tests cover the curve maths (checked against the `ecdsa` and
`cryptography` libraries), identifier generation and rotation, advertisement
parsing, flag decoding, matching with clock drift, calibration, the
arrive/leave logic, the SQLite log, the event hook, the web pages, login and
settings page, receivers and sites (strongest site, moves, offline catch-up,
the network link), the dashboard's cards and the page of other trackers, both windows, and the ESP32 receiver's program (run on the
PC against a real station; needs `g++`, otherwise skipped). They
cannot exercise a real Bluetooth radio, and Google publishes no official
identifier test values, so the first real check is your own tags: if
`calibrate` matches them, the identifier maths is right.

## Files

```
findmy_station/
  adparse.py     recognise Find Hub (0xFEAA) and Fast Pair (0xFE2C) adverts
  curves.py      secp160r1 / secp256r1 point maths (no extra dependency)
  eid.py         identifier, flags and clock search
  calibrate.py   find each tag's clock, using every CPU core
  tags.py        your tags and matching
  presence.py    arrived / left logic
  proximity.py   signal strength to distance bands
  station.py     ties it together
  scanner.py     Bluetooth input (bleak)
  receiver.py    a receiver at another site: listens, queues and sends to the main station
  storage.py     SQLite log, filters, stats, retention and CSV export
  web.py         dashboard, tag pages, other trackers, settings page, login and JSON API
  look.py        the pages' colours, icons and cards
  auth.py        password hashing, sign-in sessions and lockout
  webhook.py     pushes events to another system
  gui.py         desktop window (Tkinter)
  service.py     settings, background scanning and automatic calibration, shared by `run` and the window
  demo.py        simulated run
  cli.py         commands
esp32_receiver/
  platformio.ini board settings and versions
  src/core.h     recognises Find Hub adverts, queue, clock, JSON and setup questions
  src/main.cpp   Bluetooth, Wi-Fi, sending, the light and USB setup
tests/esp32_host/ stand-ins for the ESP32 libraries, used only by the tests
tools/
  export_keys.py run inside GoogleFindMyTools to export your tags' keys
```

## Security notes

- `tags.json` holds your tags' identity keys and `settings.json` holds the API
  token, webhook secret, receiver key and login hash. On a receiver,
  `receiver.json` holds the receiver key. All are written readable only by
  their owner. Don't commit them or share them: anyone with a tag's key can
  follow that tag. The included `.gitignore` leaves them out.
- The receiver key only lets a receiver send readings to the main station; it can't
  read the log or change anything. If a receiver is lost, make a new key with
  `receiver-key --new` and give it to the others.
- Found a security problem? Please report it privately to the maintainer
  rather than in a public issue.
