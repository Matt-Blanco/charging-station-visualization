# Effort to Energy — Crank Monitor

The live version of the crank-monitor mock-up. `usb-reading.py` reads the AS5600 and
the Pi's USB ports, and serves the dashboard and all of its data on port 8080, in one
process.

```
AS5600 (I²C) ─┐
              ├─ usb-reading.py  :8080
USB host ─────┘    ├─ AS5600 + USB monitors (background threads)
                   ├─ energy_bridge.Bridge   power, energy, device, battery, projection
                   │    ├─ power.py    W / V / mA  (RPM model or INA219)
                   │    └─ battery.py  phone battery % (ideviceinfo / adb)
                   └─ HTTP: /api/dashboard, raw /api/* endpoints, web/
                            │
                            ▼
                   web/index.html   Fig. 1–4, Table A
```

## Files

| File | Role |
|---|---|
| `usb-reading.py` | **The program you run on the Pi.** Reads the AS5600 and USB, and serves the dashboard page, `/api/dashboard` and the raw sensor/USB endpoints on :8080 |
| `energy_bridge.py` | Dashboard logic used by `usb-reading.py`: integrates energy, picks the plugged-in device, reads its battery, computes the projection. It can also run on its own against a separate reader's API on :8000 (that's how `--mock` works) |
| `power.py` | Power to the USB load: estimated from crank RPM, or measured with an optional INA219 |
| `battery.py` | Battery % from the phone: `ideviceinfo` (iPhone) or `adb` (Android) |
| `config.json` | Chart window, dropout threshold, power model, battery settings |
| `devices.json` | Capacity / model / cell specs by iPhone ProductType or USB id |
| `web/index.html`, `crank-monitor.css`, `crank-monitor.js` | The dashboard (plain HTML/CSS/JS, no build step) |
| `mock_usb_reading.py` | Simulated crank and USB on :8000, for testing without the rig |
| `run.sh` | Starts `usb-reading.py` (or the mock), checks it came up, prints the addresses |

`track-rotation.py` isn't used; `usb-reading.py` now does what it did, plus the dashboard.

## Setup on the Pi

1. Copy the whole folder to the Pi, replacing the old `usb-reading.py`. It needs the
   other `.py` files, the two `.json` files and `web/` next to it.
2. Install the sensor/USB libraries if they aren't already:
   ```
   sudo raspi-config        # Interface Options -> I2C -> Enable
   sudo apt install python3-smbus i2c-tools python3-usb
   ```
3. For iPhone battery data:
   ```
   sudo apt install usbmuxd libimobiledevice-utils
   idevicepair pair        # unlock the phone and tap "Trust"
   ```
   For Android: `sudo apt install adb`, then turn on USB debugging on the device.
4. Run `./run.sh` (or `python3 usb-reading.py`) and open `http://localhost:8080` on the Pi,
   or `http://<pi-ip>:8080` from another device. If USB device names show as
   "(USB error ...)", run it with `sudo`.

Options pass through `run.sh`: `./run.sh --i2c-addr 0x40` for an AS5600L,
`./run.sh --simulate-battery` to skip the phone query, `PORT=8081 ./run.sh` for another port.
`python3 usb-reading.py --help` lists them all.

To test without the rig, run `./run.sh --mock`. It uses a simulated crank and a battery that starts at 42%.

## Where each figure gets its data

| On screen | Source |
|---|---|
| Fig. 1 crank speed | `rpm` from `/api/as5600/history`, last 30 s |
| Fig. 2 power | `power.py` for each sample; 0 W when no device is enumerated |
| Fig. 3 encoder | `current.angle`, `total_revs`, `magnet`; the needle is interpolated between polls using RPM |
| Fig. 4 battery | Last battery % the phone reported, plus the energy delivered since then, so the bar moves between whole-percent updates |
| Hatched projection | Mean power over the window × 30 min × `charge_efficiency` ÷ battery Wh |
| Energy Generated | Power integrated over each sample interval since the crank started turning |
| Table A | `devices.json` lookup + VBUS/current from `power.py` |

## Sessions and dropouts

- **The session follows the crank.** Elapsed Time and Energy Generated start at zero when the
  crank starts turning (≥ `idle_rpm`, default 3 rev/min). They reset to zero once it has been
  below that for `idle_seconds` (default 3 s). Both settings are in `config.json`. While the
  crank is still, the two readouts are dimmed and read 0.
- **The device stays on screen through dropouts.** If the phone disconnects while the crank is
  still turning, its name, specs and battery stay up and Table A shows the state
  **Dropout** in red until it reconnects. The device clears only when the crank stops and the
  phone isn't connected.
- `POST /api/session/reset` ends the session immediately.

## Plugging in a phone

When a phone is plugged in, the dashboard starts pairing it straight away and the status
line under the readouts says what to do on the phone:

- **iPhone:** the Pi runs `idevicepair pair`, which shows **Trust This Computer** on the phone.
  Unlock it, tap Trust and enter the passcode. The Pi retries every 2 s, so pairing finishes and
  the battery appears within a couple of seconds of the tap.
