"""Phase 2 web dashboard: snapshot, page, WebSocket, camera proxy, and `quadctl run`."""

from __future__ import annotations

import json
import os
import socket
import threading
import time

import httpx
import pytest
from starlette.testclient import TestClient

from quad_controller.cli import main
from quad_controller.link import MavLink
from quad_controller.web import create_app, dashboard_page, snapshot
from tests.fake_autopilot import FakeAutopilot, free_udp_port
from tests.test_camera import FAKE_RPICAM, server  # noqa: F401  (pytest fixture)


def _link() -> MavLink:
    # Never started: the app only reads state and the watchdog.
    return MavLink("udpin:127.0.0.1:1")


def _free_tcp_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_snapshot_has_everything_the_page_shows():
    link = _link()
    link.state.attitude.roll_deg, link.state.attitude.yaw_deg = 12.5, -90.0
    link.state.attitude.t = time.monotonic()
    snap = snapshot(link, {"target": "sitl"})
    json.dumps(snap)  # must be JSON-able
    assert snap["link"]["status"] == "waiting"
    assert snap["derived"]["heading_deg"] == 270.0
    assert snap["derived"]["gps_fix"] == "NO_GPS"
    assert snap["derived"]["stale"]["attitude"] is False
    assert snap["derived"]["stale"]["battery"] is True
    assert snap["state"]["attitude"]["roll_deg"] == 12.5
    for group in ("heartbeat", "attitude", "position", "gps", "battery", "hud", "ekf", "rc"):
        assert "age_s" in snap["state"][group]
    assert snap["info"] == {"target": "sitl"}


def test_link_dips_are_counted_with_their_reason():
    from quad_controller.web import LinkHistory

    link = _link()
    wd = link.watchdog
    history = LinkHistory(wd)
    t0 = time.monotonic()
    wd.heartbeat_received(t0)
    wd.heartbeat_sent(t0)
    wd.check(t0)  # up
    wd.check(t0 + 1.5)  # nothing for 1.5 s: degraded
    wd.heartbeat_received(t0 + 1.6)
    wd.heartbeat_sent(t0 + 1.6)
    wd.check(t0 + 1.6)  # up again
    summary = history.summary(time.monotonic())
    assert summary["dips_10min"] == 1
    assert summary["last_dip"]["status"] == "degraded"
    assert "nothing from the autopilot" in summary["last_dip"]["reason"]
    snap = snapshot(link, history=history)
    assert snap["link"]["dips_10min"] == 1 and "reason" in snap["link"]


def test_page_state_and_websocket():
    link = _link()
    link.state.heartbeat.mode = "LOITER"
    with TestClient(create_app(link, info={"target": "sitl"}, rate_hz=20)) as client:
        page = client.get("/")
        assert page.status_code == 200 and "text/html" in page.headers["content-type"]
        assert "READ-ONLY" in page.text and 'id="horizon"' in page.text
        doc = client.get("/api/state").json()
        assert doc["state"]["heartbeat"]["mode"] == "LOITER"
        assert doc["info"]["read_only"] is True and doc["info"]["target"] == "sitl"
        with client.websocket_connect("/ws") as ws:
            first = json.loads(ws.receive_text())
            assert first["state"]["heartbeat"]["mode"] == "LOITER"
            link.state.heartbeat.mode = "RTL"
            ws.send_text(json.dumps({"ping": 123.5}))
            seen_pong, modes = False, set()
            for _ in range(20):
                msg = json.loads(ws.receive_text())
                if "pong" in msg:
                    assert msg["pong"] == 123.5
                    seen_pong = True
                else:
                    modes.add(msg["state"]["heartbeat"]["mode"])
                if seen_pong and "RTL" in modes:
                    break
            assert seen_pong and "RTL" in modes


def test_without_a_controller_only_the_camera_accepts_writes():
    app = create_app(_link())
    with TestClient(app) as client:
        r = client.post("/api/command", json={"action": "arm"}, headers=CSRF)
        assert r.status_code == 404
        assert client.get("/api/session").json()["control"]["allowed"] is False


