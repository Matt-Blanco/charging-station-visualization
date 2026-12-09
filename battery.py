"""
battery.py - battery level of the device plugged into the crank.

Plain USB enumeration (what usb-reading.py sees) carries no battery data, so
this asks the phone's own services over the same USB data lines:

  iPhone / iPad  libimobiledevice talks to the phone's lockdown service through
                 usbmuxd:  ideviceinfo -q com.apple.mobile.battery
                   sudo apt install usbmuxd libimobiledevice-utils
                   idevicepair pair      (once; unlock the phone, tap "Trust")

  Android        adb asks the battery service:  adb shell dumpsys battery
                   sudo apt install adb
                   Settings > Developer options > USB debugging: on
                   adb devices           (once; tap "Allow" on the phone)

  simulated      no device query; starts at a set level and adds the energy
                 delivered (for testing without a phone).

Run this file on its own to check each step on the Pi:
    python3 battery.py
"""
import shutil
import subprocess
import sys

APPLE_VID = "05ac"


def _run(cmd, timeout=8):
    """Return (ok, output). Output includes stderr, so errors can be explained."""
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        out, _ = p.communicate(timeout=timeout)
        return p.returncode == 0, out.decode("utf-8", "replace").strip()
    except OSError as e:
        return False, "{0}: {1}".format(cmd[0], e)
    except subprocess.TimeoutExpired:
        p.kill()
        return False, "{0} timed out after {1}s".format(" ".join(cmd), timeout)


def _kv(text):
    out = {}
    for line in (text or "").splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            out[k.strip()] = v.strip()
    return out


# ---------------------------------------------------------------------------
# iPhone
# ---------------------------------------------------------------------------
def _explain_ios(msg):
    m = msg.lower()
    if "no device found" in m or "no device" in m:
        return ("iPhone not visible to usbmuxd. Check the cable carries data, the phone "
                "shows in lsusb, and usbmuxd is running (sudo systemctl restart usbmuxd)")
    if "pairing dialog" in m:
        return "Waiting for 'Trust This Computer' on the iPhone; unlock it and tap Trust"
    if "password protected" in m:
        return "iPhone is locked and not yet paired; unlock it, then run: idevicepair pair"
    if "user denied" in m:
        return "Trust was declined on the iPhone; run idevicepair pair again and tap Trust"
    if "invalid hostid" in m or "pairing" in m or "lockdown" in m:
        return "iPhone isn't paired with this Pi; unlock it and run: idevicepair pair"
    return msg.splitlines()[-1] if msg else "ideviceinfo failed with no output"


def read_ios():
    """Return (reading, error). Exactly one is None."""
    if not shutil.which("ideviceinfo"):
        return None, "ideviceinfo not installed: sudo apt install usbmuxd libimobiledevice-utils"
    ok, out = _run(["ideviceinfo", "-q", "com.apple.mobile.battery"])
    batt = _kv(out)
    if not ok or "BatteryCurrentCapacity" not in batt:
        return None, _explain_ios(out)
    pt_ok, pt = _run(["ideviceinfo", "-k", "ProductType"])
    return {
        "percent": float(batt["BatteryCurrentCapacity"]),
        "charging": batt.get("BatteryIsCharging", "").lower() == "true",
        "product_type": pt.strip() if pt_ok and pt.strip() else None,
        "source": "ideviceinfo",
    }, None


# ---------------------------------------------------------------------------
# Android
# ---------------------------------------------------------------------------
def _adb_state():
    """Return (state, error): state is 'device' when adb can talk to the phone."""
    ok, out = _run(["adb", "devices"])
    if not ok:
        return None, out
    rows = [l.split() for l in out.splitlines()[1:] if l.strip() and not l.startswith("*")]
    if not rows:
        return None, ("Phone not seen by adb: turn on Settings > Developer options > "
                      "USB debugging, and check the cable carries data")
    states = [r[1] for r in rows if len(r) > 1]
    if "device" in states:
        return "device", None
    if "unauthorized" in states:
        return None, ("Android hasn't allowed this Pi yet: unlock the phone and tap Allow on the "
                      "USB debugging prompt (if running with sudo, the prompt is for root's key)")
    return None, "Android device is '{0}' in adb; unplug and replug it".format(states[0])


def read_android():
    """Return (reading, error). Exactly one is None."""
    if not shutil.which("adb"):
        return None, "adb not installed: sudo apt install adb"
    state, err = _adb_state()
    if state != "device":
        return None, err
    ok, out = _run(["adb", "shell", "dumpsys", "battery"])
    batt = _kv(out)
    if not ok or "level" not in batt:
        return None, "adb dumpsys battery failed: " + (out.splitlines()[-1] if out else "no output")
    scale = float(batt.get("scale") or 100) or 100.0
    model_ok, model = _run(["adb", "shell", "getprop", "ro.product.model"])
    return {
        "percent": float(batt["level"]) / scale * 100.0,
        "charging": batt.get("status") == "2",   # BATTERY_STATUS_CHARGING
        "product_type": model.strip() if model_ok and model.strip() else None,
        "source": "adb",
    }, None


