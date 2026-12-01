"""Wiring guide checks against a live ArduCopter SITL.

SITL has a simulated battery, GPS and compass, so those steps should pass on
their own; the TELEM2 step should say there is nothing to check on a network
link; and the buzzer tune should go out.
"""

from __future__ import annotations

import asyncio
import os
import time

import pytest

from quad_controller.cli import _open_link
from quad_controller.config import load_config
from quad_controller.wiring import WiringGuide

pytestmark = [
    pytest.mark.sitl,
    pytest.mark.skipif(os.environ.get("QC_SITL") != "1", reason="set QC_SITL=1 with SITL running"),
]


def test_wiring_checks_on_sitl():
    asyncio.run(_run())


async def _run():
    cfg = load_config(target="sitl", env={})
    link = _open_link(cfg)
    guide = WiringGuide(link, cfg.target.connection)
    async with link:
        deadline = time.monotonic() + 60
        while True:
            steps = guide.checks()["steps"]
            if steps["power"]["ok"] and steps["gps"]["ok"]:
                break
            assert time.monotonic() < deadline, steps
            await asyncio.sleep(0.5)
        assert "V" in steps["power"]["rows"][0][1]
        assert steps["gps"]["rows"][1][1].startswith("found")
        assert not steps["telem2"]["ok"] and steps["telem2"]["manual"]
        assert guide.run("tune") == {"sent": True}
