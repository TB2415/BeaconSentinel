"""How the web pages look: colours, icons and the small pieces they share.

Everything is inline (no fonts, scripts or pictures from elsewhere), so the
pages work on a network with no internet.  Text from tags, sites and the log
is escaped here; `icon` only ever draws the shapes below.
"""

from __future__ import annotations

import html
import re

STYLE = """:root{color-scheme:light dark;--bg:#f3f5f8;--panel:#fff;--text:#17212b;--muted:#566370;--line:#dbe1e8;
--accent:#1a5fb4;--here:#13663a;--here-bg:#d9f3e3;--away:#4b5763;--away-bg:#e6eaef;--warn:#844700;--warn-bg:#ffe8c4;
--bad:#ae231c;--bad-bg:#fde2e0;--shadow:0 1px 2px #17212b14,0 2px 8px #17212b0f}
@media (prefers-color-scheme:dark){:root{--bg:#0f1419;--panel:#1a2129;--text:#e6ebf0;--muted:#9ba8b5;--line:#2d3742;
--accent:#82b6ff;--here:#74dd98;--here-bg:#133821;--away:#b8c3ce;--away-bg:#2a333d;--warn:#ffc56b;--warn-bg:#42300f;
--bad:#ff9f96;--bad-bg:#481c1c;--shadow:none}}
*{box-sizing:border-box}
body{font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;margin:0;background:var(--bg);color:var(--text);line-height:1.45}
.bar{background:var(--panel);border-bottom:1px solid var(--line)}
.bar>div,main{max-width:72rem;margin:0 auto;padding:0 1.25rem}
.bar>div{display:flex;flex-wrap:wrap;align-items:center;gap:.25rem 1.5rem;min-height:3.5rem}
.brand{display:flex;align-items:center;gap:.5rem;font-weight:700;color:var(--text);text-decoration:none}
.brand svg{color:var(--accent)}
nav{display:flex;flex-wrap:wrap;align-items:center;gap:.25rem;flex:1}
nav a,nav button{display:block;font:inherit;padding:.45rem .7rem;border:0;border-radius:.5rem;background:none;color:var(--muted);text-decoration:none;cursor:pointer}
nav a:hover,nav button:hover{background:var(--away-bg);color:var(--text)}
nav a[aria-current]{color:var(--text);background:var(--away-bg);font-weight:600}
nav form{margin:0 0 0 auto}
main{padding-top:1.25rem;padding-bottom:3rem}
h2{font-size:1.3rem;margin:1.75rem 0 .75rem}h2:first-child{margin-top:.25rem}h3{font-size:1.1rem;margin:1.75rem 0 .75rem}
a{color:var(--accent)}
:focus-visible{outline:3px solid var(--accent);outline-offset:2px}
svg{flex:none;vertical-align:-.2em}
.muted{color:var(--muted)}.err{color:var(--bad)}.ok{color:var(--here)}
.note{background:var(--panel);border:1px solid var(--line);border-left:4px solid var(--accent);padding:.7rem 1rem;border-radius:.5rem}
.sum{margin:-.4rem 0 1rem;color:var(--muted)}
.pill{display:inline-block;padding:.12rem .6rem;border-radius:1rem;font-size:.875rem;font-weight:600;white-space:nowrap}
.pill svg{margin-right:.35rem}
.pill.here{color:var(--here);background:var(--here-bg)}.pill.away{color:var(--away);background:var(--away-bg)}
.pill.wait{color:var(--muted);border:1px dashed var(--muted)}
.pill.warn{color:var(--warn);background:var(--warn-bg)}.pill.bad{color:var(--bad);background:var(--bad-bg)}
.cards{list-style:none;margin:0;padding:0;display:grid;grid-template-columns:repeat(auto-fill,minmax(17rem,1fr));gap:1rem}
.cards li{display:flex}
.card{flex:1;min-width:0;padding:1rem;background:var(--panel);color:var(--text);
border:1px solid var(--line);border-radius:.9rem;box-shadow:var(--shadow);text-decoration:none}
.card:hover{border-color:var(--accent)}
.top{display:flex;align-items:flex-start;gap:.75rem}.top>span:last-child{flex:1;min-width:0}
.glyph{display:flex;align-items:center;justify-content:center;flex:none;width:2.9rem;height:2.9rem;border-radius:.75rem;color:var(--away);background:var(--away-bg)}
.here .glyph{color:var(--here);background:var(--here-bg)}
.wait .glyph{color:var(--muted);background:none;border:1px dashed var(--muted)}
.name{display:block;font-size:1.1rem;font-weight:700;line-height:1.25;overflow-wrap:anywhere;margin-bottom:.35rem}
.card .pill{margin:0 .3rem .25rem 0}
.facts{display:block;margin-top:.6rem;font-size:.925rem;color:var(--muted)}
.facts>span{display:block;padding:.12rem 0 .12rem 1.55rem;overflow-wrap:anywhere}.facts svg{margin-left:-1.55rem;margin-right:.55rem}
.facts b{color:var(--text);font-weight:600}
.head{display:flex;flex-wrap:wrap;align-items:center;gap:.75rem;margin:.5rem 0 1rem}.head h2{margin:0;overflow-wrap:anywhere;min-width:0}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:.9rem;box-shadow:var(--shadow);padding:.25rem 1rem;margin:0 0 1rem;overflow-x:auto}
.panel table{margin:0}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}
th,td{padding:.55rem .6rem;border-bottom:1px solid var(--line);text-align:left}
th:first-child,td:first-child{padding-left:0}th:last-child,td:last-child{padding-right:0}
.panel tr:last-child td{border-bottom:0}.t{white-space:nowrap}th{font-size:.85rem;font-weight:600;color:var(--muted)}
.id{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:.9em}
form{margin:.5rem 0 1rem}
.filters{display:flex;flex-wrap:wrap;align-items:center;gap:.5rem}
select,button,input{font:inherit;color:inherit}
select,main button,input[type=text],input[type=password]{padding:.4rem .6rem;border:1px solid var(--line);border-radius:.5rem;background:var(--panel);max-width:100%}
input[type=text],input[type=password]{border-color:var(--muted);width:22rem}
main button{cursor:pointer;font-weight:600}main button:hover{border-color:var(--accent)}
fieldset{background:var(--panel);border:1px solid var(--line);border-radius:.9rem;margin:0 0 1.2rem;padding:.6rem 1rem 1rem;min-width:0}
legend{float:left;width:100%;font-weight:600;padding:0}legend+*{clear:both}label{display:block;margin:.6rem 0 .2rem}
dl{display:grid;grid-template-columns:max-content minmax(0,1fr);gap:.5rem 1.5rem;margin:.75rem 0}dt{color:var(--muted)}dd{margin:0;overflow-wrap:anywhere}
.set button{margin-top:.3rem}
.days{display:flex;flex-wrap:wrap;align-items:center;gap:.5rem 1rem;margin:0 0 .75rem}
pre{background:var(--panel);border:1px solid var(--line);border-radius:.5rem;padding:.7rem 1rem;overflow-x:auto}
@media (max-width:40rem){
.bar>div,main{padding-left:1rem;padding-right:1rem}
.bar>div{padding-top:.6rem;padding-bottom:.5rem;position:relative}nav{flex-basis:100%;margin:0 -.7rem}
nav form{position:absolute;top:.2rem;right:.3rem}
.cards{grid-template-columns:minmax(0,1fr)}
.stack tr{display:flex;flex-wrap:wrap;gap:.1rem .9rem;padding:.65rem 0;border-bottom:1px solid var(--line)}
.stack tr.h{display:none}.stack tr:last-child{border-bottom:0}
.stack tr::after{content:"";order:3;flex:0 0 100%}
.stack td{padding:0;border:0;overflow-wrap:anywhere}.stack td:empty{display:none}
.stack .a{order:1;flex:1;min-width:0;font-weight:600}.stack .b{order:2}.stack .c{order:4;color:var(--muted);font-size:.925rem}
.t{white-space:normal}
td[data-l]::before{content:attr(data-l) ": "}
.set tr{display:block;padding:.65rem 0;border-bottom:1px solid var(--line)}.set tr.h{display:none}.set td{display:block;padding:.15rem 0;border:0}
}"""

