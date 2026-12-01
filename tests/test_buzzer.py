"""Buzzer tunes: MML conversion, splitting, storage, the event player and the API."""

from __future__ import annotations

import asyncio
from unittest import mock

import pytest
import yaml
from starlette.testclient import TestClient

from quad_controller import buzzer as bz
from quad_controller.auth import Auth, save_password
from quad_controller.mavlink import mavlink
from quad_controller.state import VehicleState
from quad_controller.web import create_app

CSRF = {"X-QC-Request": "1"}
COPTER = {"STABILIZE": 0, "AUTO": 3, "GUIDED": 4, "LOITER": 5, "RTL": 6, "LAND": 9}


class StubLink:
    target_system = 1
    target_component = 1

    def __init__(self) -> None:
        self.state = VehicleState()
        self.listeners = []
        self.mav = mock.MagicMock()
        self.connected = True
        self.commands: list[int] = []
        self.watchdog = mock.MagicMock()

    def subscribe(self, fn):
        self.listeners.append(fn)
        return lambda: self.listeners.remove(fn)

    def send(self, build) -> bool:
        if not self.connected:
            return False
        build(self.mav)
        return True

    def command_long(self, command, params, confirmation=0) -> bool:
        self.commands.append(command)
        return self.connected

    def feed(self, msg) -> None:
        self.state.apply(msg)
        for fn in list(self.listeners):
            fn(msg)

    def tunes(self) -> list[str]:
        return [(c.args[2] + c.args[3]).decode() for c in self.mav.play_tune_send.call_args_list]


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def hb(mode="STABILIZE", armed=False):
    base = mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED
    if armed:
        base |= mavlink.MAV_MODE_FLAG_SAFETY_ARMED
    return mavlink.MAVLink_heartbeat_message(
        mavlink.MAV_TYPE_QUADROTOR, mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA, base, COPTER[mode], 3, 3
    )


def pos(alt_m, vz_mps=0.0, lat=-35.3632, lon=149.1652):
    return mavlink.MAVLink_global_position_int_message(
        0, int(lat * 1e7), int(lon * 1e7), 584000, int(alt_m * 1000), 0, 0, int(vz_mps * 100), 0
    )


def gps(fix):
    return mavlink.MAVLink_gps_raw_int_message(0, fix, 0, 0, 0, 90, 120, 0, 0, 10)


VALK = bz.clean_tune(bz.STARTER_TUNES[0])


# ----- MML ------------------------------------------------------------------


def test_octaves_match_ardupilot_pitch():
    # ArduPilot: note = pc + 12*O + 1, f = 880 * 2**((note-46)/12). A5 (MIDI 81) is 880 Hz.
    for midi in (60, 69, 81, 96):
        o = bz.ap_octave(midi)
        note = midi % 12 + 12 * o + 1
        f_ap = 880 * 2 ** ((note - 46) / 12)
        f_midi = 440 * 2 ** ((midi - 69) / 12)
        assert f_ap == pytest.approx(f_midi)


def test_valkyries_renders_like_the_mockup():
    r = bz.render(VALK)
    assert r.mml == "MFT120L16O2F#B8>D8.<B>D8F#8.DF#8A8.F#A8>C#8.<B4."
    assert len(r.mml) == 48 and len(r.parts) == 1
    assert r.duration_s == pytest.approx(3.75)


def test_rests_lengths_and_octave_jumps():
    tune = bz.clean_tune(
        {"name": "t", "tempo": 100, "notes": [[0, 60, 16], [21, 84, 12], [33, 61, 1]]}
    )
    # 5 sixteenths of rest = 1/4 + 1/16; two octaves up is spelled with O.
    assert bz.render(tune).mml == "MFT100L16O2C1P4P16O4C2.O2C#"


def test_long_tunes_split_into_parts_that_each_stand_alone():
    notes = [[i * 2, 60 + (i * 5) % 30, 2] for i in range(80)]
    tune = bz.clean_tune({"name": "long", "tempo": 150, "notes": notes})
    r = bz.render(tune)
    assert len(r.mml) > bz.MAX_CHARS
    assert len(r.parts) >= 3
    for p in r.parts:
        assert len(p.mml) <= bz.MAX_CHARS
        assert p.mml.startswith("MFT150L16O")  # tempo and octave again in every part
    # parts follow each other with no gaps or overlaps in time
    for a, b in zip(r.parts, r.parts[1:], strict=False):
        assert a.end_step == b.start_step
    assert r.parts[-1].end_step == r.steps == 160


