"""Phase 4 motor setup: params, motor test, output swaps, ESC calibration, web API."""

from __future__ import annotations

import asyncio
import time

import pytest
from starlette.testclient import TestClient

from quad_controller.commands import CommandSender
from quad_controller.link import MavLink
from quad_controller.mavlink import mavlink
from quad_controller.motors import LAYOUTS, MotorSetup, ProfileStore, motor_policy
from quad_controller.params import ParamClient
from quad_controller.web import create_app
from tests.fake_autopilot import FakeAutopilot, free_udp_port

CSRF = {"X-QC-Request": "1"}
MOTOR_TEST = mavlink.MAV_CMD_DO_MOTOR_TEST


async def _until(pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.05)


def _setup(link, tmp_path, allowed=True, **kw) -> MotorSetup:
    return MotorSetup(
        link,
        allowed=allowed,
        reason="simulator" if allowed else "locked",
        store=ProfileStore(tmp_path / "motors.json"),
        **kw,
    )


def _run(tmp_path, body, **fake_kw):
    port = free_udp_port()

    async def go():
        with FakeAutopilot(port, ack=True, **fake_kw) as fake:
            link = MavLink(f"udpin:127.0.0.1:{port}", streams={"SYS_STATUS": 2})
            CommandSender(link, allow_flight_commands=False)
            async with link:
                assert await link.wait_connected(5)
                await _until(lambda: link.state.battery.voltage_v is not None)
                await body(fake, link, _setup(link, tmp_path))

    asyncio.run(go())


def test_layouts_follow_ardupilot_test_order():
    x = {m.letter: (m.position, m.number, m.direction) for m in LAYOUTS["Quad X"]}
    assert x == {
        "A": ("front right", 1, "ccw"),
        "B": ("rear right", 4, "cw"),
        "C": ("rear left", 2, "ccw"),
        "D": ("front left", 3, "cw"),
    }
    assert [m.direction for m in LAYOUTS["Quad H"]] == ["cw", "ccw", "cw", "ccw"]
    assert [m.number for m in LAYOUTS["Quad +"]] == [3, 1, 4, 2]


def test_motor_policy():
    from quad_controller.config import load_config

    assert motor_policy(load_config(target="sitl", env={}))[0] is True
    hw = load_config(target="hardware", connection="/dev/ttyACM0", env={})
    allowed, reason = motor_policy(hw)
    assert allowed is False and "allow_motor_test" in reason and "Settings" in reason


def test_params_read_and_write(tmp_path):
    async def body(fake, link, _setup):
        params = ParamClient(link)
        assert await params.get("FRAME_CLASS") == 1
        assert await params.get("NOT_A_PARAM", timeout_s=0.2, retries=0) is None
        assert await params.set("MOT_SPIN_ARM", 0.08) == pytest.approx(0.08)
        assert fake.params["MOT_SPIN_ARM"] == pytest.approx(0.08)

    _run(tmp_path, body)


def test_describe_reads_frame_and_outputs(tmp_path):
    async def body(fake, link, setup):
        fake.params["SERVO2_FUNCTION"] = 36  # motor 4 on output 2
        fake.params["SERVO4_FUNCTION"] = 34
        doc = await setup.describe()
        assert doc["connected"] and doc["frame"] == "Quad X"
        outputs = {m["letter"]: m["output"] for m in doc["motors"]}
        assert outputs == {"A": 1, "B": 2, "C": 4, "D": 3}
        assert doc["test_pct"] == 7 and doc["limits"]["max_test_pct"] == 20

    _run(tmp_path, body)


def test_spin_needs_ack_and_respects_limits(tmp_path):
    async def body(fake, link, setup):
        with pytest.raises(PermissionError, match="props off"):
            await setup.spin("A", 7, 2)
        assert not setup.acknowledge(True, False).ok
        assert setup.acknowledge(True, True).ok
        for bad in (("E", 7, 2), ("A", 0, 2), ("A", 21, 2), ("A", 7, 10), ("A", True, 2)):
            with pytest.raises(ValueError):
                await setup.spin(*bad)
        res = await setup.spin("C", 7, 2)
        assert res.ok, res.message
        cmd, p = [c for c in fake.command_params if c[0] == MOTOR_TEST][-1]
        # motor C = test sequence 3, percent throttle, 7 %, 2 s
        assert p[:4] == (3, mavlink.MOTOR_TEST_THROTTLE_PERCENT, 7, 2)
        await setup.stop()
        _, p = [c for c in fake.command_params if c[0] == MOTOR_TEST][-1]
        assert p[2] == 0 and p[3] == 0

    _run(tmp_path, body)


def test_spin_refused_when_armed_or_locked(tmp_path):
    async def body(fake, link, setup):
        setup.acknowledge(True, True)
        link.state.heartbeat.armed = True
        with pytest.raises(PermissionError, match="disarmed"):
            await setup.spin("A", 7, 2)
        link.state.heartbeat.armed = False
        setup.allowed = False
        with pytest.raises(PermissionError):
            await setup.spin("A", 7, 2)
        assert MOTOR_TEST not in fake.commands

    _run(tmp_path, body)