CSRF = {"X-QC-Request": "1"}


def _control_app(tmp_path, allowed=True, password="correct horse"):
    from quad_controller.auth import Auth, save_password
    from quad_controller.control import Controller

    link = _link()
    pw = tmp_path / "pw"
    if password:
        save_password(pw, password)
    auth = Auth(pw)
    reason = "simulator" if allowed else "real aircraft: locked"
    controller = Controller(link, allowed=allowed, reason=reason)
    return create_app(link, controller=controller, auth=auth), link


def test_commands_need_header_and_sign_in(tmp_path):
    app, _link_ = _control_app(tmp_path)
    with TestClient(app) as client:
        doc = client.get("/api/session").json()
        assert doc == {
            "signed_in": False,
            "password_set": True,
            "login_enabled": True,
            "control": doc["control"],
        }
        assert doc["control"]["allowed"] is True and "GUIDED" in doc["control"]["confirm_modes"]

        # No custom header: refused, so another site can't post here.
        assert client.post("/api/command", json={"action": "rtl"}).status_code == 403
        assert client.post("/api/login", json={"password": "x"}).status_code == 403
        # A different Origin is refused even with the header.
        r = client.post(
            "/api/command",
            json={"action": "rtl"},
            headers={**CSRF, "Origin": "https://evil.example"},
        )
        assert r.status_code == 403
        # Not signed in.
        assert client.post("/api/command", json={"action": "rtl"}, headers=CSRF).status_code == 401

        r = client.post("/api/login", json={"password": "wrong password"}, headers=CSRF)
        assert r.status_code == 401
        r = client.post("/api/login", json={"password": "correct horse"}, headers=CSRF)
        assert r.status_code == 200
        cookie = r.headers["set-cookie"].lower()
        assert "httponly" in cookie and "samesite=strict" in cookie
        assert client.get("/api/session").json()["signed_in"] is True

        # Signed in: bad input is a 400, a good command runs (no link here, so it says so).
        r = client.post("/api/command", json={"action": "fly-away"}, headers=CSRF)
        assert r.status_code == 400
        r = client.post("/api/command", json={"action": "mode", "mode": "FLIP"}, headers=CSRF)
        assert r.status_code == 400
        r = client.post("/api/command", json={"action": "takeoff", "alt_m": 500}, headers=CSRF)
        assert r.status_code == 400
        r = client.post("/api/command", json={"action": "rtl"}, headers=CSRF)
        assert r.status_code == 200 and r.json() == {
            "ok": False,
            "message": "No link to the autopilot.",
            "steps": [],
        }

        assert client.post("/api/logout", headers=CSRF).status_code == 200
        assert client.post("/api/command", json={"action": "rtl"}, headers=CSRF).status_code == 401


def test_commands_locked_on_the_real_aircraft(tmp_path):
    app, _ = _control_app(tmp_path, allowed=False)
    with TestClient(app) as client:
        assert client.get("/api/session").json()["control"]["allowed"] is False
        client.post("/api/login", json={"password": "correct horse"}, headers=CSRF)
        r = client.post("/api/command", json={"action": "arm"}, headers=CSRF)
        assert r.status_code == 403 and "locked" in r.json()["error"]


def test_no_password_set_explains_how(tmp_path):
    app, _ = _control_app(tmp_path, password=None)
    with TestClient(app) as client:
        assert client.get("/api/session").json()["password_set"] is False
        r = client.post("/api/login", json={"password": "anything"}, headers=CSRF)
        assert r.status_code == 409 and "quadctl set-password" in r.json()["error"]


def test_login_locks_out_after_repeated_failures(tmp_path):
    from quad_controller.auth import Auth, save_password

    now = [0.0]
    save_password(tmp_path / "pw", "correct horse")
    auth = Auth(tmp_path / "pw", max_failures=3, lockout_s=60, clock=lambda: now[0])
    for _ in range(3):
        assert auth.login("nope nope") is None
    with pytest.raises(PermissionError):
        auth.login("correct horse")
    now[0] = 61
    token = auth.login("correct horse")
    assert auth.valid(token)
    now[0] += auth.session_s + 1
    assert not auth.valid(token)


