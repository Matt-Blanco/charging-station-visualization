#!/usr/bin/env python3
"""
usb-reading.py - reads the AS5600 and the Pi's USB host ports, and serves the
crank-monitor dashboard and all of its data on one port (default 8080).

One process does everything the dashboard needs; energy_bridge.py does not
have to run alongside it. It uses energy_bridge.py, power.py and battery.py
from the same folder for the dashboard calculations.

AS5600 wiring (Raspberry Pi Model B+, 40-pin header):
    AS5600 VCC -> Pin 1  (3.3V)   <- use 3.3V, NOT 5V
    AS5600 GND -> Pin 6  (GND)
    AS5600 SDA -> Pin 3  (GPIO2 / SDA1)
    AS5600 SCL -> Pin 5  (GPIO3 / SCL1)
    AS5600 DIR -> GND (angle increases clockwise) or 3.3V (counter-clockwise)

Setup:
    sudo raspi-config           -> Interface Options -> I2C -> Enable
    sudo apt install python3-smbus i2c-tools python3-usb
    i2cdetect -y 1              -> should show "36" (or "40" for an AS5600L)

Run:
    python3 usb-reading.py                      # http://<pi-ip>:8080
    python3 usb-reading.py --i2c-addr 0x40      # AS5600L variant
    python3 usb-reading.py --simulate-battery   # don't query the phone's battery
    python3 usb-reading.py --log-file angle.csv # also keep sensor history on disk

Endpoints (all JSON unless noted):
    /                         the dashboard page (web/index.html)
    /api/dashboard            everything the dashboard draws
    POST /api/session/reset   zero energy and elapsed time
    /api/status               current sensor reading + USB devices
    /api/as5600               current sensor reading and connection state
    /api/as5600/history       recorded samples  (?since=, ?seconds=, ?limit=)
    /api/usb                  connected USB devices
    /api/usb/events           connect/disconnect log  (?since=, ?limit=)
    /api/health               alive check
"""
import argparse
import collections
import csv
import os
import signal
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

try:
    import usb.core
    import usb.util
except ImportError:
    sys.exit("pyusb is missing: sudo apt install python3-usb")

try:
    import smbus
except ImportError:
    try:
        import smbus2 as smbus  # pip fallback: sudo pip3 install smbus2
    except ImportError:
        sys.exit("smbus is missing: sudo apt install python3-smbus")

from energy_bridge import Bridge, ThreadingHTTPServer, load_json, make_handler


# ---------------------------------------------------------------------------
# AS5600 sensor
# ---------------------------------------------------------------------------
REG_STATUS = 0x0B
REG_RAW_ANGLE = 0x0C      # 0x0C (high 4 bits) + 0x0D (low 8 bits)
REG_AGC = 0x1A
COUNTS_PER_REV = 4096


class AS5600(object):
    def __init__(self, bus_num, address):
        self.bus = smbus.SMBus(bus_num)
        self.address = address

    def raw_angle(self):
        """Unscaled 12-bit angle, 0-4095."""
        hi, lo = self.bus.read_i2c_block_data(self.address, REG_RAW_ANGLE, 2)
        return ((hi & 0x0F) << 8) | lo

    def magnet_state(self):
        s = self.bus.read_byte_data(self.address, REG_STATUS)
        if not s & 0x20:
            return "no magnet"
        if s & 0x10:
            return "too weak"
        if s & 0x08:
            return "too strong"
        return "ok"

    def agc(self):
        return self.bus.read_byte_data(self.address, REG_AGC)


def wrap_delta(delta):
    """Shortest signed step between two raw readings, across the 4095->0 wrap."""
    half = COUNTS_PER_REV // 2
    if delta > half:
        delta -= COUNTS_PER_REV
    elif delta < -half:
        delta += COUNTS_PER_REV
    return delta