# 24 x 24 outlines, drawn in the colour of the text around them
_SHAPES = {
    "tag": '<path d="M12 2.8a6.8 6.8 0 0 1 6.8 6.8c0 4.7-6.8 11.6-6.8 11.6S5.2 14.3 5.2 9.6A6.8 6.8 0 0 1 12 2.8z"/><circle cx="12" cy="9.6" r="2.4"/>',
    "key": '<circle cx="8" cy="16" r="4.5"/><path d="M11.3 12.7 20 4M16.5 7.5l2.8 2.8M14 10l2 2"/>',
    "bag": '<path d="M5 11a7 7 0 0 1 14 0v8.5a1.5 1.5 0 0 1-1.5 1.5h-11A1.5 1.5 0 0 1 5 19.5zM9 4.7V3.5A1.5 1.5 0 0 1 10.5 2h3A1.5 1.5 0 0 1 15 3.5v1.2M8.5 21v-6h7v6M9.5 10h5"/>',
    "wallet": '<path d="M4 7.5A2.5 2.5 0 0 1 6.5 5H18v3M4 7.5v10A2.5 2.5 0 0 0 6.5 20H20V8H4.5M20 12h-4a2 2 0 0 0 0 4h4"/>',
    "card": '<rect x="2.5" y="5" width="19" height="14" rx="2.5"/><path d="M2.5 10h19M6 15h4"/>',
    "car": '<path d="M4 17.5v-5l2.2-5.3A2 2 0 0 1 8 6h8a2 2 0 0 1 1.8 1.2L20 12.5v5zM4.2 12h15.6M6 17.5V20M18 17.5V20M7.5 14.8h1M15.5 14.8h1"/>',
    "laptop": '<rect x="4.5" y="5" width="15" height="10.5" rx="1.5"/><path d="M2 19h20"/>',
    "here": '<circle cx="12" cy="12" r="9.5"/><path d="m7.5 12.3 3.1 3.1 6-6.6"/>',
    "away": '<path d="M14 4h4.5A1.5 1.5 0 0 1 20 5.5v13a1.5 1.5 0 0 1-1.5 1.5H14M15 12H4M8 7.5 3.5 12 8 16.5"/>',
    "wait": '<circle cx="12" cy="12" r="9.5"/><path d="M12 6.5V12l3.8 2.3"/>',
    "arrived": '<path d="M10 4H5.5A1.5 1.5 0 0 0 4 5.5v13A1.5 1.5 0 0 0 5.5 20H10M21 12H10M14 7.5 9.5 12l4.5 4.5"/>',
    "left": '<path d="M10 4H5.5A1.5 1.5 0 0 0 4 5.5v13A1.5 1.5 0 0 0 5.5 20H10M9.5 12H21M16.5 7.5 21 12l-4.5 4.5"/>',
    "moved": '<path d="M4 8h15M15 4l4 4-4 4M20 16H5M9 12l-4 4 4 4"/>',
    "clock": '<circle cx="12" cy="12" r="9.5"/><path d="M12 6.5V12l3.8 2.3"/>',
    "site": '<path d="M12 13v8M8.5 21h7M8.3 13.2a5 5 0 1 1 7.4 0M5.3 16a9 9 0 1 1 13.4 0"/><circle cx="12" cy="10" r="1"/>',
    "offline": '<path d="M12 3 2.5 20h19zM12 9.5v5M12 17.2v.3"/>',
    "low": '<rect x="2" y="7" width="17" height="10" rx="2"/><path d="M22 10.5v3"/><path d="M5.5 10v4" stroke-width="3"/>',
    "critical": '<rect x="2" y="7" width="17" height="10" rx="2"/><path d="M22 10.5v3M10.5 9.3v3M10.5 14.6v.2"/>',
    "alone": '<path d="M9.5 14.5 7 17a3.5 3.5 0 0 1-5-5l2.5-2.5M14.5 9.5 17 7a3.5 3.5 0 0 1 5 5l-2.5 2.5M8 3v3M3 8h3M16 21v-3M21 16h-3"/>',
    "owner": '<circle cx="12" cy="8" r="4"/><path d="M4.5 20.5a7.5 7.5 0 0 1 15 0"/>',
    "beacon": '<circle cx="12" cy="12" r="2.5" fill="currentColor"/><path d="M7.4 16.6a6.5 6.5 0 0 1 0-9.2M16.6 7.4a6.5 6.5 0 0 1 0 9.2M4.2 19.8a11 11 0 0 1 0-15.6M19.8 4.2a11 11 0 0 1 0 15.6"/>',
}

