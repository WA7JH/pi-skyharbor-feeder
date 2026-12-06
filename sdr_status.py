#!/usr/bin/env python3
"""SkyHarbor status page - shows which RTL-SDR dongles are plugged in and receiving.

Part of Pi SkyHarbor Feeder: https://github.com/WA7JH/pi-skyharbor-feeder

Open http://<pi-address>:8095 on a phone. Refreshes every 2 seconds.
Uses only the Python standard library.
"""
import collections
import glob
import json
import os
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8095
VERSION = "1.1.1"

# One entry per dongle, matched by the serial number written to its EEPROM.
# The installer writes /opt/sdr-status/dongles.json; these are the defaults.
DONGLES = [
    {"serial": "00001090", "name": "ADS-B", "band": "1090 MHz",
     "service": "dump1090-fa", "feed_port": 30003, "quiet_after": 30,
     "aircraft_json": "/run/dump1090-fa/aircraft.json"},
    {"serial": "00000162", "name": "AIS", "band": "162 MHz marine VHF",
     "service": "ais-catcher", "feed_port": 10110, "quiet_after": 180,
     "aircraft_json": None},
]
try:
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "dongles.json")) as _f:
        DONGLES = json.load(_f)
except (OSError, ValueError):
    pass
RTL_IDS = {("0bda", "2838"), ("0bda", "2832")}

lock = threading.Lock()
stamps = {d["serial"]: collections.deque() for d in DONGLES}
# UAT only: ground-station uplinks ("+" lines) and aircraft downlinks ("-" lines).
up_stamps = {d["serial"]: collections.deque() for d in DONGLES}
down_stamps = {d["serial"]: collections.deque() for d in DONGLES}
last_msg = {d["serial"]: 0.0 for d in DONGLES}


def is_uat(d):
    return d.get("service") == "dump978-fa"


def listen(d):
    """Stay connected to the decoder's output port and count message lines."""
    s = d["serial"]
    uat = is_uat(d)
    while True:
        try:
            with socket.create_connection(("127.0.0.1", d["feed_port"]), timeout=10) as c:
                c.settimeout(600)
                buf = b""
                while True:
                    data = c.recv(65536)
                    if not data:
                        break
                    buf += data
                    lines = buf.split(b"\n")
                    buf = lines.pop()
                    n = up = down = 0
                    for line in lines:
                        line = line.strip()
                        # Skip blanks, and for UAT the "!" status line dump978-fa sends on
                        # connect. (AIS NMEA sentences also start with "!", so only for UAT.)
                        if not line or (uat and line.startswith(b"!")):
                            continue
                        n += 1
                        if uat:
                            if line.startswith(b"+"):
                                up += 1
                            elif line.startswith(b"-"):
                                down += 1
                    if n:
                        now = time.time()
                        with lock:
                            stamps[s].extend([now] * n)
                            up_stamps[s].extend([now] * up)
                            down_stamps[s].extend([now] * down)
                            last_msg[s] = now
        except OSError:
            pass
        time.sleep(3)


def read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def usb_dongles():
    found = {}
    for dev in glob.glob("/sys/bus/usb/devices/*"):
        if (read(dev + "/idVendor"), read(dev + "/idProduct")) in RTL_IDS:
            found[read(dev + "/serial")] = {
                "usb_port": os.path.basename(dev),
                "product": read(dev + "/product"),
            }
    return found


def service_state(name):
    want = {"dump1090-fa": "dump1090-fa", "ais-catcher": "AIS-catcher"}.get(name, name)
    for c in glob.glob("/proc/[0-9]*/comm"):
        if read(c) == want:
            return "active"
    return "not running"


def aircraft_counts(path):
    try:
        with open(path) as f:
            ac = json.load(f).get("aircraft", [])
        return len(ac), sum(1 for a in ac if "lat" in a)
    except Exception:
        return None