class SensorMonitor(threading.Thread):
    """Samples the AS5600 in the background and keeps a rolling history."""

    CSV_FIELDS = ["t", "angle", "raw", "rpm", "total_revs", "magnet", "agc"]

    def __init__(self, bus_num, address, sample_interval, record_interval,
                 history_len, log_path=None, echo=False):
        threading.Thread.__init__(self)
        self.daemon = True
        self.bus_num = bus_num
        self.address = address
        self.sample_interval = sample_interval
        self.record_interval = record_interval
        self.log_path = log_path
        self.echo = echo

        self.lock = threading.Lock()
        self.history = collections.deque(maxlen=history_len)
        self.current = None
        self.connected = False
        self.last_error = None
        self.total_counts = 0

    def snapshot(self):
        with self.lock:
            return {
                "connected": self.connected,
                "bus": self.bus_num,
                "address": "0x{0:02x}".format(self.address),
                "error": self.last_error,
                "current": self.current,
                "record_interval": self.record_interval,
                "history_length": len(self.history),
                "history_capacity": self.history.maxlen,
            }

    def history_slice(self, since=None, seconds=None, limit=None):
        with self.lock:
            samples = list(self.history)
        if seconds is not None:
            cutoff = time.time() - seconds
            since = cutoff if since is None else max(since, cutoff)
        if since is not None:
            samples = [s for s in samples if s["t"] > since]
        if limit is not None and limit >= 0:
            samples = samples[-limit:] if limit else []
        return samples

    def _open(self):
        try:
            sensor = AS5600(self.bus_num, self.address)
            state = sensor.magnet_state()
            print("AS5600 connected at 0x{0:02x} on I2C bus {1} (magnet: {2})".format(
                self.address, self.bus_num, state))
            return sensor
        except (IOError, OSError) as e:
            with self.lock:
                first_failure = self.last_error is None
                self.connected = False
                self.last_error = str(e)
            if first_failure:
                print("AS5600 not found at 0x{0:02x} on I2C bus {1}: {2}".format(
                    self.address, self.bus_num, e))
                print("  Retrying every second in the background.")
            return None

    def _write_log(self, sample):
        if not self.log_path:
            return
        try:
            new_file = not os.path.exists(self.log_path)
            with open(self.log_path, "a") as f:
                writer = csv.DictWriter(f, fieldnames=self.CSV_FIELDS)
                if new_file:
                    writer.writeheader()
                writer.writerow(sample)
        except (IOError, OSError) as e:
            print("Could not write log file: {0}".format(e))

    def run(self):
        sensor = None
        last_raw = None
        counts = 0
        window_start = time.time()
        next_record = window_start
        next_retry = 0.0

        while True:
            now = time.time()

            if sensor is None:
                if now >= next_retry:
                    sensor = self._open()
                    next_retry = now + 1.0
                    last_raw = None
                if sensor is None:
                    time.sleep(self.sample_interval)
                    continue

            try:
                raw = sensor.raw_angle()

                if last_raw is None:
                    window_start = now
                    next_record = now + self.record_interval
                    counts = 0
                else:
                    step = wrap_delta(raw - last_raw)
                    counts += step
                    self.total_counts += step
                last_raw = raw

                if now >= next_record:
                    elapsed = now - window_start
                    rpm = (counts / float(COUNTS_PER_REV)) / elapsed * 60.0 if elapsed > 0 else 0.0
                    sample = {
                        "t": round(now, 3),
                        "angle": round(raw * 360.0 / COUNTS_PER_REV, 2),
                        "raw": raw,
                        "rpm": round(rpm, 2),
                        "total_revs": round(self.total_counts / float(COUNTS_PER_REV), 3),
                        "magnet": sensor.magnet_state(),
                        "agc": sensor.agc(),
                    }
                    with self.lock:
                        self.current = sample
                        self.history.append(sample)
                        self.connected = True
                        self.last_error = None
                    self._write_log(sample)
                    if self.echo:
                        print("Angle: {angle:7.2f} deg  raw: {raw:4d}  RPM: {rpm:7.1f}  "
                              "magnet: {magnet:<10}  AGC: {agc:3d}".format(**sample))
                    counts = 0
                    window_start = now
                    next_record = now + self.record_interval

            except (IOError, OSError) as e:
                print("AS5600 read failed ({0}); will retry.".format(e))
                with self.lock:
                    self.connected = False
                    self.last_error = str(e)
                sensor = None
                last_raw = None
                next_retry = now + 1.0

            time.sleep(self.sample_interval)