FAVICON = ("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' "
           "stroke='%233584e4' stroke-width='2.2' stroke-linecap='round'%3E%3Ccircle cx='12' cy='12' r='2.5' "
           "fill='%233584e4'/%3E%3Cpath d='M7.4 16.6a6.5 6.5 0 0 1 0-9.2M16.6 7.4a6.5 6.5 0 0 1 0 9.2M4.2 19.8a11 11 "
           "0 0 1 0-15.6M19.8 4.2a11 11 0 0 1 0 15.6'/%3E%3C/svg%3E")


def icon(name: str, size: int = 16) -> str:
    """A small picture.  Always next to words, so screen readers skip it."""
    return (f'<svg width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
            f'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{_SHAPES[name]}</svg>')


def bars(level: int, size: int = 16) -> str:
    """Signal strength, 1 to 4 bars."""
    out = "".join(f'<rect x="{2 + 5.5 * i:g}" y="{16 - 4.5 * i:g}" width="3.5" height="{6 + 4.5 * i:g}" rx="1"'
                  + ("" if i < level else ' fill-opacity="0.25"') + "/>" for i in range(4))
    return f'<svg width="{size}" height="{size}" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">{out}</svg>'


BARS = {"very close": 4, "in the room": 3, "nearby": 2, "edge of range": 1}