# ---------------------------------------------------------------------------
# Pairing / authorization (run automatically when a phone is plugged in)
# ---------------------------------------------------------------------------
def start_services(source):
    """Start the adb server so it watches for Android phones and shows the
    'Allow USB debugging' prompt as soon as one is plugged in."""
    if source in ("auto", "adb") and shutil.which("adb"):
        ok, out = _run(["adb", "start-server"], timeout=15)
        if not ok:
            print("adb start-server failed: " + out)


def pair_ios():
    """One pairing step. Returns (paired, message).

    'idevicepair pair' asks the iPhone to show 'Trust This Computer'. The
    pairing is only finished and saved when 'pair' runs again after the tap,
    so the caller repeats this every couple of seconds until it succeeds."""
    if not shutil.which("idevicepair"):
        return False, "idevicepair not installed: sudo apt install usbmuxd libimobiledevice-utils"
    ok, out = _run(["idevicepair", "validate"])
    if ok and "success" in out.lower():
        return True, None
    ok, out = _run(["idevicepair", "pair"], timeout=15)
    m = out.lower()
    if ok and "success" in m:
        return True, None
    if "no device" in m:
        return False, "Waiting for the iPhone to appear over USB…"
    if "dialog" in m or "pending" in m or "accept" in m:
        return False, "Tap Trust on the iPhone, then enter its passcode"
    if "passcode" in m or "password protected" in m or "locked" in m:
        return False, "Unlock the iPhone (enter its passcode) to pair it"
    if "denied" in m:
        return False, "Trust was declined on the iPhone; unplug and replug it to ask again"
    return False, "Pairing: " + (out.splitlines()[-1] if out else "no response")


def authorize_android():
    """Returns (authorized, message). The adb server shows the 'Allow USB
    debugging' prompt itself; this checks whether it has been accepted."""
    if not shutil.which("adb"):
        return False, "adb not installed: sudo apt install adb"
    state, err = _adb_state()
    if state == "device":
        return True, None
    if err and "hasn't allowed" in err:
        return False, "Tap Allow on the phone (tick 'Always allow from this computer')"
    return False, err


def prepare(source, vendor_id):
    """Make sure the phone will answer battery queries. Returns (ready, message)."""
    if source in ("none", "simulated"):
        return True, None
    if source == "ideviceinfo" or (source == "auto" and (vendor_id or "").lower() == APPLE_VID):
        return pair_ios()
    if source in ("adb", "auto"):
        return authorize_android()
    return False, "unknown battery source '{0}'".format(source)


# ---------------------------------------------------------------------------
def read_battery(source, vendor_id):
    """source: auto | ideviceinfo | adb | none | simulated.
    Returns (reading, error); both None when the source doesn't query a phone."""
    if source in ("none", "simulated"):
        return None, None
    if source == "ideviceinfo" or (source == "auto" and (vendor_id or "").lower() == APPLE_VID):
        return read_ios()
    if source in ("adb", "auto"):
        return read_android()
    return None, "unknown battery source '{0}'".format(source)


# ---------------------------------------------------------------------------
# Diagnostic:  python3 battery.py
# ---------------------------------------------------------------------------
def _step(label, ok, detail=""):
    print("  [{0}] {1}{2}".format("ok" if ok else "!!", label, (" - " + detail) if detail else ""))
    return ok


def diagnose():
    print("USB devices (lsusb):")
    ok, out = _run(["lsusb"])
    apple = android = False
    for line in out.splitlines():
        print("    " + line)
        low = line.lower()
        if "05ac:" in low:
            apple = True
        elif not any(x in low for x in ("1d6b:", "0424:", "hub")):
            android = True

    print("\niPhone (libimobiledevice):")
    if _step("ideviceinfo installed", bool(shutil.which("ideviceinfo")),
             "" if shutil.which("ideviceinfo") else "sudo apt install usbmuxd libimobiledevice-utils"):
        ok, out = _run(["systemctl", "is-active", "usbmuxd"])
        _step("usbmuxd running", out.strip() == "active",
              out.strip() + ("" if out.strip() == "active" else " - plug the phone in, or: sudo systemctl start usbmuxd"))
        ok, out = _run(["idevice_id", "-l"])
        _step("iPhone visible to usbmuxd", ok and bool(out.strip()), out.strip() or "none listed")
        if ok and out.strip():
            ok, out = _run(["idevicepair", "validate"])
            _step("paired with this Pi", ok and "success" in out.lower(), out.splitlines()[-1] if out else "")
        reading, err = read_ios()
        _step("battery read", reading is not None,
              "{0:.0f}% (charging: {1})".format(reading["percent"], reading["charging"]) if reading else err)
    elif apple:
        print("    An Apple device is on USB but the tools aren't installed.")

    print("\nAndroid (adb):")
    if _step("adb installed", bool(shutil.which("adb")),
             "" if shutil.which("adb") else "sudo apt install adb"):
        state, err = _adb_state()
        _step("phone authorized for USB debugging", state == "device", err or "")
        if state == "device":
            reading, err = read_android()
            _step("battery read", reading is not None,
                  "{0:.0f}% (charging: {1})".format(reading["percent"], reading["charging"]) if reading else err)

    print("\nThe dashboard re-reads the battery every 15 s (battery.interval in config.json).")
    print("Run this as the same user as usb-reading.py (with sudo if you start it with sudo).")


if __name__ == "__main__":
    sys.exit(diagnose())
