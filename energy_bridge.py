#!/usr/bin/env python3
"""
energy_bridge.py - turns usb-reading.py's raw API into the crank-monitor dashboard.

usb-reading.py stays as it is: it reads the AS5600 and scans USB, and serves
/api/as5600/history and /api/usb on port 8000. This bridge polls those
endpoints and adds what the dashboard needs on top:

  - power delivered to the USB load (estimated from RPM - see power.py)
  - session energy (mWh) and elapsed time
  - the plugged-in device's identity and battery level (see battery.py)
  - the projected charge over the next N minutes at the recent mean power

It serves one endpoint, /api/dashboard, plus the web/ front-end, so the page
and its data come from the same origin.

Run (on the Pi, with usb-reading.py already running):
    python3 energy_bridge.py                 # http://<pi-ip>:8080
    python3 energy_bridge.py --simulate-battery   # no phone query; for testing

Endpoints:
    GET  /api/dashboard        everything the page draws
    POST /api/session/reset    zero energy and elapsed time
    GET  /                     the dashboard (web/index.html)
"""
import argparse
import collections
import json
import mimetypes
import os
import signal
import sys
import threading
import time

from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from urllib.parse import urlparse, parse_qs
from urllib.request import urlopen

import battery as battery_mod
from power import make_power
from device_log import DeviceLog, new_log_path

HERE = os.path.dirname(os.path.abspath(__file__))


def _strip_json_extras(text):
    """Drop // and # comments and trailing commas, which hand-edited config
    files often pick up. Text inside strings is left alone, and newlines are
    kept so line numbers in error messages still match the file."""
    out = []
    i, n = 0, len(text)
    in_str = False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if c == '"':
                in_str = False
            i += 1
            continue
        if c == '"':
            in_str = True
        elif c == "#" or text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        elif c in "}]":
            # Remove a comma left dangling before this closing bracket.
            k = len(out) - 1
            while k >= 0 and out[k] in " \t\r\n":
                k -= 1
            if k >= 0 and out[k] == ",":
                del out[k]
        out.append(c)
        i += 1
    return "".join(out)


def load_json(path):
    # Explicit UTF-8: Python 3.5 on the Pi otherwise uses the locale's encoding.
    # utf-8-sig also skips a byte-order mark some editors add.
    with open(path, encoding="utf-8-sig") as f:
        text = f.read()
    try:
        return json.loads(_strip_json_extras(text))
    except ValueError as e:
        lineno = getattr(e, "lineno", None)
        colno = getattr(e, "colno", None)
        msg = "ERROR: {0} is not valid JSON: {1}".format(path, getattr(e, "msg", e))
        if lineno:
            lines = text.splitlines()
            bad = lines[lineno - 1] if lineno <= len(lines) else ""
            msg += "\n  line {0}: {1}\n  {2}^".format(
                lineno, bad, " " * (len("line {0}: ".format(lineno)) + max(colno - 1, 0)))
            msg += ("\n  Values must be plain JSON: numbers like 0.5 (not .5 or +5), "
                    "true/false/null, and \"quoted strings\".")
        raise SystemExit(msg)


def fetch_json(url, timeout=2.0):
    with urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


