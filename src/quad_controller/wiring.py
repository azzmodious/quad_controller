"""Wiring guide: one Pixhawk connection per step, each confirmed by live telemetry.

The page (static/wiring.html) walks through the F450 kit wiring from
docs/hardware/f450-kit.md: power module, ESCs, safety switch, buzzer, GPS and
compass, RC receiver, then the Pi on TELEM2. :meth:`WiringGuide.checks`
turns what the autopilot reports into a verdict per step:

* power   battery voltage from SYS_STATUS
* esc     nothing to read until a motor spins, so the page asks the person and
          points at the motor wizard
* switch  SYS_STATUS MOTOR_OUTPUTS "enabled" flips on when the safety switch is
          pressed (ArduCopter 3.6 sensors.cpp; also in 4.x)
* buzzer  we send PLAY_TUNE and the person says whether they heard it
* gps     GPS_RAW_INT fix type (1 = GPS seen, no fix) plus the compass bit
* rc      RC_CHANNELS, and whether the sticks have moved since the step started
* telem2  the link runs over the Pi's UART rather than USB

Nothing here moves a motor. The only thing it sends is a buzzer tune.
"""

from __future__ import annotations

import time
from typing import Any

from quad_controller.state import SENSOR_MAG, SENSOR_MOTOR_OUTPUTS, SENSOR_RC_RECEIVER

# A short rising arpeggio in ArduPilot's MML (fits the 3.6 30-char PLAY_TUNE field).
TEST_TUNE = "MFT200L8O4CEG>C"
STICK_MOVE_US = 250  # a channel that moved this far counts as "moved"
STEPS = ("power", "esc", "switch", "buzzer", "gps", "rc", "telem2")


def is_usb(connection: str) -> bool:
    c = connection.lower()
    return "ttyacm" in c or "usb" in c or c.startswith("com")


def is_pi_uart(connection: str) -> bool:
    c = connection.lower()
    return any(name in c for name in ("ttyama", "serial0", "ttys0"))


