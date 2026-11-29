"""Settings page: validation, writing local.yaml, live changes, restart."""

from __future__ import annotations

import pytest
import yaml
from starlette.testclient import TestClient

from quad_controller.config import load_config
from quad_controller.link import MavLink
from quad_controller.settings import SettingsManager
from quad_controller.web import create_app

CSRF = {"X-QC-Request": "1"}


def _mgr(tmp_path, text: str = "", **kw) -> SettingsManager:
    path = tmp_path / "local.yaml"
    if text:
        path.write_text(text, "utf-8")
    cfg = load_config(path if text else None, target="sitl", env={})
    return SettingsManager(cfg, path=path, **kw)


def test_save_writes_file_keeps_other_keys_and_backs_up(tmp_path):
    seen = []
    mgr = _mgr(
        tmp_path,
        "target: hardware\ntargets:\n  hardware:\n    connection: /dev/ttyACM0\n",
        on_change=lambda cfg, keys: seen.append((cfg.safety.allow_motor_test, keys)),
    )
    out = mgr.save({"safety.allow_motor_test": True, "web.rate_hz": 5})
    assert out["live"] == ["safety.allow_motor_test"] and out["restart"] == ["web.rate_hz"]
    doc = yaml.safe_load((tmp_path / "local.yaml").read_text())
    assert doc["targets"]["hardware"]["connection"] == "/dev/ttyACM0"  # untouched
    assert doc["safety"]["allow_motor_test"] is True and doc["web"]["rate_hz"] == 5
    assert "connection: /dev/ttyACM0" in (tmp_path / "local.yaml.bak").read_text()
    # Live setting applied to the running config; the restart one is not.
    assert mgr.cfg.safety.allow_motor_test is True and mgr.cfg.web.rate_hz == 10
    assert seen == [(True, {"safety.allow_motor_test"})]
    d = mgr.describe()
    assert d["pending_restart"] == ["web.rate_hz"]
    rate = next(s for s in d["settings"] if s["key"] == "web.rate_hz")
    assert rate["value"] == 5 and rate["running"] == 10
    # Saving it back to the running value clears the pending restart.
    mgr.save({"web.rate_hz": 10})
    assert mgr.describe()["pending_restart"] == []


@pytest.mark.parametrize(
    "values",
    [
        {"safety.allow_real_aircraft_arming": True},  # file only
        {"target.connection": "/dev/null"},
        {"motors.max_test_pct": 50},
        {"motors.max_test_pct": 7.5},
        {"safety.allow_motor_test": "yes"},
        {"logging.level": "LOUD"},
        {"link.degraded_after_s": 5, "link.lost_after_s": 3},  # config-level check
        {"motors.max_test_pct": 5, "motors.default_test_pct": 9},
        {},
    ],
)
def test_bad_values_are_refused_and_nothing_written(tmp_path, values):
    mgr = _mgr(tmp_path, "safety:\n  allow_motor_test: false\n")
    before = (tmp_path / "local.yaml").read_text()
    with pytest.raises(ValueError):
        mgr.save(values)
    assert (tmp_path / "local.yaml").read_text() == before
    assert not (tmp_path / "local.yaml.bak").exists()


def test_restart_only_under_systemd_and_disarmed(tmp_path, monkeypatch):
    mgr = _mgr(tmp_path)
    stopped = []
    mgr.request_stop = lambda: stopped.append(True)
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    with pytest.raises(PermissionError, match="systemd"):
        mgr.restart(armed=False)
    monkeypatch.setenv("INVOCATION_ID", "abc")
    with pytest.raises(PermissionError, match="armed"):
        mgr.restart(armed=True)
    mgr.restart(armed=False)
    assert stopped == [True] and mgr.restart_requested


def test_settings_api(tmp_path):
    from quad_controller.auth import Auth, save_password

    save_password(tmp_path / "pw", "correct horse")
    mgr = _mgr(tmp_path)
    link = MavLink("udpin:127.0.0.1:1")
    app = create_app(link, auth=Auth(tmp_path / "pw"), settings=mgr)
    with TestClient(app) as client:
        assert "Save changes" in client.get("/settings").text
        assert client.get("/api/settings").status_code == 401
        body = {"action": "save", "values": {"motors.max_test_pct": 15}}
        assert client.post("/api/settings", json=body).status_code == 403  # no header
        assert client.post("/api/settings", json=body, headers=CSRF).status_code == 401
        client.post("/api/login", json={"password": "correct horse"}, headers=CSRF)
        doc = client.get("/api/settings").json()
        assert doc["locked"]["safety.allow_real_aircraft_arming"]["value"] is False
        r = client.post("/api/settings", json=body, headers=CSRF)
        assert r.status_code == 200 and r.json()["live"] == ["motors.max_test_pct"]
        assert mgr.cfg.motors.max_test_pct == 15
        bad = {"action": "save", "values": {"motors.max_test_pct": 99}}
        assert client.post("/api/settings", json=bad, headers=CSRF).status_code == 400
        r = client.post("/api/settings", json={"action": "restart"}, headers=CSRF)
        assert r.status_code == 403  # not under systemd here


def test_live_change_unlocks_motor_setup(tmp_path):
    from quad_controller.cli import _apply_live
    from quad_controller.commands import CommandSender
    from quad_controller.motors import MotorSetup, ProfileStore, motor_policy

    path = tmp_path / "local.yaml"
    path.write_text("target: hardware\n")
    cfg = load_config(path, connection="/dev/ttyACM0", env={})
    link = MavLink("udpin:127.0.0.1:1")
    CommandSender(link)
    allowed, reason = motor_policy(cfg)
    motors = MotorSetup(link, allowed=allowed, reason=reason, store=ProfileStore(tmp_path / "m"))
    assert motors.allowed is False and "Settings" in motors.reason
    mgr = SettingsManager(cfg, path=path, on_change=lambda c, k: _apply_live(c, k, motors))
    mgr.save({"safety.allow_motor_test": True, "motors.max_test_pct": 12})
    assert motors.allowed is True and motors.max_test_pct == 12