# A tag's picture is picked from words in its name; anything else is a plain tag.
_BY_NAME = [
    ("key", r"keys?|keychain|keyring|fob"),
    ("laptop", r"laptop|macbook|notebook|chromebook"),
    ("bag", r"bag|bags|backpack|rucksack|purse|suitcase|luggage|handbag|tote|briefcase"),
    ("wallet", r"wallet|billfold"),
    ("card", r"card|cards|badge|passport"),
    ("car", r"car|truck|van|suv|jeep|vehicle"),
]
_BY_NAME = [(k, re.compile(rf"(?<![^\W\d_])(?:{p})(?![^\W\d_])", re.I)) for k, p in _BY_NAME]


def tag_icon(name: str, size: int = 26) -> str:
    """The last word that means something wins: a "Laptop bag" is a bag."""
    best, at = "tag", -1
    for kind, pattern in _BY_NAME:
        for m in pattern.finditer(name):
            if m.start() > at:
                best, at = kind, m.start()
    return icon(best, size)


def pill(kind: str, icon_name: str, text: str) -> str:
    return f'<span class="pill {kind}">{icon(icon_name)}{html.escape(text)}</span>'


def battery_pill(level: str | None) -> str:
    """Only when a tag says its battery is low; nothing otherwise."""
    if level == "low":
        return pill("warn", "low", "Low battery")
    if level == "critical":
        return pill("bad", "critical", "Battery critical")
    return ""


def event_pill(event: str) -> str:
    kind = {"arrived": "here", "left": "away"}.get(event, "wait")
    return pill(kind, event if event in ("arrived", "left", "moved") else "clock", event)


def owner_pill(separated: bool) -> str:
    return pill("warn", "alone", "Separated from owner") if separated else pill("away", "owner", "Normal")


def span(seconds: float) -> str:
    """How long, for people: 2 h 42 min."""
    m = int(max(0, seconds)) // 60
    if m < 1:
        return "under a minute"
    d, h, m = m // 1440, m // 60 % 24, m % 60
    if d:
        return f"{d} d {h} h" if h else f"{d} d"
    if h:
        return f"{h} h {m} min" if m else f"{h} h"
    return f"{m} min"