def test_swap_fixes_two_outputs_and_undo_restores(tmp_path):
    async def body(fake, link, setup):
        setup.acknowledge(True, True)
        res = await setup.swap("B", "C", "Quad X")
        assert res.ok, res.message
        # B (motor 4) was on output 4, C (motor 2) on output 2.
        assert fake.params["SERVO4_FUNCTION"] == 34 and fake.params["SERVO2_FUNCTION"] == 36
        assert {c["param"] for c in res.data["changes"]} == {"SERVO2_FUNCTION", "SERVO4_FUNCTION"}
        assert (await setup.undo()).ok
        assert fake.params["SERVO4_FUNCTION"] == 36 and fake.params["SERVO2_FUNCTION"] == 34
        assert setup.changes() == []

    _run(tmp_path, body)


def test_spin_settings_are_checked(tmp_path):
    async def body(fake, link, setup):
        with pytest.raises(ValueError):
            await setup.set_spin({"SERVO1_FUNCTION": 0})
        with pytest.raises(ValueError):
            await setup.set_spin({"MOT_SPIN_ARM": 0.2, "MOT_SPIN_MIN": 0.1})
        res = await setup.set_spin({"MOT_SPIN_ARM": 0.07, "MOT_SPIN_MIN": 0.1})
        assert res.ok and fake.params["MOT_SPIN_MIN"] == pytest.approx(0.1)

    _run(tmp_path, body)


def test_esc_calibration_reboots_on_usb_and_records_date(tmp_path):
    async def body(fake, link, setup):
        setup.acknowledge(True, True)
        # Battery still in (the fake reports 12.6 V): refused.
        res = await setup.esc_start(usb_powered=True)
        assert not res.ok and "Unplug the battery" in res.message
        res = await setup.esc_start(usb_powered=False)
        assert res.ok and fake.params["ESC_CALIBRATION"] == 3
        assert mavlink.MAV_CMD_PREFLIGHT_REBOOT_SHUTDOWN not in fake.commands
        res = await setup.esc_finish()
        assert not res.ok and "still 3" in res.message
        fake.params["ESC_CALIBRATION"] = 0  # ArduCopter clears it when calibration runs
        res = await setup.esc_finish()
        assert res.ok and res.data["profile"]["esc_calibrated_at"]

    _run(tmp_path, body)


def test_esc_calibration_usb_sends_reboot(tmp_path):
    async def body(fake, link, setup):
        setup.acknowledge(True, True)
        orig = link.state.apply

        def no_battery(msg, now=None):  # pretend SYS_STATUS reports no battery
            r = orig(msg, now)
            link.state.battery.voltage_v = 0.4
            return r

        link.state.apply = no_battery
        await _until(lambda: link.state.battery.voltage_v == 0.4)
        res = await setup.esc_start(usb_powered=True)
        assert res.ok, res.message
        assert mavlink.MAV_CMD_PREFLIGHT_REBOOT_SHUTDOWN in fake.commands

    _run(tmp_path, body)


def test_profile_store_and_values(tmp_path):
    store = ProfileStore(tmp_path / "x" / "m.json")
    assert store.get("abc") == {}
    store.update("abc", test_pct=8)
    store.update("abc", esc_calibrated_at="2026-11-29")
    assert store.get("abc") == {"test_pct": 8, "esc_calibrated_at": "2026-11-29"}


# ----- web API ------------------------------------------------------------


def _app(tmp_path, link, setup):
    from quad_controller.auth import Auth, save_password

    save_password(tmp_path / "pw", "correct horse")
    return create_app(link, auth=Auth(tmp_path / "pw"), motors=setup)


def test_motor_api_needs_sign_in_except_stop(tmp_path):
    link = MavLink("udpin:127.0.0.1:1")  # never started
    CommandSender(link)
    setup = _setup(link, tmp_path)
    with TestClient(_app(tmp_path, link, setup)) as client:
        page = client.get("/motors")
        assert page.status_code == 200 and "STOP ALL MOTORS" in page.text
        info = client.get("/api/motors").json()
        assert info["connected"] is False and info["allowed"] is True
        assert {c["id"] for c in info["checks"]} == {"link", "disarmed", "battery", "ack"}
        assert client.post("/api/motors", json={"action": "spin"}).status_code == 403  # no header
        r = client.post("/api/motors", json={"action": "spin", "motor": "A"}, headers=CSRF)
        assert r.status_code == 401
        # Stop works without signing in (no link here, so the command just times out).
        r = client.post("/api/motors", json={"action": "stop"}, headers=CSRF)
        assert r.status_code == 200 and r.json()["ok"] is True
        client.post("/api/login", json={"password": "correct horse"}, headers=CSRF)
        r = client.post(
            "/api/motors",
            json={"action": "ack", "props_off": True, "at_aircraft": True},
            headers=CSRF,
        )
        assert r.status_code == 200 and r.json()["ok"]
        r = client.post(
            "/api/motors",
            json={"action": "spin", "motor": "A", "pct": 7, "seconds": 2},
            headers=CSRF,
        )
        assert r.status_code == 403 and "pixhawk connected" in r.json()["error"]
        r = client.post("/api/motors", json={"action": "self-destruct"}, headers=CSRF)
        assert r.status_code == 400


def test_motor_api_locked_on_real_aircraft(tmp_path):
    link = MavLink("udpin:127.0.0.1:1")
    CommandSender(link)
    setup = _setup(link, tmp_path, allowed=False)
    with TestClient(_app(tmp_path, link, setup)) as client:
        client.post("/api/login", json={"password": "correct horse"}, headers=CSRF)
        r = client.post(
            "/api/motors",
            json={"action": "ack", "props_off": True, "at_aircraft": True},
            headers=CSRF,
        )
        assert r.status_code == 403


def test_dashboard_links_to_motor_setup():
    from quad_controller.web import dashboard_page

    assert 'href="motors"' in dashboard_page()
