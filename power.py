"""
power.py - power delivered to the USB load, for the crank monitor.

Power is always estimated from crank RPM, so Fig. 2, Energy Generated and the
projection follow the crank smoothly, including while a phone drops off USB
and re-enumerates. Calibrate "watts_at_ref" / "ref_rpm" in config.json against
a USB meter reading at a steady crank (e.g. ~160 mA at 5 V = 0.8 W).
"""


class ModelPower(object):
    measured = False
    name = "model"

    def __init__(self, cfg):
        self.ref_rpm = float(cfg.get("ref_rpm", 80.0))
        self.ref_w = float(cfg.get("watts_at_ref", 0.8))
        # 0 = no cutoff: any turning crank gives an estimate.
        self.cutoff = float(cfg.get("cutoff_rpm", 0.0))
        self.vbus = float(cfg.get("vbus_nominal", 5.0))
        self.max_w = float(cfg.get("max_w", 1.0))

    def read(self, rpm):
        """Estimated power from crank speed. 'reason' says why it's 0 W, if it is."""
        rpm = abs(rpm or 0.0)
        zero = {"w": 0.0, "vbus": None, "ma": None, "measured": False}
        if rpm <= 0.5:
            return dict(zero, reason="crank not turning")
        if rpm < self.cutoff:
            return dict(zero, reason="crank below cutoff_rpm ({0:g} rev/min)".format(self.cutoff))
        w = min(self.max_w, self.ref_w * (rpm / self.ref_rpm) ** 2)
        return {"w": w, "vbus": self.vbus, "ma": w / self.vbus * 1000.0,
                "measured": False, "reason": None}


def make_power(cfg):
    """Return the RPM power model."""
    if cfg.get("source", "model") != "model":
        print("Power: power.source '{0}' ignored; estimating from RPM".format(cfg.get("source")))
    else:
        print("Power: estimating from RPM")
    return ModelPower(cfg.get("model", {}))
