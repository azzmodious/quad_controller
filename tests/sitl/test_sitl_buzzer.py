"""Buzzer tunes against a live ArduCopter SITL.

Binds a tune to each flight event, then takes off from the dashboard API, flies
20 m away, returns with RTL and lands. Every event must be heard and its tune
sent as PLAY_TUNE (SITL accepts it; it has no buzzer to play it on). A tune
longer than one message must go out in parts.
"""

from __future__ import annotations

import asyncio
import os

import httpx
import pytest

from quad_controller import buzzer as bz
from quad_controller.auth import Auth, save_password
from quad_controller.cli import _open_link
from quad_controller.config import load_config
from quad_controller.control import Controller, command_policy
from quad_controller.mavlink import mavlink
from quad_controller.web import WebServer, create_app

from .test_sitl_dashboard import HDR, _free_port, _until

pytestmark = [
    pytest.mark.sitl,
    pytest.mark.skipif(os.environ.get("QC_SITL") != "1", reason="set QC_SITL=1 with SITL running"),
]

EVENTS = ("armed", "mode_changed", "takeoff", "reached_home", "landed", "disarmed")


def test_event_tunes_on_sitl(tmp_path):
    asyncio.run(_fly(tmp_path))


async def _fly(tmp_path):
    cfg = load_config(target="sitl", env={})
    allowed, reason = command_policy(cfg)
    link = _open_link(cfg)
    link.commands.allow_flight_commands = allowed
    save_password(tmp_path / "pw", "correct horse")
    buzzer = bz.Buzzer(link, bz.TuneStore(tmp_path / "tunes.yaml"))
    app = create_app(
        link,
        controller=Controller(link, allowed=allowed, reason=reason),
        auth=Auth(tmp_path / "pw"),
        camera_url=None,
        buzzer=buzzer,
    )
    port = _free_port()
    web = WebServer(app, "127.0.0.1", port)
    async with link:
        web.start()
        await _until(_true(lambda: web.started), 5, "web server")
        try:
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=30) as c:
                await _scenario(c, link, buzzer)
        finally:
            await web.stop()


def _true(fn):
    async def pred():
        return fn()

    return pred


async def _scenario(c: httpx.AsyncClient, link, buzzer):
    async def post(**body):
        r = await c.post("/api/buzzer", json=body, headers=HDR)
        assert r.status_code == 200, r.text
        return r.json()

    async def ready():
        s = (await c.get("/api/state")).json()
        return (
            s["link"]["status"] == "up"
            and s["derived"]["ekf_position_ok"]
            and not s["state"]["heartbeat"]["armed"]
        )

    await _until(ready, 120, "SITL ready on the ground")
    assert (await c.post("/api/login", json={"password": "correct horse"}, headers=HDR)).is_success
    for ev in EVENTS:
        await post(action="bind", event=ev, tune="ready-chirp")
    await post(action="bind", mode="RTL", tune="home-again")

    # Play on quad: a long tune goes out in parts.
    notes = [[i * 2, 60 + (i * 5) % 30, 2] for i in range(60)]
    sent0 = buzzer.player.sent
    out = await post(action="play", tune={"name": "long", "tempo": 255, "notes": notes})
    assert len(out["parts"]) >= 2
    await asyncio.sleep(out["duration_s"] + 0.5)
    assert buzzer.player.sent - sent0 == len(out["parts"])

    for _ in range(30):
        r = await c.post("/api/command", json={"action": "takeoff", "alt_m": 10}, headers=HDR)
        if r.json().get("ok"):
            break
        await asyncio.sleep(2)

    def heard(event):
        return any(
            h["event"] == event and h["outcome"].startswith("play") for h in buzzer.events.history
        )

    await _until(_true(lambda: heard("armed")), 20, "armed tune")
    await _until(_true(lambda: heard("takeoff")), 60, "takeoff tune")

    # 20 m north of where we are, then home.
    link.send(
        lambda m: m.set_position_target_local_ned_send(
            0,
            link.target_system,
            link.target_component,
            mavlink.MAV_FRAME_LOCAL_OFFSET_NED,
            0b110111111000,
            20,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
        )
    )
    await asyncio.sleep(12)
    r = await c.post("/api/command", json={"action": "rtl"}, headers=HDR)
    assert r.json()["ok"], r.json()
    await _until(_true(lambda: heard("reached_home")), 60, "reached home tune")
    await _until(_true(lambda: heard("landed")), 90, "landed tune")
    await _until(_true(lambda: heard("disarmed")), 60, "disarmed tune")
    modes = [h for h in buzzer.events.history if h["event"] == "mode_changed"]
    assert any(h["mode"] == "RTL" and h["outcome"] == "play home-again" for h in modes), modes
    d = (await c.get("/api/buzzer")).json()
    assert d["history"], d
    print(
        "\n".join(
            f"{h['event']:15} {h['mode'] or '':6} {h['outcome']}" for h in buzzer.events.history
        )
    )