# ---------------------------------------------------------------------------
# Data sources
# ---------------------------------------------------------------------------
class HTTPReader(object):
    """Reads sensor/USB data from a running reader script's JSON API."""

    def __init__(self, url):
        self.url = url.rstrip("/")

    def describe(self):
        return self.url

    def usb(self):
        return fetch_json(self.url + "/api/usb")

    def sensor(self):
        return fetch_json(self.url + "/api/as5600")

    def history(self, since):
        return fetch_json("{0}/api/as5600/history?since={1}".format(self.url, since)).get("samples", [])


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------
class Bridge(object):
    def __init__(self, cfg, devices, simulate_battery, source=None):
        """source: anything with usb(), sensor(), history(since) and describe().
        Defaults to the HTTP API at cfg["reader_url"]."""
        self.cfg = cfg
        self.devices = devices
        self.source = source or HTTPReader(cfg["reader_url"])
        self.reader = self.source.describe()
        self.window = float(cfg.get("window_seconds", 30))
        self.power = make_power(cfg.get("power", {}))
        bcfg = cfg.get("battery", {})
        self.batt_source = "simulated" if simulate_battery else bcfg.get("source", "auto")
        self.batt_interval = float(bcfg.get("interval", 15))
        self.charge_eff = float(bcfg.get("charge_efficiency", 0.85))
        self.horizon = float(bcfg.get("projection_minutes", 30))
        self.sim_start = float(bcfg.get("simulated_start_percent", 42.0))
        self.ignore = set(v.lower() for v in cfg.get("usb_ignore_vendors", []))

        # A new device log for every run of the program.
        lcfg = cfg.get("device_log", {})
        log_dir = lcfg.get("folder", "logs")
        if not os.path.isabs(log_dir):
            log_dir = os.path.join(HERE, log_dir)
        self.log = DeviceLog(new_log_path(log_dir), lcfg.get("rejoin_seconds", 5))
        print("Device log: " + self.log.path)

        # A session runs while the crank turns. It starts on the first sample at
        # or above idle_rpm and ends once the crank has been below it for
        # idle_seconds; then the clock and session energy reset to zero.
        self.idle_rpm = float(cfg.get("idle_rpm", 3))
        self.idle_seconds = float(cfg.get("idle_seconds", 3))

        self.lock = threading.Lock()
        self.samples = collections.deque()  # {t, rpm, w}
        self.sensor = {"connected": False, "address": None, "error": None, "current": None}
        self.reader_ok = False
        self.reader_error = "not polled yet"
        self.last_t = 0.0
        self.last_power = {"w": 0.0, "vbus": None, "ma": None, "measured": self.power.measured,
                           "reason": "no data yet"}
        self.device = None          # device enumerated right now
        self.held = None            # device shown on the page; kept through dropouts
        self.batt = None            # last battery reading
        self.batt_error = None      # why the last battery query failed, if it did
        self.batt_retry = float(bcfg.get("retry_interval", 2))
        self.auth_ready = False     # phone paired (iPhone) / authorized (Android)
        self.batt_kick = False      # read the battery now, not on the next timer
        self._batt_busy = False
        self.total_mwh = 0.0        # all energy delivered since start (for battery maths)
        self.batt_energy_mark = 0.0  # total_mwh when battery % last changed
        self.active = False
        self.started = None
        self.last_moving = 0.0
        self.energy_mwh = 0.0
        if self.batt_source == "simulated":
            self.batt = {"percent": self.sim_start, "charging": True,
                         "product_type": None, "source": "simulated", "updated": time.time()}

    # -- session -------------------------------------------------------------
    def _end_session(self):
        """Crank stopped: zero the clock and energy, and drop a held device
        that is no longer plugged in. Caller holds the lock."""
        self.active = False
        self.started = None
        self.energy_mwh = 0.0
        self.held = self.device
        if self.held is None:
            self.auth_ready = False
            self.batt_error = None
            if self.batt_source != "simulated":
                self.batt = None

    def reset_session(self):
        with self.lock:
            self._end_session()

    # -- polling -------------------------------------------------------------
    def _pick_device(self, usb_snapshot):
        for d in usb_snapshot.get("devices", []):
            if d.get("is_hub") or d.get("vendor_id", "").lower() in self.ignore:
                continue
            return d
        return None

    @staticmethod
    def _same_device(a, b):
        # Not by bus address: that changes every time the phone re-enumerates.
        key = lambda d: (d.get("vendor_id"), d.get("product_id"), d.get("serial"))
        return key(a) == key(b)

    def poll_usb(self):
        snap = self.source.usb()
        dev = self._pick_device(snap)
        with self.lock:
            if dev is not None:
                if self.held is None or not self._same_device(dev, self.held):
                    # A phone we haven't paired with in this run: start over.
                    if self.batt_source != "simulated":
                        self.batt = None
                    self.auth_ready = False
                    self.batt_error = None
                if self.device is None:
                    self.batt_kick = True   # just plugged in (or back after a dropout)
                self.held = dev
            elif not self.active:
                # Unplugged while the crank is still: nothing to hold on to.
                self.held = None
                self.auth_ready = False
                self.batt_error = None
                if self.batt_source != "simulated":
                    self.batt = None
            # Unplugged while cranking (a dropout): keep showing the held device.
            self.device = dev
            name = self._device_name(dev, self.batt) if dev is not None else None
        self.log.seen(dev, name, dev and "{0}:{1}".format(dev["vendor_id"], dev["product_id"]))

    def poll_sensor(self):
        since = self.last_t or (time.time() - self.window)
        samples = self.source.history(since)
        snap = self.source.sensor()
        new = []
        for s in samples:
            rpm = abs(s.get("rpm") or 0.0)
            p = self.power.read(rpm)
            new.append((s, rpm, p))
        with self.lock:
            attached = self.device is not None
            for s, rpm, p in new:
                if rpm >= self.idle_rpm:
                    if not self.active:
                        self.active = True
                        self.started = s["t"]
                        self.energy_mwh = 0.0
                    self.last_moving = s["t"]
                elif self.active and s["t"] - self.last_moving >= self.idle_seconds:
                    self._end_session()
                if self.last_t:
                    dt = min(2.0, max(0.0, s["t"] - self.last_t))   # ignore long gaps
                    e = p["w"] * dt / 3.6
                    self.total_mwh += e
                    if self.active:
                        self.energy_mwh += e
                    if attached:
                        self.log.sample(s["t"], rpm, dt, e, charging=rpm >= self.idle_rpm)
                self.last_t = s["t"]
                self.samples.append({"t": s["t"], "rpm": round(rpm, 2), "w": round(p["w"], 4)})
                if p.get("reason") != self.last_power.get("reason"):
                    print("Power: " + ("{0} - 0 W".format(p["reason"]) if p.get("reason")
                                       else "delivering power again"))
                self.last_power = p
            # No samples at all (sensor unplugged) also counts as stopped.
            if self.active and time.time() - self.last_moving >= self.idle_seconds + 2:
                self._end_session()
            cutoff = time.time() - self.window - 2
            while self.samples and self.samples[0]["t"] < cutoff:
                self.samples.popleft()
            self.sensor = {
                "connected": snap.get("connected", False),
                "address": snap.get("address"),
                "error": snap.get("error"),
                "current": snap.get("current"),
            }

    def _set_batt_error(self, error):
        """Caller holds the lock. Logs only when the message changes."""
        if error != self.batt_error:
            print("Battery: " + (error or "reading"))
        self.batt_error = error

    def poll_battery(self):
        with self.lock:
            dev = self.device
            ready = self.auth_ready
        if self.batt_source == "simulated" or dev is None:
            return   # during a dropout the last reading is kept

        # 1. Pair (iPhone) or wait for "Allow USB debugging" (Android).
        if not ready:
            ready, msg = battery_mod.prepare(self.batt_source, dev.get("vendor_id"))
            with self.lock:
                if self.device is None or not self._same_device(dev, self.device):
                    return   # phone changed while we were pairing
                self.auth_ready = ready
                if not ready:
                    self._set_batt_error(msg)
                    return
                print("Battery: phone paired/authorized")

        # 2. Read the battery.
        reading, error = battery_mod.read_battery(self.batt_source, dev.get("vendor_id"))
        with self.lock:
            self._set_batt_error(error)
            if reading is None:
                low = (error or "").lower()
                if "pair" in low or "trust" in low or "allowed" in low or "locked" in low:
                    self.auth_ready = False   # pairing was lost; redo it
                # Keep the last good reading (shown as stale) rather than blanking
                # the bar on one failed query; it's cleared when the device goes.
                return
            reading["updated"] = time.time()
            if self.batt is None or reading["percent"] != self.batt["percent"]:
                self.batt_energy_mark = self.total_mwh
            self.batt = reading

    def run_forever(self):
        poll = float(self.cfg.get("poll_interval", 0.5))
        usb_every = float(self.cfg.get("usb_interval", 1.0))
        threading.Thread(target=battery_mod.start_services, args=(self.batt_source,),
                         daemon=True).start()
        next_usb = next_batt = 0.0
        while True:
            now = time.time()
            try:
                if now >= next_usb:
                    self.poll_usb()
                    next_usb = now + usb_every
                self.poll_sensor()
                with self.lock:
                    self.reader_ok, self.reader_error = True, None
            except Exception as e:
                with self.lock:
                    if self.reader_ok or self.reader_error != str(e):
                        print("Data source error ({0}): {1}".format(self.reader, e))
                    self.reader_ok, self.reader_error = False, str(e)

            # Battery: right away when a phone is plugged in, every few seconds
            # until it's paired and read, then at the normal interval. Only one
            # battery thread runs at a time (pairing commands can be slow).
            with self.lock:
                due = not self._batt_busy and (self.batt_kick or now >= next_batt)
                if due:
                    settled = self.auth_ready and self.batt is not None and not self.batt_error
                    next_batt = now + (self.batt_interval if settled else self.batt_retry)
                    self.batt_kick = False
                    self._batt_busy = True
            if due:
                threading.Thread(target=self._safe_battery, daemon=True).start()
            self.log.flush()
            time.sleep(poll)

    def _safe_battery(self):
        try:
            self.poll_battery()
        except Exception as e:
            print("Battery read failed: {0}".format(e))
        finally:
            with self.lock:
                self._batt_busy = False

    # -- output --------------------------------------------------------------
    def _spec(self, dev, product_type):
        keys = [product_type]
        if dev:
            keys.append("{0}:{1}".format(dev["vendor_id"], dev["product_id"]))
        for k in keys:
            if k and k in self.devices:
                return self.devices[k]
        return self.devices.get("_default", {})

    def _device_name(self, dev, batt):
        """Best name for dev: devices.json, then the Android model, then USB strings."""
        spec = self._spec(dev, batt and batt.get("product_type"))
        android_model = batt and batt.get("source") == "adb" and batt.get("product_type")
        return spec.get("name") or (android_model and "{0} {1}".format(
            (dev.get("manufacturer") or "").title(), android_model).strip()) or " ".join(
            x for x in (dev.get("manufacturer"), dev.get("product")) if x) or None

    def dashboard(self):
        now = time.time()
        with self.lock:
            series = [s for s in self.samples if s["t"] >= now - self.window]
            attached = self.device is not None
            dev = self.held
            batt = dict(self.batt) if self.batt and dev is not None else None
            p = dict(self.last_power)
            energy = self.energy_mwh
            total = self.total_mwh
            mark = self.batt_energy_mark
            batt_error = self.batt_error if dev is not None else None
            sensor = dict(self.sensor)
            reader = {"ok": self.reader_ok, "error": self.reader_error, "url": self.reader}
            active, started = self.active, self.started

        spec = self._spec(dev, batt and batt.get("product_type")) if dev is not None else {}
        cap_wh = float(spec.get("capacity_wh") or 0) or None
        name = self._device_name(dev, batt) if dev is not None else None

        # Battery level: last reported % plus energy delivered since, so the
        # bar moves between the phone's whole-percent updates.
        level = None
        if batt and cap_wh:
            if batt["source"] == "simulated":
                gained = total * self.charge_eff / 1000.0 / cap_wh * 100
                level = min(100.0, batt["percent"] + gained)
            else:
                gained = (total - mark) * self.charge_eff / 1000.0 / cap_wh * 100
                level = min(100.0, batt["percent"] + min(gained, 0.99))

        mean_w = sum(s["w"] for s in series) / len(series) if series else 0.0
        proj_wh = mean_w * self.horizon / 60.0 * self.charge_eff
        proj_pct = None
        if level is not None and cap_wh:
            proj_pct = min(100.0 - level, proj_wh / cap_wh * 100)

        if dev is None:
            state = "Detached"
        elif not attached:
            state = "Dropout"          # held through a dropout while cranking
        elif batt and batt.get("charging") is False and p["w"] <= 0:
            state = "Connected"
        else:
            state = "Charging"

        return {
            "time": round(now, 3),
            "reader": reader,
            "session": {"active": active,
                        "started": round(started, 3) if active else None,
                        "elapsed": round(max(0.0, now - started), 1) if active else 0.0,
                        "energy_mwh": round(energy, 4)},
            "sensor": sensor,
            "series": series,
            "power": {"w": round(p["w"], 4),
                      "vbus": None if p["vbus"] is None else round(p["vbus"], 3),
                      "ma": None if p["ma"] is None else round(p["ma"], 1),
                      "measured": p["measured"],
                      "zero_reason": p.get("reason")},
            "device": {
                "attached": attached,
                "shown": dev is not None,
                "state": state,
                "usb_id": dev and "{0}:{1}".format(dev["vendor_id"], dev["product_id"]),
                "name": name,
                "model": spec.get("model"),
                "capacity_mah": spec.get("capacity_mah"),
                "capacity_wh": cap_wh,
                "cell": spec.get("cell"),
            },
            "battery": None if not batt else {
                "reported": batt["percent"], "level": level,
                "charging": batt.get("charging"), "source": batt["source"],
                "age": round(now - batt["updated"], 1),
                "error": batt_error,
            },
            "battery_error": batt_error,
            "projection": {"minutes": self.horizon, "mean_w": round(mean_w, 4),
                           "wh": round(proj_wh, 4), "pct": proj_pct},
            "config": {
                "window_seconds": self.window,
                "dropout_rpm": self.cfg.get("dropout_rpm", 45),
                "rpm_axis_max": self.cfg.get("rpm_axis_max", 140),
                "power_axis_max_w": self.cfg.get("power_axis_max_w", 1.0),
                "hide_battery_figure": bool(self.cfg.get("hide_battery_figure", False)),
                "gear_ratio": self.cfg.get("gear_ratio", 5.6),
            },
        }


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_handler(bridge, web_root, extra_routes=None):
    """extra_routes(path, query) -> JSON-able payload, or None if not handled.
    ValueError from it becomes a 400."""
    web_root = os.path.realpath(web_root)

    class Handler(BaseHTTPRequestHandler):
        server_version = "EffortToEnergyBridge/1.0"

        def log_message(self, fmt, *args):
            pass

        def _send(self, status, body, ctype):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status, payload):
            self._send(status, json.dumps(payload).encode("utf-8"), "application/json")

        def do_OPTIONS(self):
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.end_headers()

        def do_POST(self):
            if urlparse(self.path).path.rstrip("/") == "/api/session/reset":
                bridge.reset_session()
                self._json(200, {"ok": True})
            else:
                self._json(404, {"error": "not found"})

        def do_GET(self):
            path = urlparse(self.path).path
            if path.rstrip("/") == "/api/dashboard":
                return self._json(200, bridge.dashboard())
            if extra_routes is not None:
                try:
                    payload = extra_routes(path.rstrip("/"), parse_qs(urlparse(self.path).query))
                except ValueError as e:
                    return self._json(400, {"error": str(e)})
                if payload is not None:
                    return self._json(200, payload)
            if path.startswith("/api"):
                return self._json(404, {"error": "not found"})
            rel = "index.html" if path in ("", "/") else path.lstrip("/")
            full = os.path.realpath(os.path.join(web_root, rel))
            if not full.startswith(web_root + os.sep) or not os.path.isfile(full):
                return self._send(404, b"not found", "text/plain")
            with open(full, "rb") as f:
                body = f.read()
            ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
            self._send(200, body, ctype)

    return Handler


