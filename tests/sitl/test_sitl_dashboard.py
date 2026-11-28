"""Phase 2 against a live ArduCopter SITL: sign in, take off, RTL, all over HTTP.

Runs the real dashboard (uvicorn) on a free port next to the link, the same way
`quadctl run --target sitl` does, and drives it like the page does.
"""

from __future__ import annotations

import asyncio
import os
import socket
import time

import httpx
import pytest

from quad_controller.auth import Auth, save_password
from quad_controller.cli import _open_link
from quad_controller.config import load_config
from quad_controller.control import Controller, command_policy
from quad_controller.web import WebServer, create_app

pytestmark = [
    pytest.mark.sitl,
    pytest.mark.skipif(os.environ.get("QC_SITL") != "1", reason="set QC_SITL=1 with SITL running"),
]

HDR = {"X-QC-Request": "1"}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _until(pred, timeout, what):
    deadline = time.monotonic() + timeout
    while not await pred():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out after {timeout}s waiting for {what}")
        await asyncio.sleep(0.25)


def test_dashboard_takeoff_and_rtl_on_sitl(tmp_path):
    asyncio.run(_fly(tmp_path))


async def _fly(tmp_path):
    cfg = load_config(target="sitl", env={})
    allowed, reason = command_policy(cfg)
    assert allowed
    link = _open_link(cfg)
    link.commands.allow_flight_commands = allowed
    save_password(tmp_path / "pw", "correct horse")
    app = create_app(
        link,
        info={"target": "sitl"},
        controller=Controller(link, allowed=allowed, reason=reason),
        auth=Auth(tmp_path / "pw"),
        camera_url=None,
    )
    port = _free_port()
    web = WebServer(app, "127.0.0.1", port)
    async with link:
        web.start()
        for _ in range(50):
            if web.started:
                break
            await asyncio.sleep(0.1)
        try:
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=30) as c:
                await _scenario(c)
        finally:
            await web.stop()


async def _scenario(c: httpx.AsyncClient):
    async def state():
        return (await c.get("/api/state")).json()

    async def ready():
        s = await state()
        st = s["state"]
        return (
            s["link"]["status"] == "up"
            and s["derived"]["ekf_position_ok"]
            and st["gps"]["fix_type"] >= 3
            and not st["heartbeat"]["armed"]  # an earlier test may still be landing
        )

    await _until(ready, 120, "SITL ready on the ground")

    # Commands need a session.
    r = await c.post("/api/command", json={"action": "takeoff", "alt_m": 10}, headers=HDR)
    assert r.status_code == 401
    r = await c.post("/api/login", json={"password": "correct horse"}, headers=HDR)
    assert r.status_code == 200

    # Take off: GUIDED, arm, climb. Pre-arm checks can need a few more seconds.
    out = None
    for _ in range(30):
        r = await c.post("/api/command", json={"action": "takeoff", "alt_m": 10}, headers=HDR)
        assert r.status_code == 200, r.text
        out = r.json()
        if out["ok"]:
            break
        await asyncio.sleep(2)
    assert out and out["ok"], out

    async def high():
        return ((await state())["state"]["position"]["alt_rel_m"] or 0) > 9.0

    await _until(high, 40, "climb to 10 m")

    r = await c.post("/api/command", json={"action": "rtl"}, headers=HDR)
    assert r.json()["ok"], r.json()

    async def rtl_mode():
        return (await state())["state"]["heartbeat"]["mode"] == "RTL"

    await _until(rtl_mode, 5, "RTL mode")

    async def landed():
        s = (await state())["state"]
        return not s["heartbeat"]["armed"] and (s["position"]["alt_rel_m"] or 0) < 1.0

    await _until(landed, 90, "RTL landing and disarming")

    # Leave SITL as we found it, for the tests that run after this one.
    r = await c.post("/api/command", json={"action": "mode", "mode": "STABILIZE"}, headers=HDR)
    assert r.json()["ok"], r.json()

    async def stabilize():
        return (await state())["state"]["heartbeat"]["mode"] == "STABILIZE"

    await _until(stabilize, 5, "STABILIZE mode")