# ---------------------------------------------------------------------------
# USB detection
# ---------------------------------------------------------------------------
def read_string(dev, index):
    """Return a USB string descriptor, or a readable reason if it fails."""
    if not index:
        return None
    try:
        return usb.util.get_string(dev, index)
    except usb.core.USBError as e:
        return "(USB error: {0})".format(e)
    except Exception as e:
        return "(error: {0})".format(e)


class USBMonitor(threading.Thread):
    """Scans the USB bus, tracks connected devices and logs connect/disconnect events."""

    def __init__(self, interval, event_len):
        threading.Thread.__init__(self)
        self.daemon = True
        self.interval = interval
        self.lock = threading.Lock()
        self.devices = {}
        self.events = collections.deque(maxlen=event_len)
        self.last_scan = None
        self.last_error = None

    def snapshot(self):
        with self.lock:
            devices = sorted(self.devices.values(), key=lambda d: d["first_seen"])
            return {
                "last_scan": self.last_scan,
                "error": self.last_error,
                "count": len(devices),
                "devices": devices,
            }

    def events_slice(self, since=None, limit=None):
        with self.lock:
            events = list(self.events)
        if since is not None:
            events = [e for e in events if e["t"] > since]
        if limit is not None and limit >= 0:
            events = events[-limit:] if limit else []
        return events

    @staticmethod
    def _describe(dev, now):
        return {
            "id": "{0}-{1}".format(dev.bus, dev.address),
            "bus": dev.bus,
            "address": dev.address,
            "vendor_id": "{0:04x}".format(dev.idVendor),
            "product_id": "{0:04x}".format(dev.idProduct),
            "device_class": dev.bDeviceClass,
            "is_hub": dev.bDeviceClass == 9,
            "manufacturer": read_string(dev, dev.iManufacturer),
            "product": read_string(dev, dev.iProduct),
            "serial": read_string(dev, dev.iSerialNumber),
            "first_seen": round(now, 3),
        }

    def run(self):
        while True:
            now = time.time()
            try:
                found = {}
                for dev in usb.core.find(find_all=True):
                    found[(dev.bus, dev.address, dev.idVendor, dev.idProduct)] = dev

                with self.lock:
                    known = set(self.devices)
                added = [k for k in found if k not in known]
                removed = [k for k in known if k not in found]

                # Read string descriptors outside the lock; it can be slow.
                new_info = dict((k, self._describe(found[k], now)) for k in added)

                with self.lock:
                    for k in removed:
                        info = self.devices.pop(k)
                        self.events.append({"t": round(now, 3), "type": "disconnected", "device": info})
                    for k, info in new_info.items():
                        self.devices[k] = info
                        self.events.append({"t": round(now, 3), "type": "connected", "device": info})
                    self.last_scan = round(now, 3)
                    self.last_error = None

                for k in removed:
                    print("USB disconnected: {0}:{1}".format(*["{0:04x}".format(x) for x in k[2:]]))
                for info in new_info.values():
                    print("USB connected: {0}:{1}  {2} {3}".format(
                        info["vendor_id"], info["product_id"],
                        info["manufacturer"] or "", info["product"] or ""))

            except Exception as e:
                with self.lock:
                    self.last_error = str(e)
                print("USB scan failed: {0}".format(e))

            time.sleep(self.interval)


# ---------------------------------------------------------------------------
# Glue: feed the monitors straight into the dashboard logic
# ---------------------------------------------------------------------------
class LocalReader(object):
    """Same interface as energy_bridge.HTTPReader, but reads the in-process monitors."""

    def __init__(self, sensor_mon, usb_mon):
        self.sensor_mon = sensor_mon
        self.usb_mon = usb_mon

    def describe(self):
        return "local AS5600 + USB"

    def usb(self):
        return self.usb_mon.snapshot()

    def sensor(self):
        return self.sensor_mon.snapshot()

    def history(self, since):
        return self.sensor_mon.history_slice(since=since)