def status():
    now = time.time()
    usb = usb_dongles()
    cards = []
    for d in DONGLES:
        s = d["serial"]
        with lock:
            for dq in (stamps[s], up_stamps[s], down_stamps[s]):
                while dq and dq[0] < now - 60:
                    dq.popleft()
            q = stamps[s]
            per_min = len(q)
            up_min, down_min = len(up_stamps[s]), len(down_stamps[s])
            per_10s = sum(1 for t in q if t >= now - 10)
            last = last_msg[s]
        u = usb.get(s)
        svc = service_state(d["service"])
        age = round(now - last) if last else None
        if not u:
            state, label = "red", "UNPLUGGED"
        elif svc != "active":
            state, label = "amber", "PLUGGED IN - service " + svc
        elif age is not None and age <= d["quiet_after"]:
            state, label = "green", "RECEIVING"
        else:
            state, label = "amber", "PLUGGED IN - no signal"
        card = {"name": d["name"], "band": d["band"], "serial": s,
                "state": state, "label": label, "service": d["service"],
                "service_state": svc, "usb_port": u["usb_port"] if u else None,
                "per_min": per_min, "per_10s": per_10s, "last_age": age}
        if is_uat(d):
            card["uplinks_per_min"], card["downlinks_per_min"] = up_min, down_min
        if d["aircraft_json"] and u:
            c = aircraft_counts(d["aircraft_json"])
            if c:
                card["aircraft"], card["with_pos"] = c
        cards.append(card)
    known = {d["serial"] for d in DONGLES}
    others = [{"serial": k or "(none)", **v} for k, v in usb.items() if k not in known]
    return {"host": socket.gethostname(), "time": time.strftime("%H:%M:%S"), "version": VERSION,
            "dongles": cards, "others": others}


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Pi SkyHarbor status</title>
<style>
:root{--bg:#14181d;--card:#1f252c;--txt:#e8ecf0;--dim:#93a0ad;
--green:#2fb35a;--amber:#e0a020;--red:#d9443a}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--txt);
font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
header{padding:14px 16px 4px;display:flex;justify-content:space-between;align-items:baseline}
h1{font-size:20px;margin:0}
.ver{font-size:13px;color:var(--dim);font-weight:400}
footer{padding:0 16px 20px;color:var(--dim);font-size:12px}
#meta{color:var(--dim);font-size:13px}
main{padding:8px 12px 24px;display:grid;gap:12px;
grid-template-columns:repeat(auto-fit,minmax(300px,1fr))}
.card{background:var(--card);border-radius:12px;overflow:hidden;border:2px solid transparent}
.card.green{border-color:var(--green)}.card.amber{border-color:var(--amber)}.card.red{border-color:var(--red)}
.state{padding:14px 16px;font-size:24px;font-weight:700;letter-spacing:.5px}
.green .state{background:var(--green);color:#06210f}
.amber .state{background:var(--amber);color:#2a1d00}
.red .state{background:var(--red);color:#fff}
.body{padding:12px 16px 16px}
.title{font-size:22px;font-weight:700}
.band{color:var(--dim);font-size:14px;margin-bottom:10px}
.big{font-size:40px;font-weight:700;line-height:1.1;font-variant-numeric:tabular-nums}
.unit{font-size:15px;color:var(--dim);font-weight:400}
.row{display:flex;justify-content:space-between;padding:6px 0;
border-top:1px solid #2c343d;font-size:15px}
.row span:first-child{color:var(--dim)}
.mono{font-family:ui-monospace,Consolas,monospace}
.pulse{animation:p 1s ease-out}
@keyframes p{from{background:#3a4a3a}to{background:transparent}}
#others{padding:0 16px 16px;color:var(--amber)}
#err{display:none;margin:12px;padding:12px;border-radius:8px;background:var(--red);color:#fff;font-weight:700}
</style></head><body>
<header><h1>Pi SkyHarbor <span class="ver">__VERSION__</span></h1><span id="meta"></span></header>
<div id="err">Lost contact with the Pi - retrying...</div>
<main id="cards"></main>
<div id="others"></div>
<footer>Pi SkyHarbor Feeder · Imagined by WA7JH · Built by Claude</footer>
<script>
const prev = {};
function esc(s){return String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
function ago(a){if(a===null)return 'never';if(a<60)return a+' s ago';
 if(a<3600)return Math.floor(a/60)+' min ago';return Math.floor(a/3600)+' h ago'}
function render(j){
 document.getElementById('meta').textContent=j.host+' · '+j.time;
 const m=document.getElementById('cards');
 m.innerHTML=j.dongles.map(d=>{
  let extra='';
  if(d.uplinks_per_min!==undefined) extra+=`<div class="row"><span>Ground stations (last min)</span><span>${d.uplinks_per_min} msgs</span></div><div class="row"><span>Aircraft msgs (last min)</span><span>${d.downlinks_per_min} msgs</span></div>`;
  if(d.aircraft!==undefined) extra+=`<div class="row"><span>Aircraft (with position)</span><span>${d.aircraft} (${d.with_pos})</span></div>`;
  const flash = prev[d.serial]!==undefined && d.per_10s>0 && d.last_age!==null && d.last_age<=2 ? ' pulse':'';
  return `<div class="card ${d.state}">
   <div class="state">${esc(d.label)}</div>
   <div class="body${flash}">
    <div class="title">${esc(d.name)}</div><div class="band">${esc(d.band)}</div>
    <div class="big">${d.per_min} <span class="unit">msgs / min</span></div>
    <div class="row"><span>Last 10 seconds</span><span>${d.per_10s} msgs</span></div>
    <div class="row"><span>Last message</span><span>${ago(d.last_age)}</span></div>
    ${extra}
    <div class="row"><span>Serial</span><span class="mono">${esc(d.serial)}</span></div>
    <div class="row"><span>USB port</span><span class="mono">${d.usb_port?esc(d.usb_port):'-'}</span></div>
    <div class="row"><span>Service</span><span>${esc(d.service)}: ${esc(d.service_state)}</span></div>
   </div></div>`}).join('');
 j.dongles.forEach(d=>prev[d.serial]=d.per_min);
 const o=document.getElementById('others');
 o.innerHTML=j.others.length?'Other SDRs detected: '+j.others.map(x=>`<span class="mono">${esc(x.serial)}</span> on USB ${esc(x.usb_port)}`).join(', '):'';
}
async function tick(){
 try{const r=await fetch('status.json',{cache:'no-store'});
  render(await r.json());document.getElementById('err').style.display='none'}
 catch(e){document.getElementById('err').style.display='block'}
}
tick();setInterval(tick,2000);
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/status.json"):
            body = json.dumps(status()).encode()
            ctype = "application/json"
        elif self.path in ("/", "/index.html"):
            body = PAGE.replace("__VERSION__", VERSION).encode()
            ctype = "text/html; charset=utf-8"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    for d in DONGLES:
        threading.Thread(target=listen, args=(d,), daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
