"""Phase 4 motor setup: which output drives which motor, spin direction, ESC calibration.

Everything here works with ArduCopter 3.6 (the Pixhawk's firmware) as well as 4.x:

* MAV_CMD_DO_MOTOR_TEST spins one motor in ArduPilot's *test order*: A, B, C, D
  clockwise from the front right (front first on a Plus frame). Throttle is a
  whole percent of the MOT_PWM_MIN..MAX range. The autopilot stops the motor by
  itself when the timeout runs out, so a lost browser can never leave one spinning.
* Output order is fixed in software by swapping SERVOn_FUNCTION values
  (33 = Motor1 ... 36 = Motor4), so a motor on the wrong output needs no rewiring.
* Spin direction cannot be changed from the Pixhawk for plain PWM ESCs; the page
  shows how to swap two motor wires.
* ESC calibration uses ESC_CALIBRATION = 3 (automatic). On the next boot the
  Pixhawk waits for the safety button, sends full throttle for 5 s, then low
  throttle, and stays there until it is power cycled. MAVLink is silent the whole
  time, so the page expects the link to drop.

Safety (docs/PLAN.md, Phase 4): the dashboard password, a props-off and
"I am at the aircraft" acknowledgement that expires, disarmed and landed,
battery present, a throttle cap and a duration cap. On the real aircraft the
whole tool is off unless ``safety.allow_motor_test`` is true (Settings page or local.yaml).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from quad_controller.commands import CommandSender
from quad_controller.config import Config
from quad_controller.logging_setup import log_event
from quad_controller.mavlink import mavlink
from quad_controller.params import ParamClient, ParamError

log = logging.getLogger("quad_controller.motors")

MOTOR_FUNCTION_BASE = 32  # SERVOn_FUNCTION 33..40 = Motor1..Motor8
OUTPUTS = 8  # MAIN OUT 1-8 on a Pixhawk 2.4.8
ACK_VALID_S = 15 * 60
MIN_BATTERY_V = 6.0  # below this the ESCs have no power (or it is USB only)
SPIN_LIMITS = {"MOT_SPIN_ARM": (0.0, 0.3), "MOT_SPIN_MIN": (0.0, 0.4)}
PARAMS_TO_READ = (
    "FRAME_CLASS",
    "FRAME_TYPE",
    "MOT_SPIN_ARM",
    "MOT_SPIN_MIN",
    "MOT_PWM_TYPE",
    "ESC_CALIBRATION",
    "BRD_SAFETYENABLE",  # ArduCopter 3.6
    "BRD_SAFETY_DEFLT",  # its name from 4.1 on
    *(f"SERVO{i}_FUNCTION" for i in range(1, OUTPUTS + 1)),
)


@dataclass(frozen=True)
class Motor:
    letter: str  # ArduPilot test order
    position: str
    number: int  # ArduPilot motor number (SERVOn_FUNCTION = 32 + number)
    direction: str  # "cw" or "ccw", seen from above
    x: int  # -1..1, right is +
    y: int  # -1..1, rear is +


def _flip(motors: list[Motor]) -> list[Motor]:
    swap = {"cw": "ccw", "ccw": "cw"}
    return [Motor(m.letter, m.position, m.number, swap[m.direction], m.x, m.y) for m in motors]


_QUAD_X = [
    Motor("A", "front right", 1, "ccw", 1, -1),
    Motor("B", "rear right", 4, "cw", 1, 1),
    Motor("C", "rear left", 2, "ccw", -1, 1),
    Motor("D", "front left", 3, "cw", -1, -1),
]
LAYOUTS = {
    "Quad X": _QUAD_X,
    "Quad H": _flip(_QUAD_X),
    "Quad +": [
        Motor("A", "front", 3, "cw", 0, -1),
        Motor("B", "right", 1, "ccw", 1, 0),
        Motor("C", "rear", 4, "cw", 0, 1),
        Motor("D", "left", 2, "ccw", -1, 0),
    ],
}
# (FRAME_CLASS, FRAME_TYPE) -> layout. FRAME_CLASS 1 is Quad.
FRAMES = {(1, 1): "Quad X", (1, 3): "Quad H", (1, 0): "Quad +"}


def motor_policy(cfg: Config) -> tuple[bool, str]:
    from quad_controller.commands import flight_commands_allowed

    if flight_commands_allowed(cfg):
        return True, "simulator"
    if cfg.safety.allow_motor_test:
        return True, "real aircraft (safety.allow_motor_test is on)"
    return False, (
        "motor setup is off for the real aircraft. Turn on 'Allow motor setup on the "
        "real quad' in Settings (safety.allow_motor_test) for bench work"
    )


@dataclass
class Result:
    ok: bool
    message: str
    data: dict | None = None

    def as_dict(self) -> dict:
        return {"ok": self.ok, "message": self.message, **(self.data or {})}


class ProfileStore:
    """Per-drone notes (ESC calibration date, chosen test speed), keyed by Pixhawk id."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).expanduser()

    def load(self) -> dict:
        try:
            doc = json.loads(self.path.read_text("utf-8"))
        except (OSError, ValueError):
            return {}
        return doc if isinstance(doc, dict) else {}

    def get(self, key: str) -> dict:
        prof = self.load().get(key)
        return prof if isinstance(prof, dict) else {}

    def update(self, key: str, **values) -> dict:
        doc = self.load()
        prof = doc.get(key) if isinstance(doc.get(key), dict) else {}
        prof.update(values)
        doc[key] = prof
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, indent=2, sort_keys=True), "utf-8")
        tmp.replace(self.path)
        return prof