def make_raw_routes(sensor_mon, usb_mon, started):
    """The original reader endpoints, kept for scripts that already use them."""

    def q(query, name, cast):
        values = query.get(name)
        if not values or values[0] == "":
            return None
        try:
            return cast(values[0])
        except ValueError:
            raise ValueError("'{0}' must be a number".format(name))

    def routes(path, query):
        now = time.time()
        if path == "/api/health":
            return {"ok": True, "time": round(now, 3), "uptime": round(now - started, 1)}
        if path == "/api/status":
            return {"time": round(now, 3), "uptime": round(now - started, 1),
                    "as5600": sensor_mon.snapshot(), "usb": usb_mon.snapshot()}
        if path == "/api/as5600":
            return sensor_mon.snapshot()
        if path == "/api/as5600/history":
            samples = sensor_mon.history_slice(since=q(query, "since", float),
                                               seconds=q(query, "seconds", float),
                                               limit=q(query, "limit", int))
            return {"time": round(now, 3), "record_interval": sensor_mon.record_interval,
                    "count": len(samples), "samples": samples}
        if path == "/api/usb":
            return usb_mon.snapshot()
        if path == "/api/usb/events":
            events = usb_mon.events_slice(since=q(query, "since", float), limit=q(query, "limit", int))
            return {"time": round(now, 3), "count": len(events), "events": events}
        return None

    return routes


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description="AS5600 + USB reader with the crank-monitor dashboard")
    parser.add_argument("--host", default="0.0.0.0", help="interface to listen on")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--i2c-bus", type=int, default=1)
    parser.add_argument("--i2c-addr", type=lambda x: int(x, 0), default=0x36,
                        help="0x36 for AS5600, 0x40 for AS5600L")
    parser.add_argument("--sample-interval", type=float, default=0.02,
                        help="seconds between angle reads (default 50 Hz)")
    parser.add_argument("--record-interval", type=float, default=0.5,
                        help="seconds between history samples")
    parser.add_argument("--history-seconds", type=float, default=3600,
                        help="how much sensor history to keep in memory")
    parser.add_argument("--usb-interval", type=float, default=1.0)
    parser.add_argument("--usb-events", type=int, default=500)
    parser.add_argument("--log-file", default=None,
                        help="optional CSV file to append every sensor sample to")
    parser.add_argument("--echo", action="store_true",
                        help="also print every sensor sample to the console")
    parser.add_argument("--config", default=os.path.join(HERE, "config.json"))
    parser.add_argument("--devices", default=os.path.join(HERE, "devices.json"))
    parser.add_argument("--web", default=os.path.join(HERE, "web"))
    parser.add_argument("--simulate-battery", action="store_true",
                        help="don't query the phone; start at a set level and add delivered energy")
    args = parser.parse_args()

    started = time.time()
    history_len = max(1, int(args.history_seconds / args.record_interval))
    sensor_mon = SensorMonitor(args.i2c_bus, args.i2c_addr, args.sample_interval,
                               args.record_interval, history_len, args.log_file, args.echo)
    usb_mon = USBMonitor(args.usb_interval, args.usb_events)
    sensor_mon.start()
    usb_mon.start()

    cfg = load_json(args.config)
    cfg["usb_interval"] = args.usb_interval
    bridge = Bridge(cfg, load_json(args.devices), args.simulate_battery,
                    source=LocalReader(sensor_mon, usb_mon))
    threading.Thread(target=bridge.run_forever, daemon=True).start()

    handler = make_handler(bridge, args.web, make_raw_routes(sensor_mon, usb_mon, started))
    try:
        server = ThreadingHTTPServer((args.host, args.port), handler)
    except OSError as e:
        sys.exit("Can't listen on port {0}: {1}\n  Is another copy (or energy_bridge.py) "
                 "already running?  pkill -f usb-reading.py; pkill -f energy_bridge.py".format(
                     args.port, e))

    print("Dashboard on http://localhost:{0}/  (Ctrl+C to stop)".format(args.port))
    print("Data API on  http://localhost:{0}/api/dashboard".format(args.port))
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