def test_password_file_is_a_private_hash(tmp_path):
    from quad_controller.auth import save_password, verify_password

    with pytest.raises(ValueError):
        save_password(tmp_path / "pw", "short")
    path = save_password(tmp_path / "pw", "correct horse")
    text = path.read_text()
    assert "correct horse" not in text and text.startswith("scrypt$")
    assert verify_password("correct horse", text) and not verify_password("Correct horse", text)
    if os.name != "nt":
        assert path.stat().st_mode & 0o077 == 0


def test_set_password_command(tmp_path, monkeypatch, capsys):
    import io

    from quad_controller.auth import verify_password

    cfg = tmp_path / "cfg.yaml"
    cfg.write_text(f"web:\n  password_file: {tmp_path / 'pw'}\n")
    monkeypatch.setenv("QC_CONFIG", str(cfg))
    monkeypatch.setattr("sys.stdin", io.StringIO("correct horse\n"))
    assert main(["set-password", "--stdin"]) == 0
    assert verify_password("correct horse", (tmp_path / "pw").read_text())


def test_command_policy():
    from quad_controller.config import load_config
    from quad_controller.control import command_policy

    assert command_policy(load_config(target="sitl", env={}))[0] is True
    hw = load_config(target="hardware", connection="/dev/ttyACM0", env={})
    allowed, reason = command_policy(hw)
    assert allowed is False and "Phase 5" in reason
    # SITL target but pointed at a serial port: still the real thing.
    assert command_policy(load_config(target="sitl", connection="/dev/ttyACM0", env={}))[0] is False


def test_controller_sends_commands_to_the_autopilot():
    import asyncio

    from quad_controller.commands import CommandSender
    from quad_controller.control import Controller
    from tests.fake_autopilot import mavlink

    port = free_udp_port()

    async def go():
        with FakeAutopilot(port, ack=True) as fake:
            link = MavLink(f"udpin:127.0.0.1:{port}", streams={"ATTITUDE": 10})
            CommandSender(link, allow_flight_commands=True)
            ctl = Controller(link, allowed=True, reason="simulator")
            async with link:
                assert await link.wait_connected(5)
                out = await ctl.run("rtl")
                assert out.ok and out.message == "Returning to launch."
                out = await ctl.run("arm")
                assert out.ok
                out = await ctl.run("mode", mode="guided")
                assert out.ok
            assert mavlink.MAV_CMD_COMPONENT_ARM_DISARM in fake.commands
            assert fake.commands.count(mavlink.MAV_CMD_DO_SET_MODE) == 2

    asyncio.run(go())


def _json_response(doc) -> httpx.Response:
    async def body():
        yield json.dumps(doc).encode()

    # A streamed body, like a real upstream (MockTransport reads plain bodies up front).
    return httpx.Response(200, headers={"content-type": "application/json"}, content=body())


def test_camera_proxy_passes_requests_through():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.url.query, request.content))
        if request.url.path == "/camera/status.json":
            return _json_response({"running": False, "viewers": 0})
        return _json_response({"ok": True})

    app = create_app(_link(), camera_transport=httpx.MockTransport(handler))
    with TestClient(app) as client:
        assert client.get("/camera/status.json").json() == {"running": False, "viewers": 0}
        r = client.post("/camera/settings.json", json={"settings": {"red": 2.0}})
        assert r.json() == {"ok": True}
        assert client.get("/camera/snapshot.jpg?t=5").status_code == 200
        r = client.get("/camera", follow_redirects=False)
        assert r.status_code == 301 and r.headers["location"] == "/camera/"
    assert seen[0][:2] == ("GET", "/camera/status.json")
    assert seen[1][0] == "POST" and json.loads(seen[1][3]) == {"settings": {"red": 2.0}}
    assert seen[2][1:3] == ("/camera/snapshot.jpg", b"t=5")