def test_play_tune_fields_avoid_the_strncpy_trap():
    a, b = bz.split_fields("X" * 99)
    assert len(a) == 29 and len(b) == 70
    with pytest.raises(ValueError):
        bz.split_fields("X" * 100)


@pytest.mark.parametrize(
    "raw, why",
    [
        ({"tempo": 20, "notes": []}, "tempo"),
        ({"notes": [[0, 60, 5]]}, "length"),
        ({"notes": [[0, 20, 1]]}, "range"),
        ({"notes": [[0, 60, 4], [2, 62, 1]]}, "overlap"),
        ({"notes": [[510, 60, 4]]}, "bars"),
        ({"notes": [["0", 60, 1]]}, "step, pitch"),
    ],
)
def test_bad_tunes_are_refused(raw, why):
    with pytest.raises(ValueError, match=why):
        bz.clean_tune(raw)


# ----- sending --------------------------------------------------------------


def test_player_sends_parts_on_time():
    link = StubLink()
    notes = [[i * 2, 60 + (i * 7) % 24, 2] for i in range(70)]
    tune = bz.clean_tune({"name": "long", "tempo": 240, "notes": notes})
    r = bz.render(tune)
    player = bz.TunePlayer(link)

    async def go():
        assert player.play(tune)
        assert link.tunes() == [r.parts[0].mml]
        await asyncio.sleep(r.duration_s + 0.2)

    asyncio.run(go())
    assert link.tunes() == [p.mml for p in r.parts]


def test_new_tune_replaces_one_still_playing():
    link = StubLink()
    notes = [[i * 2, 60 + (i * 7) % 24, 2] for i in range(70)]
    long = bz.clean_tune({"name": "long", "tempo": 60, "notes": notes})
    player = bz.TunePlayer(link)

    async def go():
        player.play(long)
        await asyncio.sleep(0.01)
        player.play(VALK)
        assert not player.busy
        await asyncio.sleep(0.05)

    asyncio.run(go())
    assert len(link.tunes()) == 2 and link.tunes()[1] == bz.render(VALK).mml


# ----- storage --------------------------------------------------------------


def test_store_starts_with_starter_tunes_and_nothing_bound(tmp_path):
    s = bz.TuneStore(tmp_path / "tunes.yaml")
    assert [t["id"] for t in s.doc["tunes"]][:2] == ["valkyries", "ready-chirp"]
    assert s.doc["events"] == {} and s.doc["enabled"]
    assert not (tmp_path / "tunes.yaml").exists()


def test_store_round_trip_and_delete_unbinds(tmp_path):
    path = tmp_path / "tunes.yaml"
    s = bz.TuneStore(path)
    t = s.put_tune({"name": "My Tune!", "tempo": 130, "notes": [[0, 72, 2]]})
    assert t["id"] == "my-tune"
    s.bind("armed", None, "my-tune")
    s.bind(None, "RTL", "silent")
    s.set_options({"quiet_while_armed": True})
    again = bz.TuneStore(path)
    assert again.tune("my-tune")["notes"] == [[0, 72, 2]]
    assert again.binding("armed") == "my-tune"
    assert again.binding("mode_changed", "RTL") == "silent"
    assert again.doc["quiet_while_armed"]
    again.delete_tune("my-tune")
    assert again.binding("armed") is None
    assert (tmp_path / "tunes.yaml.bak").exists()
    with pytest.raises(ValueError):
        again.bind("armed", None, "nope")
    with pytest.raises(ValueError):
        again.bind("egg_dropped", None, "valkyries")  # not built yet


def test_store_skips_broken_entries(tmp_path):
    path = tmp_path / "tunes.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "tunes": [
                    {"id": "ok", "name": "ok", "tempo": 120, "notes": [[0, 60, 1]]},
                    {"id": "bad", "name": "bad", "tempo": 5, "notes": []},
                ],
                "events": {"armed": "ok", "landed": "bad", "nonsense": "ok"},
            }
        )
    )
    s = bz.TuneStore(path)
    assert [t["id"] for t in s.doc["tunes"]] == ["ok"]
    assert s.doc["events"] == {"armed": "ok"}


