"""Wiring guide: per-step live checks and the buzzer test."""

from __future__ import annotations

from unittest import mock

from starlette.testclient import TestClient

from quad_controller.mavlink import mavlink
from quad_controller.state import (
    SENSOR_GPS,
    SENSOR_MAG,
    SENSOR_MOTOR_OUTPUTS,
    SENSOR_RC_RECEIVER,
    VehicleState,
)
from quad_controller.web import create_app
from quad_controller.wiring import WiringGuide, is_pi_uart, is_usb

CSRF = {"X-QC-Request": "1"}


class StubLink:
    """Just enough of MavLink: a state, listeners, and a recording send()."""

    target_system = 1
    target_component = 1

    def __init__(self) -> None:
        self.state = VehicleState()
        self.listeners = []
        self.mav = mock.MagicMock()
        self.connected = True

    def subscribe(self, fn):
        self.listeners.append(fn)
        return lambda: self.listeners.remove(fn)

    def send(self, build) -> bool:
        if not self.connected:
            return False
        build(self.mav)
        return True

    def feed(self, msg) -> None:
        self.state.apply(msg)
        for fn in self.listeners:
            fn(msg)


def _hb():
    return mavlink.MAVLink_heartbeat_message(
        mavlink.MAV_TYPE_QUADROTOR, mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA, 0, 5, 3, 3
    )


def _sys(mv=12600, present=0, enabled=0, health=0):
    return mavlink.MAVLink_sys_status_message(
        present, enabled, health, 500, mv, 150, 87, 0, 0, 0, 0, 0, 0
    )


def _rc(ch):
    vals = list(ch) + [0] * (18 - len(ch))
    return mavlink.MAVLink_rc_channels_message(0, len(ch), *vals, 200)


def _gps(fix, sats=0):
    return mavlink.MAVLink_gps_raw_int_message(0, fix, 0, 0, 0, 90, 120, 0, 0, sats)


def test_connection_kinds():
    assert is_usb("/dev/ttyACM0") and is_usb("/dev/serial/by-id/usb-ArduPilot")
    assert is_pi_uart("/dev/ttyAMA0,921600") and is_pi_uart("/dev/serial0")
    assert not is_usb("tcp:127.0.0.1:5760") and not is_pi_uart("tcp:127.0.0.1:5760")


def test_power_needs_flight_battery_not_usb():
    link = StubLink()
    g = WiringGuide(link, "/dev/ttyACM0")
    assert not g.checks()["steps"]["power"]["ok"]
    link.feed(_sys(mv=4900))
    step = g.checks()["steps"]["power"]
    assert not step["ok"] and "USB power" in step["hint"]
    link.feed(_sys(mv=12450))
    step = g.checks()["steps"]["power"]
    assert step["ok"] and "3S" in step["rows"][0][1]


def test_safety_switch_must_be_seen_turning_on():
    link = StubLink()
    g = WiringGuide(link, "/dev/ttyACM0")
    link.feed(_sys(enabled=SENSOR_MOTOR_OUTPUTS))
    step = g.checks()["steps"]["switch"]
    assert not step["ok"] and step["manual"]  # already on: can't tell, ask the person
    link.feed(_sys(enabled=0))
    assert not g.checks()["steps"]["switch"]["ok"]
    link.feed(_sys(enabled=SENSOR_MOTOR_OUTPUTS))
    assert g.checks()["steps"]["switch"]["ok"]
    g.reset()
    assert not g.checks()["steps"]["switch"]["ok"]


def test_gps_detected_indoors_and_compass_required():
    link = StubLink()
    g = WiringGuide(link, "/dev/ttyACM0")
    assert not g.checks()["steps"]["gps"]["ok"]
    link.feed(_gps(0))
    assert not g.checks()["steps"]["gps"]["ok"]  # 0 = no GPS at all
    link.feed(_sys(present=SENSOR_GPS))
    link.feed(_gps(1, 0))  # GPS there, no fix (indoors)
    step = g.checks()["steps"]["gps"]
    assert not step["ok"] and "I2C" in step["hint"]
    link.feed(_sys(present=SENSOR_GPS | SENSOR_MAG, health=SENSOR_MAG))
    step = g.checks()["steps"]["gps"]
    assert step["ok"] and step["rows"][1][1] == "found"


def test_rc_needs_all_four_sticks_moved():
    link = StubLink()
    g = WiringGuide(link, "/dev/ttyACM0")
    assert not g.checks()["steps"]["rc"]["ok"]
    link.feed(_sys(present=SENSOR_RC_RECEIVER))
    link.feed(_rc([1500, 1500, 1000, 1500, 1000, 1000]))
    step = g.checks()["steps"]["rc"]
    assert not step["ok"] and step["rows"][1][1] == "none yet"
    assert g.checks()["rc"][:3] == [1500, 1500, 1000]
    link.feed(_rc([1100, 1900, 1900, 1100, 1000, 1000]))
    link.feed(_rc([1900, 1100, 1000, 1900, 1000, 1000]))
    assert g.checks()["steps"]["rc"]["ok"]


def test_telem2_only_passes_on_the_pi_uart():
    link = StubLink()
    link.feed(_hb())
    assert not WiringGuide(link, "/dev/ttyACM0").checks()["steps"]["telem2"]["ok"]
    assert WiringGuide(link, "/dev/ttyAMA0").checks()["steps"]["telem2"]["ok"]
    sitl = WiringGuide(link, "tcp:127.0.0.1:5760").checks()["steps"]["telem2"]
    assert not sitl["ok"] and sitl["manual"]


def test_buzzer_tune_is_sent():
    link = StubLink()
    g = WiringGuide(link, "/dev/ttyACM0")
    assert g.run("tune") == {"sent": True}
    link.mav.play_tune_send.assert_called_once()
    args = link.mav.play_tune_send.call_args.args
    assert args[:2] == (1, 1) and len(args[2]) <= 30
    link.connected = False
    try:
        g.run("tune")
    except ValueError as exc:
        assert "no link" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_web_routes(tmp_path):
    from quad_controller.auth import Auth, save_password

    link = StubLink()
    link.watchdog = mock.MagicMock()
    pw = tmp_path / "pw"
    save_password(pw, "correct horse")
    app = create_app(link, auth=Auth(pw), wiring=WiringGuide(link, "/dev/ttyACM0"))
    with TestClient(app) as client:
        assert "Wiring" in client.get("/wiring").text
        doc = client.get("/api/wiring").json()
        assert set(doc["steps"]) == {"power", "esc", "switch", "buzzer", "gps", "rc", "telem2"}
        assert client.post("/api/wiring", json={"action": "tune"}).status_code == 403
        assert client.post("/api/wiring", json={"action": "tune"}, headers=CSRF).status_code == 401
        assert (
            client.post("/api/login", json={"password": "correct horse"}, headers=CSRF).status_code
            == 200
        )
        r = client.post("/api/wiring", json={"action": "tune"}, headers=CSRF)
        assert r.status_code == 200 and r.json()["sent"] is True
        assert client.post("/api/wiring", json={"action": "x"}, headers=CSRF).status_code == 400


def test_wiring_off_without_guide():
    link = StubLink()
    link.watchdog = mock.MagicMock()
    with TestClient(create_app(link)) as client:
        assert client.get("/api/wiring").status_code == 404
        assert client.get("/wiring").status_code == 200