def test_camera_proxy_reports_camera_down():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    app = create_app(_link(), camera_transport=httpx.MockTransport(handler))
    with TestClient(app) as client:
        r = client.get("/camera/status.json")
    assert r.status_code == 503
    assert "not running" in r.json()["error"]


def test_camera_can_be_turned_off():
    with TestClient(create_app(_link(), camera_url=None)) as client:
        assert client.get("/camera/status.json").status_code == 404


def test_page_is_packaged():
    assert '<canvas id="horizon">' in dashboard_page()


def _wait_http(url: str, timeout: float = 10.0) -> httpx.Response:
    deadline = time.monotonic() + timeout
    while True:
        try:
            return httpx.get(url, timeout=2)
        except httpx.HTTPError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.1)


@pytest.mark.skipif(os.name == "nt", reason="fake camera is a shell-style script")
def test_quadctl_run_serves_dashboard_and_camera(tmp_path, monkeypatch, server):  # noqa: F811
    """End to end: the service serves live telemetry and streams the camera through."""
    import logging

    cam_base, hub = server(FAKE_RPICAM)
    web_port = _free_tcp_port()
    cfg = tmp_path / "cfg.yaml"
    cfg.write_text(
        f"logging:\n  dir: {tmp_path / 'logs'}\n  console: false\n"
        f"web:\n  port: {web_port}\n  camera_url: {cam_base}\n"
    )
    monkeypatch.setenv("QC_CONFIG", str(cfg))
    port = free_udp_port()
    result = {}
    with FakeAutopilot(port) as fake:
        fake.roll_deg = 20.0
        t = threading.Thread(
            target=lambda: result.setdefault(
                "rc",
                main(["run", "--connection", f"udpin:127.0.0.1:{port}", "--duration", "6"]),
            )
        )
        t.start()
        base = f"http://127.0.0.1:{web_port}"
        assert "drone01" in _wait_http(base + "/").text
        deadline = time.monotonic() + 5
        while True:
            doc = httpx.get(base + "/api/state").json()
            if doc["link"]["status"] == "up" and doc["state"]["attitude"]["roll_deg"] == 20.0:
                break
            assert time.monotonic() < deadline, doc["link"]
            time.sleep(0.1)
        assert doc["state"]["heartbeat"]["mode"] == "LOITER"

        # MJPEG through the proxy, then hang up: the camera must notice the viewer left.
        with httpx.stream("GET", base + "/camera/stream.mjpg", timeout=10) as r:
            assert "multipart/x-mixed-replace" in r.headers["content-type"]
            data = b""
            for chunk in r.iter_raw():
                data += chunk
                if data.count(b"\xff\xd9") >= 3:
                    break
            assert hub.status()["viewers"] == 1
        deadline = time.monotonic() + 5
        while hub.status()["viewers"] and time.monotonic() < deadline:
            time.sleep(0.1)
        assert hub.status()["viewers"] == 0
        t.join(15)
    logging.getLogger().handlers.clear()
    assert result.get("rc") == 0


def test_run_keeps_going_when_dashboard_port_is_taken(tmp_path, monkeypatch):
    import logging

    with socket.socket() as blocker:
        blocker.bind(("127.0.0.1", 0))
        blocker.listen()
        taken = blocker.getsockname()[1]
        cfg = tmp_path / "cfg.yaml"
        cfg.write_text(
            f"logging:\n  dir: {tmp_path / 'logs'}\n  console: false\nweb:\n  port: {taken}\n"
        )
        monkeypatch.setenv("QC_CONFIG", str(cfg))
        port = free_udp_port()
        with FakeAutopilot(port):
            rc = main(["run", "--connection", f"udpin:127.0.0.1:{port}", "--duration", "2"])
    logging.getLogger().handlers.clear()
    assert rc == 0
    log_text = "".join(p.read_text() for p in (tmp_path / "logs").glob("*.jsonl*"))
    assert "dashboard could not start" in log_text
