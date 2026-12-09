#!/usr/bin/env python3
"""
mock_usb_reading.py - stands in for usb-reading.py when you're away from the rig.

Serves the same endpoints and JSON shapes as usb-reading.py on port 8000, with
a simulated hand crank: speed wanders around ~80 rev/min with a pulse on each
stroke, and every ~26 s it slows below the dropout threshold so the phone
detaches and re-enumerates, like the real dropouts. Every 70 s the crank stops
for 8 s (--stop-every / --stop-for), which ends the dashboard session.

    python3 mock_usb_reading.py            # then run energy_bridge.py --simulate-battery
"""
import argparse
import collections
import json
import math
import random
import threading
import time

from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from urllib.parse import urlparse, parse_qs

ANDROID = {"id": "1-5", "bus": 1, "address": 5, "vendor_id": "04e8", "product_id": "6860",
           "device_class": 0, "is_hub": False, "manufacturer": "SAMSUNG", "product": "SAMSUNG_Android",
           "serial": "R58N123ABC"}
HUB = {"id": "1-2", "bus": 1, "address": 2, "vendor_id": "0424", "product_id": "9514",
       "device_class": 9, "is_hub": True, "manufacturer": None, "product": None, "serial": None}
PHONE = {"id": "1-5", "bus": 1, "address": 5, "vendor_id": "05ac", "product_id": "12a8",
         "device_class": 0, "is_hub": False, "manufacturer": "Apple Inc.", "product": "iPhone",
         "serial": "00008101000A1D2E3F4G5H6I"}


class Sim(threading.Thread):
    def __init__(self, record_interval, stop_every=70.0, stop_for=8.0, phone=None):
        self.phone = phone or PHONE
        threading.Thread.__init__(self, daemon=True)
        self.stop_every, self.stop_for = stop_every, stop_for
        self.lock = threading.Lock()
        self.record_interval = record_interval
        self.history = collections.deque(maxlen=7200)
        self.events = collections.deque(maxlen=500)
        self.current = None
        self.devices = {"hub": dict(HUB, first_seen=time.time())}
        self.start_t = time.time()

    def run(self):
        ang, revs, low_for, next_rec = 0.0, 0.0, 0.0, time.time()
        dt = 0.02
        while True:
            now = time.time()
            t = now - self.start_t
            effort = 82 + 18 * math.sin(t / 6.3) + 8 * math.sin(t / 2.1 + 1)
            if (t % 26) > 22:
                effort *= 0.42
            if self.stop_every and (t % self.stop_every) > self.stop_every - self.stop_for:
                effort = 0.0   # crank let go: a full stop
            rpm = 0.0 if effort == 0 else max(0.0, effort + 10 * math.sin(2 * math.radians(ang)) + (random.random() - .5) * 4)
            step = rpm * 6 * dt
            ang = (ang + step) % 360
            revs += step / 360
            low_for = low_for + dt if rpm < 45 else 0.0
            with self.lock:
                attached = "phone" in self.devices
                if attached and low_for > 0.4:
                    info = self.devices.pop("phone")
                    self.events.append({"t": round(now, 3), "type": "disconnected", "device": info})
                elif not attached and rpm > 58:
                    info = dict(self.phone, first_seen=round(now, 3))
                    self.devices["phone"] = info
                    self.events.append({"t": round(now, 3), "type": "connected", "device": info})
                if now >= next_rec:
                    raw = int(ang / 360 * 4096) % 4096
                    s = {"t": round(now, 3), "angle": round(raw * 360.0 / 4096, 2), "raw": raw,
                         "rpm": round(rpm, 2), "total_revs": round(revs, 3), "magnet": "ok", "agc": 128}
                    self.current = s
                    self.history.append(s)
                    next_rec = now + self.record_interval
            time.sleep(dt)


class Server(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_handler(sim):
    def q(query, name, cast):
        v = query.get(name)
        return cast(v[0]) if v and v[0] != "" else None

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, payload, status=200):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urlparse(self.path)
            path, query, now = u.path.rstrip("/"), parse_qs(u.query), time.time()
            with sim.lock:
                hist = list(sim.history)
                devs = sorted(sim.devices.values(), key=lambda d: d["first_seen"])
                events = list(sim.events)
                current = sim.current
            as5600 = {"connected": True, "bus": 1, "address": "0x36", "error": None,
                      "current": current, "record_interval": sim.record_interval,
                      "history_length": len(hist), "history_capacity": sim.history.maxlen}
            usb = {"last_scan": round(now, 3), "error": None, "count": len(devs), "devices": devs}
            if path == "/api/as5600/history":
                since, secs, limit = q(query, "since", float), q(query, "seconds", float), q(query, "limit", int)
                if secs is not None:
                    since = max(since or 0, now - secs)
                if since is not None:
                    hist = [s for s in hist if s["t"] > since]
                if limit is not None:
                    hist = hist[-limit:] if limit else []
                self._json({"time": round(now, 3), "record_interval": sim.record_interval,
                            "count": len(hist), "samples": hist})
            elif path == "/api/as5600":
                self._json(as5600)
            elif path == "/api/usb":
                self._json(usb)
            elif path == "/api/usb/events":
                self._json({"time": round(now, 3), "count": len(events), "events": events})
            elif path == "/api/status":
                self._json({"time": round(now, 3), "uptime": round(now - sim.start_t, 1),
                            "as5600": as5600, "usb": usb})
            elif path == "/api/health":
                self._json({"ok": True, "time": round(now, 3)})
            else:
                self._json({"error": "not found"}, 404)
    return H


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--record-interval", type=float, default=0.5)
    ap.add_argument("--stop-every", type=float, default=70.0,
                    help="seconds between full stops of the crank (0 = never stop)")
    ap.add_argument("--stop-for", type=float, default=8.0, help="length of each stop, seconds")
    ap.add_argument("--phone", choices=["iphone", "android"], default="iphone",
                    help="which kind of phone the simulated cable has plugged in")
    a = ap.parse_args()
    sim = Sim(a.record_interval, a.stop_every, a.stop_for, ANDROID if a.phone == "android" else PHONE)
    sim.start()
    srv = Server(("0.0.0.0", a.port), make_handler(sim))
    print("Mock usb-reading on http://0.0.0.0:{0}/api".format(a.port))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