# ----- events ---------------------------------------------------------------


def _player(tmp_path, bindings=None, modes=None, **opts):
    link, clock = StubLink(), Clock()
    store = bz.TuneStore(tmp_path / "tunes.yaml")
    store.doc["events"] = dict(bindings or {})
    store.doc["modes"] = dict(modes or {})
    store.doc.update(opts)
    b = bz.Buzzer(link, store, clock=clock)
    return link, clock, b


ALL = {k: "ready-chirp" for k in bz.EVENT_KEYS}
CHIRP = bz.render(bz.clean_tune(bz.STARTER_TUNES[1])).mml


def outcomes(b):
    return [(h["event"], h["outcome"]) for h in b.events.history]


def test_connect_arm_disarm_and_mode_events(tmp_path):
    link, clock, b = _player(tmp_path, ALL, modes={"RTL": "home-again"})
    link.feed(hb())
    clock.t += 2
    link.feed(hb(armed=True))
    clock.t += 2
    link.feed(hb("RTL", armed=True))
    clock.t += 2
    link.feed(hb("LOITER", armed=True))
    clock.t += 2
    link.feed(hb("LOITER"))
    assert outcomes(b) == [
        ("pi_connected", "play ready-chirp"),
        ("armed", "play ready-chirp"),
        ("mode_changed", "play home-again"),
        ("mode_changed", "play ready-chirp"),
        ("disarmed", "play ready-chirp"),
    ]
    assert link.tunes()[0] == CHIRP
    assert 410 in link.commands  # asked for home at arming


def test_unbound_events_leave_ardupilot_alone(tmp_path):
    link, clock, b = _player(tmp_path)
    link.feed(hb())
    link.feed(hb(armed=True))
    assert outcomes(b) == [("pi_connected", "default"), ("armed", "default")]
    assert link.tunes() == []


def test_silent_quiet_off_and_cooldown(tmp_path):
    link, clock, b = _player(tmp_path, {"armed": "silent", "mode_changed": "ready-chirp"})
    link.feed(hb())
    link.feed(hb(armed=True))
    assert link.tunes() == [bz.SILENT_MML]
    link.feed(hb("LOITER", armed=True))
    link.feed(hb("STABILIZE", armed=True))  # same event again straight away
    assert outcomes(b)[-2:] == [("mode_changed", "play ready-chirp"), ("mode_changed", "cooldown")]
    b.store.doc["quiet_while_armed"] = True
    clock.t += 5
    link.feed(hb("LOITER", armed=True))
    assert outcomes(b)[-1] == ("mode_changed", "quiet")
    b.store.doc["enabled"] = False
    clock.t += 5
    link.feed(hb("STABILIZE"))
    assert outcomes(b)[-1] == ("mode_changed", "off")


def test_gps_fix_only_on_a_change(tmp_path):
    link, clock, b = _player(tmp_path, {"gps_fix": "ready-chirp"})
    link.feed(gps(3))  # already had a fix when we started: no tune
    link.feed(gps(1))
    link.feed(gps(3))
    assert outcomes(b) == [("gps_fix", "play ready-chirp")]


def test_takeoff_reached_home_and_landed(tmp_path):
    binds = {"takeoff": "valkyries", "reached_home": "home-again", "landed": "ready-chirp"}
    link, clock, b = _player(tmp_path, binds)
    link.feed(hb("GUIDED"))
    link.feed(pos(0))
    link.feed(hb("GUIDED", armed=True))
    for alt in (0.5, 2, 5, 9.8, 10, 10, 10, 10, 10):
        link.feed(pos(alt, vz_mps=-2 if alt < 9.8 else 0))
        clock.t += 0.5
    assert outcomes(b)[-1] == ("takeoff", "play valkyries")
    link.feed(pos(10, lat=-35.3635))  # fly ~33 m away
    link.feed(hb("RTL", armed=True))
    link.feed(pos(10, lat=-35.3635))
    link.feed(pos(10, lat=-35.36321))  # back within 5 m of where it armed
    assert outcomes(b)[-1] == ("reached_home", "play home-again")
    for alt in (5, 1, 0.2, 0.0, 0.0, 0.0, 0.0):
        link.feed(pos(alt, vz_mps=0.5 if alt > 0.2 else 0))
        clock.t += 0.5
    assert outcomes(b)[-1] == ("landed", "play ready-chirp")
    assert [o for o in outcomes(b) if o[0] == "landed"] == [("landed", "play ready-chirp")]


