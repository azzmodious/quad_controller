"""Phase 4 motor setup against a live ArduCopter SITL.

Spins each motor through MotorSetup and checks, on SERVO_OUTPUT_RAW, that the
right output channel went up. Then swaps two outputs the way the wizard's
"fix in software" button does, checks the motor moved, and undoes it.
"""

from __future__ import annotations

import asyncio
import os
import time

import pytest

from quad_controller.cli import _open_link
from quad_controller.config import load_config
from quad_controller.motors import MotorSetup, ProfileStore, motor_policy

pytestmark = [
    pytest.mark.sitl,
    pytest.mark.skipif(os.environ.get("QC_SITL") != "1", reason="set QC_SITL=1 with SITL running"),
]


async def _until(pred, timeout, what):
    deadline = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out after {timeout}s waiting for {what}")
        await asyncio.sleep(0.1)


def test_motor_setup_on_sitl(tmp_path):
    asyncio.run(_motors(tmp_path))


async def _motors(tmp_path):
    cfg = load_config(target="sitl", env={})
    allowed, reason = motor_policy(cfg)
    assert allowed
    link = _open_link(cfg)
    link.streams["SERVO_OUTPUT_RAW"] = 10.0
    servo: dict[int, int] = {}

    def on_msg(msg):
        if msg.get_type() == "SERVO_OUTPUT_RAW":
            for ch in range(1, 9):
                servo[ch] = getattr(msg, f"servo{ch}_raw")

    link.subscribe(on_msg)
    setup = MotorSetup(link, allowed=allowed, reason=reason, store=ProfileStore(tmp_path / "m"))
    async with link:
        assert await link.wait_connected(30)
        await _until(lambda: link.state.battery.voltage_v, 30, "battery voltage")
        await _until(lambda: not link.state.heartbeat.armed, 120, "disarmed")
        await _until(lambda: len(servo) == 8, 15, "SERVO_OUTPUT_RAW")

        doc = await setup.describe()
        # scripts/sitl.sh flies the "+" model; the wizard handles X, + and H alike.
        assert doc["frame"] in ("Quad +", "Quad X"), doc
        outputs = {m["letter"]: m["output"] for m in doc["motors"]}
        # Default outputs: motor N on output N.
        assert outputs == {m["letter"]: m["number"] for m in doc["motors"]}
        assert setup.acknowledge(True, True).ok

        async def spun(letter: str) -> int:
            """Spin one motor at 15% and return the output channel that went up."""
            await _until(lambda: max(servo[ch] for ch in range(1, 5)) < 1150, 10, "motors idle")
            res = None
            for _ in range(20):  # SITL can still be finishing its own start-up checks
                res = await setup.spin(letter, 15, 1.5)
                if res.ok:
                    break
                await asyncio.sleep(1)
            assert res and res.ok, res and res.message
            seen: set[int] = set()
            deadline = time.monotonic() + 1.2
            while time.monotonic() < deadline:
                seen |= {ch for ch in range(1, 5) if servo.get(ch, 0) > 1100}
                await asyncio.sleep(0.05)
            await setup.stop()
            assert len(seen) == 1, f"motor {letter}: outputs {seen} went up"
            return seen.pop()

        for letter, ch in outputs.items():
            assert await spun(letter) == ch

        res = await setup.swap("B", "C", doc["frame"])
        assert res.ok, res.message
        assert await spun("B") == outputs["C"]  # motor B now on the output motor C had
        assert await spun("C") == outputs["B"]
        assert (await setup.undo()).ok
        assert await spun("B") == outputs["B"]
