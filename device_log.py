"""
device_log.py - a JSON log of every device charged at the crank.

Each run (each ./run.sh) writes its own file, logs/devices-YYYYMMDD-HHMMSS.json.
One entry is added each time a device is recognized over USB. If the same
device (same USB vendor, product and serial) comes back within
`rejoin_seconds` of when it was last seen (a dropout while the phone
re-enumerates), the existing entry carries on instead of a new one starting.

Each entry:

  {
    "device": "Apple iPhone 12",       # best name known; improves once the battery is read
    "usb_id": "05ac:12a8",
    "started": "2026-12-18T14:02:11",  # first recognized (local time)
    "ended": "2026-12-18T14:15:40",    # last seen attached
    "charged_seconds": 754.2,          # attached with the crank at or above idle_rpm
    "charged_for": "12:34",
    "rpm": {"min": 41.2, "max": 96.8, "avg": 72.5},  # over those same samples; null if none
    "energy_mwh": 151.3                # estimated energy delivered while attached
  }

The file is a JSON array, rewritten atomically (temp file + rename) when an
entry starts or ends and every few seconds while one is open, so a crash
loses at most those few seconds.
"""
import json
import os
import threading
import time


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(t))


def _duration(sec):
    sec = int(round(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return "{0}:{1:02d}:{2:02d}".format(h, m, s) if h else "{0}:{1:02d}".format(m, s)


def new_log_path(folder):
    """A fresh file in folder named for the current time, e.g. devices-20261218-140211.json."""
    os.makedirs(folder, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path, n = os.path.join(folder, "devices-{0}.json".format(stamp)), 1
    while os.path.exists(path):   # two runs in the same second
        n += 1
        path = os.path.join(folder, "devices-{0}-{1}.json".format(stamp, n))
    return path


def device_key(dev):
    # Not by bus address: that changes every time the phone re-enumerates.
    return (dev.get("vendor_id"), dev.get("product_id"), dev.get("serial"))


class DeviceLog(object):
    def __init__(self, path, rejoin_seconds=5.0, flush_seconds=5.0):
        self.path = path
        self.rejoin = float(rejoin_seconds)
        self.flush_every = float(flush_seconds)
        self.lock = threading.Lock()
        self.entries = []
        self.open = None        # the entry being added to, if any
        self.key = None         # device_key of the open entry
        self.last_seen = 0.0    # when the open entry's device was last attached
        self.open_t = 0.0       # when the open entry started
        self.stats = None       # running totals for the open entry
        self.dirty = True       # write the (empty) file at the first flush
        self.last_write = 0.0

    # -- fed by the bridge ---------------------------------------------------
    def seen(self, dev, name, usb_id, now=None):
        """Called on every USB poll with the enumerated device, or None."""
        now = time.time() if now is None else now
        with self.lock:
            if dev is None:
                if self.open is not None and now - self.last_seen > self.rejoin:
                    self._close()
                return
            key = device_key(dev)
            if self.open is None or key != self.key or now - self.last_seen > self.rejoin:
                if self.open is not None:
                    self._close()
                self._start(key, name, usb_id, now)
            self.last_seen = now
            self.open["ended"] = _iso(now)
            if name and name != self.open["device"]:
                self.open["device"] = name
                self.dirty = True

    def sample(self, t, rpm, dt, mwh, charging):
        """One sensor sample (taken at time t) while a device is attached. dt is
        seconds since the previous sample; mwh the energy delivered over it."""
        with self.lock:
            # Samples from before the device was recognized (the history backlog
            # read at startup) don't count towards it.
            if self.open is None or t < self.open_t:
                return
            st = self.stats
            st["energy"] += mwh
            if charging:
                st["secs"] += dt
                st["n"] += 1
                st["sum"] += rpm
                st["min"] = rpm if st["min"] is None else min(st["min"], rpm)
                st["max"] = rpm if st["max"] is None else max(st["max"], rpm)
            self._apply()

    def flush(self, force=False):
        """Write the file if anything changed (at most every flush_seconds unless forced)."""
        with self.lock:
            now = time.time()
            if not self.dirty or (not force and now - self.last_write < self.flush_every):
                return
            body = json.dumps(self.entries, indent=2)
            self.dirty = False
            self.last_write = now
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w") as f:
                f.write(body + "\n")
            os.replace(tmp, self.path)
        except OSError as e:
            print("Device log: couldn't write {0}: {1}".format(self.path, e))
            with self.lock:
                self.dirty = True

    # -- internals (caller holds the lock) -----------------------------------
    def _start(self, key, name, usb_id, now):
        self.key = key
        self.open_t = now
        self.stats = {"secs": 0.0, "n": 0, "sum": 0.0, "min": None, "max": None, "energy": 0.0}
        self.open = {"device": name or usb_id or "Unknown device", "usb_id": usb_id,
                     "started": _iso(now), "ended": _iso(now)}
        self._apply()
        self.entries.append(self.open)
        self.last_write = 0.0   # write the new entry straight away
        print("Device log: started entry for {0}".format(self.open["device"]))

    def _close(self):
        self._apply()
        print("Device log: {0} charged for {1}".format(self.open["device"], self.open["charged_for"]))
        self.open = self.key = self.stats = None
        self.last_write = 0.0   # write the finished entry straight away

    def _apply(self):
        st, e = self.stats, self.open
        e["charged_seconds"] = round(st["secs"], 1)
        e["charged_for"] = _duration(st["secs"])
        e["rpm"] = None if not st["n"] else {
            "min": round(st["min"], 1), "max": round(st["max"], 1),
            "avg": round(st["sum"] / st["n"], 1)}
        e["energy_mwh"] = round(st["energy"], 2)
        self.dirty = True