def test_waypoints_and_mission_complete(tmp_path):
    link, clock, b = _player(tmp_path, {"waypoint": "ready-chirp", "mission_complete": "valkyries"})
    link.feed(hb("GUIDED", armed=True))
    link.feed(hb("AUTO", armed=True))
    link.mav.mission_request_list_send.assert_called_once()
    link.feed(mavlink.MAVLink_mission_count_message(1, 191, 4, 0))
    for seq in (1, 1, 2, 3):
        clock.t += 2
        link.feed(mavlink.MAVLink_mission_item_reached_message(seq))
    assert [o for o in outcomes(b) if o[0] in ("waypoint", "mission_complete")] == [
        ("waypoint", "play ready-chirp"),
        ("waypoint", "play ready-chirp"),
        ("mission_complete", "play valkyries"),
    ]


# ----- API ------------------------------------------------------------------


def _app(tmp_path, signed_in=True):
    link = StubLink()
    link.feed(hb())
    save_password(tmp_path / "pw", "correct horse")
    auth = Auth(tmp_path / "pw")
    b = bz.Buzzer(link, bz.TuneStore(tmp_path / "tunes.yaml"))
    client = TestClient(create_app(link, auth=auth, buzzer=b))
    if signed_in:
        assert client.post(
            "/api/login", json={"password": "correct horse"}, headers=CSRF
        ).is_success
    return client, link, b


def test_page_and_state_need_no_sign_in(tmp_path):
    client, link, b = _app(tmp_path, signed_in=False)
    assert "Play on quad" in client.get("/buzzer").text
    d = client.get("/api/buzzer").json()
    assert d["link_up"] and not d["signed_in"]
    assert d["tunes"][0]["mml"].startswith("MFT120")
    assert {e["key"] for e in d["events"]} >= {"armed", "reached_home", "mode_changed"}
    r = client.post("/api/buzzer", json={"action": "play", "id": "valkyries"}, headers=CSRF)
    assert r.status_code == 401
    assert link.tunes() == []


def test_api_save_bind_play_and_delete(tmp_path):
    client, link, b = _app(tmp_path)
    tune = {
        "name": "Charge",
        "tempo": 180,
        "notes": [[0, 67, 1], [1, 72, 1], [2, 76, 1], [3, 79, 4]],
    }

    def post(**body):
        return client.post("/api/buzzer", json=body, headers=CSRF)

    r = post(action="save", tune=tune)
    assert r.status_code == 200, r.text
    tid = r.json()["saved"]
    assert post(action="bind", event="armed", tune=tid).status_code == 200
    d = post(action="bind", mode="AUTO", tune="valkyries").json()
    t = next(x for x in d["tunes"] if x["id"] == tid)
    assert t["used_by"] == ["armed"]
    assert next(m for m in d["modes"] if m["mode"] == "AUTO")["tune"] == "valkyries"
    r = post(action="play", tune=tune)
    assert r.status_code == 200 and link.tunes()[-1] == "MFT180L16O2G>CEG4"
    assert post(action="play", id=tid).status_code == 400  # pressed again too fast
    assert post(action="bind", event="armed", tune="missing").status_code == 400
    assert post(action="save", tune={**tune, "notes": [[0, 60, 7]]}).status_code == 400
    assert post(action="options", values={"enabled": False}).json()["enabled"] is False
    assert post(action="delete", id=tid).status_code == 200
    on_disk = yaml.safe_load((tmp_path / "tunes.yaml").read_text())
    assert on_disk["events"] == {} and on_disk["modes"] == {"AUTO": "valkyries"}


def test_play_without_link_says_so(tmp_path):
    client, link, b = _app(tmp_path)
    link.connected = False
    r = client.post("/api/buzzer", json={"action": "play", "id": "valkyries"}, headers=CSRF)
    assert r.status_code == 400 and "no link" in r.json()["error"]
