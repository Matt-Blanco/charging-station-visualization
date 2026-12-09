"""
power.py - power delivered to the USB load, for the crank monitor.

Two sources:

  ModelPower   Estimates power from crank RPM. No extra hardware. Calibrate
               "watts_at_ref" / "ref_rpm" in config.json against a USB meter
               reading at a steady crank (e.g. ~160 mA at 5 V = 0.8 W).

  INA219Power  Measures VBUS voltage and load current with an INA219 board
               wired in series with VBUS between the 5 V buck output and the
               USB-C breakout. Uses the same I2C bus as the AS5600.

               INA219 VCC -> Pi pin 1 (3.3 V)   GND -> pin 6
               INA219 SDA -> pin 3              SCL -> pin 5
               VIN+  -> buck converter 5 V out
               VIN-  -> USB-C breakout VBUS

               Default address is 0x40. That clashes with the AS5600L variant
               (also 0x40); if you use an AS5600L, bridge A0 on the INA219 to
               move it to 0x41.
"""
try:
    import smbus
except ImportError:
    try:
        import smbus2 as smbus
    except ImportError:
        smbus = None


class ModelPower(object):
    measured = False
    name = "model"

    def __init__(self, cfg):
        self.ref_rpm = float(cfg.get("ref_rpm", 80.0))
        self.ref_w = float(cfg.get("watts_at_ref", 0.8))
        # 0 = no cutoff: any turning crank with a phone connected gives an estimate.
        self.cutoff = float(cfg.get("cutoff_rpm", 0.0))
        self.vbus = float(cfg.get("vbus_nominal", 5.0))
        self.max_w = float(cfg.get("max_w", 1.0))

    def read(self, rpm, attached):
        """Estimated power to the phone. 'reason' says why it's 0 W, if it is."""
        rpm = abs(rpm or 0.0)
        zero = {"w": 0.0, "vbus": None, "ma": None, "measured": False}
        if not attached:
            return dict(zero, reason="no phone connected over USB")
        if rpm <= 0.5:
            return dict(zero, reason="crank not turning")
        if rpm < self.cutoff:
            return dict(zero, reason="crank below cutoff_rpm ({0:g} rev/min)".format(self.cutoff))
        w = min(self.max_w, self.ref_w * (rpm / self.ref_rpm) ** 2)
        return {"w": w, "vbus": self.vbus, "ma": w / self.vbus * 1000.0,
                "measured": False, "reason": None}


class INA219Power(object):
    measured = True
    name = "ina219"

    REG_SHUNT = 0x01
    REG_BUS = 0x02

    def __init__(self, cfg):
        if smbus is None:
            raise RuntimeError("smbus / smbus2 not installed")
        self.bus = smbus.SMBus(int(cfg.get("i2c_bus", 1)))
        self.addr = int(str(cfg.get("address", "0x40")), 0)
        self.shunt = float(cfg.get("shunt_ohms", 0.1))
        self._word(self.REG_BUS)  # raises if the chip isn't there

    def _word(self, reg):
        v = self.bus.read_word_data(self.addr, reg)
        return ((v & 0xFF) << 8) | (v >> 8)  # INA219 is big-endian

    def read(self, rpm, attached):
        sh = self._word(self.REG_SHUNT)
        if sh & 0x8000:
            sh -= 0x10000
        shunt_v = sh * 10e-6                      # 10 uV / LSB
        vbus = (self._word(self.REG_BUS) >> 3) * 0.004   # 4 mV / LSB
        ma = shunt_v / self.shunt * 1000.0
        w = max(0.0, vbus * ma / 1000.0)
        reason = None
        if w < 0.001:
            reason = "INA219 measures no current" if vbus > 1 else "INA219 sees no voltage on VBUS"
        return {"w": w, "vbus": vbus, "ma": ma, "measured": True, "reason": reason}


def make_power(cfg):
    """Return the configured power source, falling back to the RPM model."""
    model = ModelPower(cfg.get("model", {}))
    if cfg.get("source", "model") == "ina219":
        try:
            src = INA219Power(cfg.get("ina219", {}))
            print("Power: INA219 at {0}".format(cfg.get("ina219", {}).get("address", "0x40")))
            return src
        except Exception as e:
            print("Power: INA219 unavailable ({0}); using RPM model".format(e))
    else:
        print("Power: estimating from RPM (set power.source to 'ina219' to measure)")
    return model
