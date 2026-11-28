"""Dashboard commands: arm, takeoff, land, RTL, disarm and mode changes.

Every command goes through ArduPilot modes, so the RC transmitter's mode switch
can always take control back. Nothing here writes motor outputs.

Safety gate (see docs/PLAN.md, Phase 2 and Phase 5):

* SITL over the network: allowed.
* The real aircraft: refused unless ``safety.allow_real_aircraft_arming`` is
  true, which stays false until Phase 5 (failsafes) passes.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

from quad_controller.commands import CommandBlocked, CommandResult, CommandSender
from quad_controller.config import Config
from quad_controller.logging_setup import log_event

log = logging.getLogger("quad_controller.control")

# Modes the dashboard offers. AUTO comes with missions (Phase 7).
MODES = ("STABILIZE", "ALT_HOLD", "LOITER", "GUIDED", "RTL", "LAND")
# Changing into these can make the aircraft move by itself, so the page asks
# for a slide-to-confirm first.
CONFIRM_MODES = frozenset({"GUIDED", "AUTO"})
TAKEOFF_RANGE_M = (1.0, 50.0)
ACTIONS = ("arm", "disarm", "takeoff", "land", "rtl", "mode")


def command_policy(cfg: Config) -> tuple[bool, str]:
    """Whether the dashboard may send flight commands on this target, and why."""
    from quad_controller.commands import flight_commands_allowed

    if flight_commands_allowed(cfg):
        return True, "simulator"
    if cfg.safety.allow_real_aircraft_arming:
        return True, "real aircraft (safety.allow_real_aircraft_arming is on)"
    return False, "real aircraft: commands stay locked until the Phase 5 safety checks pass"


@dataclass
class Outcome:
    ok: bool
    message: str
    steps: list[dict]

    def as_dict(self) -> dict:
        return {"ok": self.ok, "message": self.message, "steps": self.steps}


class Controller:
    def __init__(self, link, *, allowed: bool, reason: str) -> None:
        self.link = link
        self.allowed = allowed
        self.reason = reason
        self.sender: CommandSender = link.commands or CommandSender(link)
        self._lock = asyncio.Lock()

    def policy(self) -> dict:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "modes": list(MODES),
            "confirm_modes": sorted(CONFIRM_MODES),
            "takeoff_range_m": list(TAKEOFF_RANGE_M),
        }

    async def run(self, action: str, *, mode: str | None = None, alt_m=None) -> Outcome:
        """Validate and run one dashboard action. Raises ValueError on bad input."""
        if action not in ACTIONS:
            raise ValueError(f"unknown action {action!r}")
        if action == "mode":
            mode = (mode or "").upper()
            if mode not in MODES:
                raise ValueError(f"mode must be one of {', '.join(MODES)}")
        if action == "takeoff":
            if isinstance(alt_m, bool) or not isinstance(alt_m, int | float):
                raise ValueError("alt_m must be a number")
            lo, hi = TAKEOFF_RANGE_M
            if not lo <= alt_m <= hi:
                raise ValueError(f"takeoff altitude must be {lo:g} to {hi:g} m")
        if not self.allowed:
            raise PermissionError(self.reason)
        if self.link.watchdog.status.value not in ("up", "degraded"):
            return Outcome(False, "No link to the autopilot.", [])
        if self._lock.locked():
            return Outcome(False, "Another command is still running.", [])
        async with self._lock:
            started = time.monotonic()
            steps: list[dict] = []
            try:
                outcome = await self._run(action, mode, alt_m, steps)
            except CommandBlocked as exc:
                outcome = Outcome(False, str(exc), steps)
        log_event(
            log,
            logging.INFO if outcome.ok else logging.WARNING,
            "dashboard_command",
            action=action,
            mode=mode,
            alt_m=alt_m,
            ok=outcome.ok,
            message=outcome.message,
            seconds=round(time.monotonic() - started, 2),
        )
        return outcome

    async def _step(self, steps: list[dict], what: str, coro) -> CommandResult:
        res: CommandResult = await coro
        steps.append({"step": what, "ok": res.ok, "result": res.result_name})
        return res

    async def _run(self, action, mode, alt_m, steps) -> Outcome:
        hb = self.link.state.heartbeat
        s = self.sender
        if action == "arm":
            res = await self._step(steps, "arm", s.arm(True))
            return self._done(res, "Armed.", "Arming refused")
        if action == "disarm":
            res = await self._step(steps, "disarm", s.arm(False))
            return self._done(
                res, "Disarmed.", "Disarm refused (ArduCopter only disarms on the ground)"
            )
        if action == "land":
            res = await self._step(steps, "mode LAND", s.set_mode("LAND"))
            return self._done(res, "Landing.", "LAND refused")
        if action == "rtl":
            res = await self._step(steps, "mode RTL", s.set_mode("RTL"))
            return self._done(res, "Returning to launch.", "RTL refused")
        if action == "mode":
            res = await self._step(steps, f"mode {mode}", s.set_mode(mode))
            return self._done(res, f"Mode {mode}.", f"Mode {mode} refused")
        # takeoff: GUIDED, arm, climb. Each step stops the sequence if refused.
        if hb.mode != "GUIDED":
            res = await self._step(steps, "mode GUIDED", s.set_mode("GUIDED"))
            if not res.ok:
                return self._done(res, "", "Could not switch to GUIDED")
        if not hb.armed:
            res = await self._step(steps, "arm", s.arm(True))
            if not res.ok:
                return self._done(res, "", "Arming refused")
            if not await self._wait(lambda: self.link.state.heartbeat.armed, 3.0):
                return Outcome(False, "The autopilot accepted arming but did not arm.", steps)
        res = await self._step(steps, f"takeoff {alt_m:g} m", s.takeoff(float(alt_m)))
        return self._done(res, f"Taking off to {alt_m:g} m.", "Takeoff refused")

    def _done(self, res: CommandResult, ok_text: str, fail_text: str) -> Outcome:
        if res.ok:
            return Outcome(True, ok_text, [])
        why = self._prearm_hint()
        return Outcome(False, f"{fail_text}: {res.result_name}{why}", [])

    def _prearm_hint(self) -> str:
        """The autopilot explains refusals in STATUSTEXT (e.g. "PreArm: GPS not healthy")."""
        now = time.monotonic()
        for m in reversed(self.link.state.messages):
            if now - m.t > 3.0:
                break
            if m.severity <= 4 or "arm" in m.text.lower():
                return f". Autopilot says: {m.text}"
        return ""

    async def _wait(self, pred, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while not pred():
            if time.monotonic() > deadline:
                return False
            await asyncio.sleep(0.1)
        return True