class WiringGuide:
    def __init__(self, link, connection: str) -> None:
        self.link = link
        self.connection = connection
        self.tune_sent_at: float | None = None
        self.reset()
        link.subscribe(self._on_message)

    def reset(self) -> None:
        """Start the press-the-switch and wiggle-the-sticks checks over."""
        self.saw_outputs_off = False
        self.switch_pressed = False
        self.rc_min: dict[int, int] = {}
        self.rc_max: dict[int, int] = {}

    def _on_message(self, msg) -> None:
        kind = msg.get_type()
        if kind == "SYS_STATUS":
            on = bool(msg.onboard_control_sensors_enabled & SENSOR_MOTOR_OUTPUTS)
            if not on:
                self.saw_outputs_off = True
            elif self.saw_outputs_off:
                self.switch_pressed = True
        elif kind == "RC_CHANNELS":
            for i in range(1, 5):
                v = int(getattr(msg, f"chan{i}_raw"))
                if v in (0, 0xFFFF):
                    continue
                self.rc_min[i] = min(v, self.rc_min.get(i, v))
                self.rc_max[i] = max(v, self.rc_max.get(i, v))

    # ----- actions ---------------------------------------------------------

    def play_tune(self) -> bool:
        tune = TEST_TUNE.encode()
        ok = self.link.send(
            lambda m: m.play_tune_send(self.link.target_system, self.link.target_component, tune)
        )
        if ok:
            self.tune_sent_at = time.time()
        return ok

    def run(self, action: str) -> dict:
        if action == "tune":
            if not self.play_tune():
                raise ValueError("no link to the Pixhawk, so the tune was not sent")
            return {"sent": True}
        if action == "reset":
            self.reset()
            return {"reset": True}
        raise ValueError(f"unknown action {action!r}")

    # ----- checks ----------------------------------------------------------

    def checks(self, now: float | None = None) -> dict[str, Any]:
        now = time.monotonic() if now is None else now
        s = self.link.state
        up = not s.heartbeat.is_stale(now)
        out: dict[str, Any] = {
            "link_up": up,
            "connection": self.connection,
            "usb": is_usb(self.connection),
            "steps": {},
            "rc": s.rc.channels[:8] if not s.rc.is_stale(now) else [],
        }
        st = out["steps"]

        b = s.battery
        v = None if b.is_stale(now) else b.voltage_v
        if v is not None and v >= 6.0:
            cells = max(1, round(v / 3.9))
            st["power"] = _ok(
                [
                    ("Battery voltage", f"{v:.2f} V ({cells}S, {v / cells:.2f} V/cell)"),
                    ("Current sensor", "-" if b.current_a is None else f"{b.current_a:.1f} A"),
                ]
            )
        elif v is not None:
            st["power"] = _wait(
                f"Pixhawk sees {v:.2f} V: it is on USB power. Plug in the flight battery."
            )
        else:
            st["power"] = _wait("Waiting for battery readings from the Pixhawk...")

        st["esc"] = {
            "ok": False,
            "manual": True,
            "rows": [],
            "hint": "ESCs can't be seen until a motor spins. Listen for their start-up beeps "
            "when the battery goes in, then confirm here. The motor wizard checks order and "
            "direction.",
        }

        sn = s.sensors
        if self.switch_pressed:
            st["switch"] = _ok([("Safety switch", "pressed, outputs enabled")])
        elif sn.is_stale(now):
            st["switch"] = _wait("Waiting for status from the Pixhawk...")
        elif sn.outputs_enabled:
            st["switch"] = _wait(
                "Outputs are already enabled. Either the switch was pressed earlier "
                "(reboot the Pixhawk and press it again) or the switch is turned off "
                "(BRD_SAFETYENABLE=0).",
                manual=True,
            )
        else:
            st["switch"] = _wait("Press and hold the safety switch for 2 s...")

        st["buzzer"] = {
            "ok": False,
            "manual": True,
            "rows": [],
            "tune_sent": self.tune_sent_at,
            "hint": "Press Play test tune, then tell us if you heard it.",
        }

        g = s.gps
        if g.is_stale(now) or g.fix_type == 0:
            st["gps"] = _wait("Looking for the GPS...")
        else:
            mag = (
                "found"
                if sn.healthy(SENSOR_MAG)
                else ("found, not healthy yet" if sn.has(SENSOR_MAG) else "not found")
            )
            rows = [
                ("GPS", f"detected, {g.fix_name.replace('_', ' ')}, {g.satellites or 0} sats"),
                ("Compass", mag),
            ]
            if g.hdop is not None:
                rows.append(("HDOP", f"{g.hdop:.1f}"))
            st["gps"] = {
                "ok": sn.has(SENSOR_MAG) or sn.is_stale(now),
                "manual": False,
                "rows": [list(r) for r in rows],
                "hint": "" if sn.has(SENSOR_MAG) else "Plug the 4-pin lead into I2C.",
            }
            if not st["gps"]["ok"]:
                st["gps"]["hint"] = "GPS found but no compass. Plug the 4-pin lead into I2C."

        rc = s.rc
        live = [c for c in rc.channels[:8] if c not in (0, 0xFFFF)] if not rc.is_stale(now) else []
        moved = sorted(i for i in self.rc_min if self.rc_max[i] - self.rc_min[i] >= STICK_MOVE_US)
        receiver = sn.has(SENSOR_RC_RECEIVER) or len(live) >= 4
        if not receiver:
            st["rc"] = _wait("Waiting for RC input... (transmitter on, PPM output, lead in RC IN)")
        elif len(moved) < 4:
            st["rc"] = {
                "ok": False,
                "manual": False,
                "rows": [["Receiver", f"{len(live)} channels"], ["Sticks moved", _chs(moved)]],
                "hint": "Move both sticks to every corner.",
            }
        else:
            st["rc"] = _ok([("Receiver", f"{len(live)} channels"), ("Sticks moved", _chs(moved))])

        if is_pi_uart(self.connection) and up:
            st["telem2"] = _ok(
                [("Link", f"{self.connection}"), ("Heartbeat", f"{s.heartbeat.count} received")]
            )
        elif is_pi_uart(self.connection):
            st["telem2"] = _wait(f"Set to {self.connection} but no heartbeat yet. Check TX/RX.")
        elif is_usb(self.connection):
            st["telem2"] = _wait(
                f"The link still runs over USB ({self.connection}). Wire TELEM2, then set "
                "the connection to /dev/ttyAMA0 in config/local.yaml and restart."
            )
        else:
            st["telem2"] = _wait(
                f"The link runs over {self.connection} (simulator or network), "
                "so there is nothing to check here.",
                manual=True,
            )
        return out


def _ok(rows) -> dict:
    return {"ok": True, "manual": False, "rows": [list(r) for r in rows], "hint": ""}


def _wait(hint: str, manual: bool = False) -> dict:
    return {"ok": False, "manual": manual, "rows": [], "hint": hint}


def _chs(moved: list[int]) -> str:
    names = {1: "roll", 2: "pitch", 3: "throttle", 4: "yaw"}
    return ", ".join(names[i] for i in moved) if moved else "none yet"