def main():
    ap = argparse.ArgumentParser(description="Crank monitor bridge for usb-reading.py")
    ap.add_argument("--config", default=os.path.join(HERE, "config.json"))
    ap.add_argument("--devices", default=os.path.join(HERE, "devices.json"))
    ap.add_argument("--web", default=os.path.join(HERE, "web"))
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--reader", default=None, help="override reader_url, e.g. http://127.0.0.1:8000")
    ap.add_argument("--simulate-battery", action="store_true",
                    help="don't query the phone; start at a set level and add delivered energy")
    args = ap.parse_args()

    cfg = load_json(args.config)
    if args.reader:
        cfg["reader_url"] = args.reader
    bridge = Bridge(cfg, load_json(args.devices), args.simulate_battery)
    threading.Thread(target=bridge.run_forever, daemon=True).start()

    server = ThreadingHTTPServer((args.host, args.port), make_handler(bridge, args.web))
    print("Reading from {0}".format(cfg["reader_url"]))
    print("Dashboard on http://{0}:{1}/  (Ctrl+C to stop)".format(args.host, args.port))
    # run.sh stops us with SIGTERM: exit through the finally below so the
    # device log gets its last few seconds written.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping.")
    finally:
        server.server_close()
        bridge.log.flush(force=True)


if __name__ == "__main__":
    main()