class MotorSetup:
    def __init__(
        self,
        link,
        *,
        allowed: bool,
        reason: str,
        store: ProfileStore,
        max_test_pct: int = 20,
        max_test_s: float = 3.0,
        default_test_pct: int = 7,
        params: ParamClient | None = None,
    ) -> None:
        self.link = link
        self.allowed = allowed
        self.reason = reason
        self.store = store
        self.max_test_pct = int(max_test_pct)
        self.max_test_s = float(max_test_s)
        self.default_test_pct = int(default_test_pct)
        self.params = params or ParamClient(link)
        self.sender: CommandSender = link.commands or CommandSender(link)
        self.ack_until = 0.0
        # ArduCopter reports "armed" in its heartbeat while a motor test runs. Until
        # this time that is our own test, not someone arming the aircraft.
        self.test_until = 0.0
        self.original: dict[str, float] = {}  # values before our first change, for Undo
        self.uid: str | None = None
        self._asked_uid = False
        self._lock = asyncio.Lock()
        link.subscribe(self._on_message)

    # ----- reading -------------------------------------------------------

    def _on_message(self, msg) -> None:
        if msg.get_type() == "AUTOPILOT_VERSION" and getattr(msg, "uid", 0):
            self.uid = f"{msg.uid:016x}"

    @property
    def profile_key(self) -> str:
        return self.uid or "default"

    async def _identify(self) -> None:
        if self.uid is not None or self._asked_uid:
            return
        self._asked_uid = True  # SITL has no uid; don't wait for it on every page load
        # MAV_CMD_REQUEST_AUTOPILOT_CAPABILITIES works on 3.6 and 4.x.
        self.link.command_long(mavlink.MAV_CMD_REQUEST_AUTOPILOT_CAPABILITIES, [1])
        deadline = time.monotonic() + 1.5
        while self.uid is None and time.monotonic() < deadline:
            await asyncio.sleep(0.05)

    async def describe(self) -> dict:
        """Frame, motor layout, which output drives each motor, and current settings."""
        base = {
            "allowed": self.allowed,
            "reason": self.reason,
            "limits": {"max_test_pct": self.max_test_pct, "max_test_s": self.max_test_s},
        }
        if not self._link_ok():
            return {**base, "connected": False}
        await self._identify()
        values = {
            k: None if v is None else round(v, 4)
            for k, v in (await self.params.get_many(list(PARAMS_TO_READ))).items()
        }
        fclass, ftype = values.get("FRAME_CLASS"), values.get("FRAME_TYPE")
        frame = FRAMES.get((_int(fclass), _int(ftype)))
        outputs = self._outputs(values)
        prof = self.store.get(self.profile_key)
        motors = []
        for m in LAYOUTS.get(frame, []):
            motors.append({**asdict(m), "output": outputs.get(m.number)})
        return {
            **base,
            "connected": True,
            "drone": self.profile_key,
            "frame": frame,
            "frame_class": fclass,
            "frame_type": ftype,
            "motors": motors,
            "params": values,
            "profile": prof,
            "test_pct": int(prof.get("test_pct") or self.default_test_pct),
            "changes": self.changes(),
            "ack_valid_s": max(0, round(self.ack_until - time.monotonic())),
            "pixhawk_on_usb": _usb(getattr(self.link, "connection", "")),
        }

    def _outputs(self, values: dict) -> dict[int, int]:
        """Motor number -> output channel, from SERVOn_FUNCTION."""
        out: dict[int, int] = {}
        for ch in range(1, OUTPUTS + 1):
            fn = _int(values.get(f"SERVO{ch}_FUNCTION"))
            if fn is not None and MOTOR_FUNCTION_BASE < fn <= MOTOR_FUNCTION_BASE + 8:
                out.setdefault(fn - MOTOR_FUNCTION_BASE, ch)
        return out

    def changes(self) -> list[dict]:
        def r(v):
            return None if v is None else round(v, 4)

        return [
            {"param": k, "was": r(v), "now": r(self.params.values.get(k))}
            for k, v in sorted(self.original.items())
            if self.params.values.get(k) != v
        ]

    # ----- safety --------------------------------------------------------

    def _link_ok(self) -> bool:
        return self.link.watchdog.status.value in ("up", "degraded")

    def checks(self) -> list[dict]:
        s = self.link.state
        volts = s.battery.voltage_v
        return [
            {"id": "link", "ok": self._link_ok(), "label": "Pixhawk connected"},
            {
                "id": "disarmed",
                "ok": not s.heartbeat.armed or time.monotonic() < self.test_until,
                "label": "Disarmed and landed",
            },
            {
                "id": "battery",
                "ok": volts is not None and volts >= MIN_BATTERY_V,
                "label": "Battery connected",
                "detail": None if volts is None else f"{volts:.1f} V",
            },
            {
                "id": "ack",
                "ok": time.monotonic() < self.ack_until,
                "label": "Props off and someone at the aircraft",
            },
        ]

    def _require(self, *ids: str) -> None:
        if not self.allowed:
            raise PermissionError(self.reason)
        failed = [c for c in self.checks() if c["id"] in ids and not c["ok"]]
        if failed:
            raise PermissionError("Not ready: " + ", ".join(c["label"].lower() for c in failed))

    def acknowledge(self, props_off: bool, at_aircraft: bool) -> Result:
        if not self.allowed:
            raise PermissionError(self.reason)
        if props_off is not True or at_aircraft is not True:
            self.ack_until = 0.0
            return Result(False, "Both boxes must be ticked.")
        self.ack_until = time.monotonic() + ACK_VALID_S
        log_event(log, logging.INFO, "motor_setup_ack", valid_s=ACK_VALID_S)
        return Result(True, "Confirmed for 15 minutes.", {"ack_valid_s": ACK_VALID_S})

    # ----- motor test ----------------------------------------------------

    def _motor(self, letter: str, frame: str | None) -> Motor:
        for m in LAYOUTS.get(frame or "", _QUAD_X):
            if m.letter == letter:
                return m
        raise ValueError(f"unknown motor {letter!r}")

    async def spin(self, letter: str, pct, seconds) -> Result:
        if not isinstance(letter, str) or letter not in "ABCD" or len(letter) != 1:
            raise ValueError("motor must be A, B, C or D")
        if isinstance(pct, bool) or not isinstance(pct, int | float):
            raise ValueError("pct must be a number")
        if isinstance(seconds, bool) or not isinstance(seconds, int | float):
            raise ValueError("seconds must be a number")
        pct = int(round(pct))
        if not 1 <= pct <= self.max_test_pct:
            raise ValueError(f"test throttle must be 1 to {self.max_test_pct}%")
        if not 0.2 <= seconds <= self.max_test_s:
            raise ValueError(f"test time must be 0.2 to {self.max_test_s:g} s")
        self._require("link", "disarmed", "battery", "ack")
        seq = "ABCD".index(letter) + 1
        res = await self.sender.send(
            mavlink.MAV_CMD_DO_MOTOR_TEST,
            seq,
            mavlink.MOTOR_TEST_THROTTLE_PERCENT,
            pct,
            float(seconds),
            0,
            0,
            permit=True,
        )
        log_event(
            log,
            logging.INFO if res.ok else logging.WARNING,
            "motor_test",
            motor=letter,
            pct=pct,
            seconds=seconds,
            result=res.result_name,
        )
        if res.ok:
            self.test_until = time.monotonic() + float(seconds) + 1.5
            return Result(True, f"Motor {letter} spinning at {pct}% for {seconds:g} s.")
        return Result(False, f"Motor test refused: {res.result_name}{self._autopilot_says()}")

    async def stop(self) -> Result:
        """Zero throttle with zero timeout ends any running test on the next loop."""
        res = await self.sender.send(
            mavlink.MAV_CMD_DO_MOTOR_TEST,
            1,
            mavlink.MOTOR_TEST_THROTTLE_PERCENT,
            0,
            0.0,
            0,
            0,
            permit=True,
            retries=2,
            timeout_s=0.5,
        )
        self.test_until = min(self.test_until, time.monotonic() + 1.5)
        log_event(log, logging.WARNING, "motor_test_stop", result=res.result_name)
        return Result(True, "Stop sent.")

    def _autopilot_says(self) -> str:
        now = time.monotonic()
        for m in reversed(self.link.state.messages):
            if now - m.t > 3.0:
                break
            text = m.text.lower()
            if "motor test" in text or "esc" in text or m.severity <= 2:
                return f". Autopilot says: {m.text}"
        return ""

    # ----- output order --------------------------------------------------

    async def swap(self, first: str, second: str, frame: str | None) -> Result:
        """Swap which outputs drive two motors, so each lands where it belongs."""
        if first == second:
            raise ValueError("pick two different motors")
        self._require("link", "disarmed")
        m1, m2 = self._motor(first, frame), self._motor(second, frame)
        async with self._lock:
            values = await self.params.get_many(
                [f"SERVO{ch}_FUNCTION" for ch in range(1, OUTPUTS + 1)]
            )
            outputs = self._outputs(values)
            ch1, ch2 = outputs.get(m1.number), outputs.get(m2.number)
            if ch1 is None or ch2 is None:
                return Result(False, "Could not find the outputs for those motors.")
            p1, p2 = f"SERVO{ch1}_FUNCTION", f"SERVO{ch2}_FUNCTION"
            for p in (p1, p2):
                self.original.setdefault(p, values[p])
            try:
                await self.params.set(p1, MOTOR_FUNCTION_BASE + m2.number)
                await self.params.set(p2, MOTOR_FUNCTION_BASE + m1.number)
            except ParamError as exc:
                return Result(False, str(exc))
        # ArduCopter re-reads output functions about once a second while disarmed.
        await asyncio.sleep(1.5)
        return Result(
            True,
            f"Output {ch1} now drives motor {second} and output {ch2} drives motor {first}.",
            {"changes": self.changes()},
        )

    # ----- settings ------------------------------------------------------

    async def set_spin(self, values: dict) -> Result:
        self._require("link", "disarmed")
        clean: dict[str, float] = {}
        for name, val in values.items():
            if name not in SPIN_LIMITS:
                raise ValueError(f"{name} cannot be set here")
            if isinstance(val, bool) or not isinstance(val, int | float):
                raise ValueError(f"{name} must be a number")
            lo, hi = SPIN_LIMITS[name]
            if not lo <= val <= hi:
                raise ValueError(f"{name} must be {lo:g} to {hi:g}")
            clean[name] = round(float(val), 3)
        arm = clean.get("MOT_SPIN_ARM", self.params.values.get("MOT_SPIN_ARM"))
        smin = clean.get("MOT_SPIN_MIN", self.params.values.get("MOT_SPIN_MIN"))
        if arm is not None and smin is not None and arm > smin:
            raise ValueError("MOT_SPIN_ARM must not be above MOT_SPIN_MIN")
        async with self._lock:
            current = await self.params.get_many(list(clean))
            try:
                for name, val in clean.items():
                    if current.get(name) is not None:
                        self.original.setdefault(name, current[name])
                    await self.params.set(name, val)
            except ParamError as exc:
                return Result(False, str(exc))
        return Result(True, "Saved to the Pixhawk.", {"changes": self.changes()})

    async def undo(self) -> Result:
        self._require("link", "disarmed")
        async with self._lock:
            try:
                for name, val in sorted(self.original.items()):
                    await self.params.set(name, val)
            except ParamError as exc:
                return Result(False, str(exc))
            self.original.clear()
        return Result(True, "Restored the original settings.", {"changes": []})

    def save_profile(self, **values) -> Result:
        allowed = {"test_pct", "spin_start_pct", "motors_checked_at"}
        clean = {k: v for k, v in values.items() if k in allowed}
        if "test_pct" in clean:
            pct = clean["test_pct"]
            if isinstance(pct, bool) or not isinstance(pct, int | float):
                raise ValueError("test_pct must be a number")
            if not 1 <= pct <= self.max_test_pct:
                raise ValueError(f"test_pct must be 1 to {self.max_test_pct}")
            clean["test_pct"] = int(pct)
        if "spin_start_pct" in clean:
            starts = clean["spin_start_pct"]
            if not isinstance(starts, dict) or not all(
                k in "ABCD" and isinstance(v, int | float) for k, v in starts.items()
            ):
                raise ValueError("spin_start_pct must map motor letters to numbers")
        if "motors_checked_at" in clean:
            clean["motors_checked_at"] = _now_iso()
        prof = self.store.update(self.profile_key, **clean)
        return Result(True, "Saved.", {"profile": prof})

    # ----- ESC calibration -----------------------------------------------

    async def esc_start(self, usb_powered: bool) -> Result:
        """Arm ESC calibration for the next boot; reboot now when the Pixhawk runs on USB."""
        self._require("link", "disarmed", "ack")
        volts = self.link.state.battery.voltage_v
        if usb_powered and volts is not None and volts >= MIN_BATTERY_V:
            return Result(False, f"Unplug the battery first. It still reads {volts:.1f} V.")
        async with self._lock:
            try:
                await self.params.set("ESC_CALIBRATION", 3)
            except ParamError as exc:
                return Result(False, str(exc))
        log_event(log, logging.WARNING, "esc_calibration_armed", usb_powered=usb_powered)
        if not usb_powered:
            return Result(
                True,
                "Calibration is set for the next power-up. Unplug the battery, then plug it in.",
            )
        res = await self.sender.send(
            mavlink.MAV_CMD_PREFLIGHT_REBOOT_SHUTDOWN, 1, 0, permit=True, retries=1
        )
        if not res.ok and res.result is not None:
            return Result(False, f"Reboot refused: {res.result_name}{self._autopilot_says()}")
        return Result(True, "Rebooting the Pixhawk into ESC calibration.")

    async def esc_cancel(self) -> Result:
        if not self._link_ok():
            return Result(True, "The Pixhawk clears calibration mode by itself on its next boot.")
        try:
            await self.params.set("ESC_CALIBRATION", 0)
        except ParamError as exc:
            return Result(False, str(exc))
        return Result(True, "Calibration mode is off.")

    async def esc_finish(self) -> Result:
        """After the power cycle: calibration mode must have cleared itself."""
        if not self._link_ok():
            return Result(False, "Waiting for the Pixhawk to come back.")
        await self._identify()
        val = await self.params.get("ESC_CALIBRATION")
        if val is None:
            return Result(False, "Could not read ESC_CALIBRATION.")
        if int(val) == 3:
            return Result(
                False,
                "The Pixhawk has not run the calibration yet (ESC_CALIBRATION is still 3).",
            )
        prof = self.store.update(self.profile_key, esc_calibrated_at=_now_iso())
        return Result(True, "ESC calibration recorded.", {"profile": prof})

    # ----- dispatcher for the web endpoint --------------------------------

    async def run(self, action: str, doc: dict) -> Result:
        frame = doc.get("frame") if isinstance(doc.get("frame"), str) else None
        if action == "ack":
            return self.acknowledge(doc.get("props_off"), doc.get("at_aircraft"))
        if action == "spin":
            return await self.spin(doc.get("motor"), doc.get("pct"), doc.get("seconds", 2))
        if action == "stop":
            return await self.stop()
        if action == "swap":
            return await self.swap(str(doc.get("a", "")), str(doc.get("b", "")), frame)
        if action == "set_spin":
            vals = doc.get("values")
            if not isinstance(vals, dict):
                raise ValueError("values must be an object")
            return await self.set_spin(vals)
        if action == "undo":
            return await self.undo()
        if action == "profile":
            vals = doc.get("values")
            if not isinstance(vals, dict):
                raise ValueError("values must be an object")
            return self.save_profile(**vals)
        if action == "esc_start":
            return await self.esc_start(bool(doc.get("usb_powered")))
        if action == "esc_cancel":
            return await self.esc_cancel()
        if action == "esc_finish":
            return await self.esc_finish()
        raise ValueError(f"unknown action {action!r}")


def _usb(connection: str) -> bool:
    """A Pixhawk on USB (ttyACM) is powered by the Pi, not by the flight battery."""
    c = connection.lower()
    return "ttyacm" in c or "usb" in c


def _int(v) -> int | None:
    return None if v is None else int(round(v))


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")