- **Android:** the adb service starts when the dashboard starts. It shows **Allow USB
  debugging?** when the phone is plugged in. Tap Allow and tick "Always allow from this computer".
  USB debugging has to be turned on in Developer options first; no command can do that.

Pairing is saved on both the Pi and the phone, so the same phone isn't asked again, including
after dropouts. Until the battery has been read, the dashboard checks every 2 s
(`battery.retry_interval`), then every 15 s (`battery.interval`).

Unknown phones use the `_default` battery capacity. Add their specs to `devices.json` under the
iPhone ProductType (e.g. `iPhone13,2`) or the Android model (e.g. `SM-T500`).

## When Energy Generated, Fig. 2 and the +30 min estimate read zero

All three come from one power figure. While the crank is turning and power is 0 W, the
Fig. 2 caption says why in red, and the terminal prints the same reason:

- **"no phone connected over USB":** the Pi doesn't see the phone right now. The device and
  battery can still be on screen, because they're held through dropouts.
- **"crank not turning":** the AS5600 reports no rotation.
- **"crank below cutoff_rpm":** only if you set `power.model.cutoff_rpm` above 0 in
  `config.json`. It used to default to 45; the default is now 0 (no cutoff).
- **"INA219 measures no current" / "sees no voltage":** only with `power.source: "ina219"`.

## Battery level troubleshooting

Run `python3 battery.py` on the Pi, as the same user that runs `usb-reading.py`. It checks each
step (tool installed, phone visible, paired or authorized, battery readable) and says which one
fails. The dashboard shows the same reason in the status line under the readouts, prefixed `BATTERY ·`.

- **iPhone:** `sudo apt install usbmuxd libimobiledevice-utils`, unlock the phone, run
  `idevicepair pair`, and tap **Trust**. `idevicepair validate` should then say SUCCESS.
- **Android:** `sudo apt install adb`, turn on Developer options › USB debugging, run
  `adb devices`, and tap **Allow** on the phone. If `usb-reading.py` runs with `sudo`, run
  `sudo adb devices` instead, because root has its own adb key.
- **`--simulate-battery`** turns off phone queries. Don't use it with a real phone.
- **The bar moves slowly even when everything works.** At about 0.8 W from the crank, an
  iPhone 12 gains roughly 1% every 10 minutes, and an unlocked phone with its screen on can use
  as much power as the crank delivers. The phone also reports only whole percents.

If a read fails, the last good value stays on screen marked "· N s ago". It clears when the
device is gone.

## Accuracy

**Power is estimated until you add an INA219.** The AS5600 measures rotation only, not
voltage or current. By default `power.py` estimates power as
`watts_at_ref × (rpm / ref_rpm)²` (`cutoff_rpm` can set a minimum speed; 0 = none). The page labels these values
"EST." To calibrate, crank steadily with a USB meter inline, note the meter's reading and the
RPM shown on the page, and enter both in `config.json`.

To measure power instead, wire an INA219 in series with VBUS (see the header of `power.py`) and set
`"power": {"source": "ina219"}`. Its default address, 0x40, is the same as the AS5600L's. If you
have that sensor variant, bridge A0 on the INA219 to move it to 0x41.

**Battery % comes from the phone, not the generator.** If pairing hasn't been done, or the
phone is locked, Fig. 4 shows "battery not readable" and the bar stays empty.

## API

`GET /api/dashboard` returns:

```json
{
  "time": 1795984212.8,
  "reader":   { "ok": true, "error": null, "url": "http://127.0.0.1:8000" },
  "session":  { "elapsed": 8.0, "energy_mwh": 2.158 },
  "sensor":   { "connected": true, "address": "0x36",
                "current": { "angle": 131.6, "raw": 1497, "rpm": 84.4, "total_revs": 12.4, "magnet": "ok" } },
  "series":   [ { "t": 1795984211.9, "rpm": 84.4, "w": 0.89 } ],
  "power":    { "w": 0.89, "vbus": 5.0, "ma": 178.2, "measured": false },
  "device":   { "attached": true, "state": "Charging", "usb_id": "05ac:12a8",
                "name": "Apple iPhone 12", "model": "A2172", "capacity_wh": 10.78 },
  "battery":  { "reported": 42, "level": 42.02, "charging": true, "source": "ideviceinfo" },
  "projection": { "minutes": 30, "mean_w": 0.96, "wh": 0.41, "pct": 3.79 },
  "config":   { "window_seconds": 30, "dropout_rpm": 45, "rpm_axis_max": 140, "power_axis_max_w": 1.0 }
}
```

The original sensor/USB endpoints are still served on the same port: `/api/status`, `/api/as5600`,
`/api/as5600/history` (`?since=`, `?seconds=`, `?limit=`), `/api/usb`, `/api/usb/events`, `/api/health`.

The page can also run on another machine: `index.html?api=http://<pi-ip>:8080`.
