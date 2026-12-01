"""Buzzer tunes (Phase 5b): compose tunes in the browser, play them on the Pixhawk.

A tune is a list of notes on a sixteenth-note grid, ``[step, midi, length]``,
plus a tempo. :func:`render` turns it into ArduPilot's MML (the QBasic PLAY
language) and the Pi sends that with MAVLink ``PLAY_TUNE``.

What ArduCopter 3.6.12 does with ``PLAY_TUNE`` (libraries/AP_Notify/ToneAlarm.cpp
and MMLPlayer.cpp on the Copter-3.6 branch):

* it stops whatever is playing, stock tone included, and plays the new string
* the string is ``tune`` (30 bytes) followed by ``tune2`` (MAVLink 2 extension),
  cut to 99 characters. ``tune`` is copied with strncpy and is not
  NUL-terminated when it is exactly 30 long, so we put at most 29 characters
  there and the rest in ``tune2``
* note number = pitch class + 12 * octave + 1 and frequency
  = 880 * 2 ** ((note - 46) / 12), so MML octave ``O`` = MIDI octave - 3
  (A5 = 880 Hz is ``O3A``)
* in the default "normal" mode each note sounds for 7/8 of its length

Tunes longer than 99 characters are split at note boundaries into parts that
each start with the tempo and octave again. :class:`TunePlayer` sends each part
when the one before it should have finished.

Everything is stored in ``config/tunes.yaml`` (next to local.yaml, not in git):
the tunes, which event plays which tune, and the two switches. When the file
does not exist yet, a few starter tunes are offered and no event is bound, so
the quad sounds stock until you choose otherwise.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from quad_controller.config import LOCAL_CONFIG
from quad_controller.logging_setup import log_event

log = logging.getLogger("quad_controller.buzzer")

NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
# Note lengths the editor offers, in sixteenths, and their MML length token.
# The default length is L16, so a sixteenth needs no number.
LEN_TOKEN = {1: "", 2: "8", 3: "8.", 4: "4", 6: "4.", 8: "2", 12: "2.", 16: "1"}
REST_TOKEN = {1: "16", 2: "8", 3: "8.", 4: "4", 6: "4.", 8: "2", 12: "2.", 16: "1"}
MAX_CHARS = 99  # AP_NOTIFY_TONEALARM_TONE_BUF_SIZE (100) minus the NUL
FIRST_FIELD = 29  # see the module docstring
MIDI_MIN, MIDI_MAX = 36, 119  # MML octaves 0..6
TEMPO_MIN, TEMPO_MAX = 40, 255  # ArduPilot stops below 32
MAX_STEPS = 512  # 32 bars of sixteenths
MAX_NOTES = 400
MAX_TUNES = 50
NAME_MAX = 60
SILENT_MML = "MFT255P64"  # a 1/64 rest at full speed: stops a stock tone, plays nothing
SILENT = "silent"  # binding value for "cut the stock tone, play nothing"
HOME_RADIUS_M = 5.0
TUNES_FILE = LOCAL_CONFIG.parent / "tunes.yaml"

# Copter flight modes a person might switch to, for per-mode tunes.
MODES = (
    "STABILIZE",
    "ALT_HOLD",
    "LOITER",
    "POSHOLD",
    "GUIDED",
    "AUTO",
    "RTL",
    "SMART_RTL",
    "LAND",
    "BRAKE",
    "ACRO",
    "DRIFT",
    "SPORT",
    "CIRCLE",
)


@dataclass(frozen=True)
class Event:
    key: str
    group: str  # ground | flight | later
    label: str
    help: str
    stock: bool = False  # ArduPilot plays its own tone here; ours cuts it short
    available: bool = True


EVENTS = (
    Event(
        "pi_connected",
        "ground",
        "Pi connected to the Pixhawk",
        "Plays once when the Pi first hears the Pixhawk after starting.",
    ),
    Event(
        "armed",
        "ground",
        "Armed",
        "Cuts ArduPilot's 3 s arming tone short: a blip of it, then your tune.",
        stock=True,
    ),
    Event("disarmed", "ground", "Disarmed", "Replaces the stock disarm beep.", stock=True),
    Event(
        "mode_changed",
        "ground",
        "Flight mode changed",
        "One tune for any mode, or pick a tune per mode below.",
        stock=True,
    ),
    Event("gps_fix", "ground", "GPS ready (3D fix)", "The quad knows where it is."),
    Event(
        "takeoff",
        "flight",
        "Takeoff reached height",
        "The quad climbed above 1 m and levelled off. From the dashboard, RC or a mission.",
    ),
    Event(
        "waypoint", "flight", "Waypoint reached", "Replaces the stock waypoint beep.", stock=True
    ),
    Event(
        "mission_complete",
        "flight",
        "Mission complete",
        "The last mission item is done. Replaces the stock finished tone.",
        stock=True,
    ),
    Event(
        "reached_home", "flight", "Reached home", f"RTL arrives within {HOME_RADIUS_M:g} m of home."
    ),
    Event("landed", "flight", "Landed", "Back on the ground after a flight."),
    Event(
        "egg_dropped",
        "later",
        "Egg dropped",
        "From the egg dropper plugin (Phase 6).",
        available=False,
    ),
    Event(
        "photo_taken",
        "later",
        "Photo taken",
        "Once the camera publishes events (Phase 6 plugin system).",
        available=False,
    ),
)
EVENT_KEYS = {e.key for e in EVENTS if e.available}

# Shown on the page so it is clear what the Pi will not touch.
WARNINGS = (
    ("Low battery", "Repeats until the battery is swapped."),
    ("Failsafe (RC, GCS or EKF)", "ArduPilot's attention tone."),
    ("Pre-arm check failed", "The 'not ready' tone."),
    ("Vehicle lost / land warning", "Continuous alarms restart about 2 s after any tune."),
)

STARTER_TUNES: list[dict[str, Any]] = [
    {
        "id": "valkyries",
        "name": "Ride of the Valkyries (snippet)",
        "tempo": 120,
        "notes": [
            [0, 66, 1],
            [1, 71, 2],
            [3, 74, 3],
            [6, 71, 1],
            [7, 74, 2],
            [9, 78, 3],
            [12, 74, 1],
            [13, 78, 2],
            [15, 81, 3],
            [18, 78, 1],
            [19, 81, 2],
            [21, 85, 3],
            [24, 83, 6],
        ],
    },
    {
        "id": "ready-chirp",
        "name": "Ready chirp",
        "tempo": 140,
        "notes": [[0, 72, 1], [1, 76, 1], [2, 79, 2]],
    },
    {
        "id": "egg-away",
        "name": "Egg away!",
        "tempo": 160,
        "notes": [[0, 80, 1], [1, 75, 1], [2, 72, 1], [3, 68, 4]],
    },
    {
        "id": "home-again",
        "name": "Home again",
        "tempo": 110,
        "notes": [[0, 67, 2], [2, 72, 2], [4, 76, 2], [6, 79, 4], [10, 76, 2], [12, 79, 6]],
    },
]


# ----- tunes -----------------------------------------------------------------


@dataclass
class Part:
    mml: str
    start_step: int
    end_step: int


@dataclass
class Rendered:
    mml: str  # the whole tune as one string (may be over 99 characters)
    parts: list[Part]
    tempo: int
    steps: int  # where the last note ends

    def seconds(self, step: float) -> float:
        return step * 15.0 / self.tempo  # a sixteenth is a quarter of a beat

    @property
    def duration_s(self) -> float:
        return self.seconds(self.steps)

    def as_dict(self) -> dict:
        return {
            "mml": self.mml,
            "chars": len(self.mml),
            "parts": [
                {"mml": p.mml, "start_s": round(self.seconds(p.start_step), 3)} for p in self.parts
            ],
            "duration_s": round(self.duration_s, 2),
        }


def ap_octave(midi: int) -> int:
    return midi // 12 - 3


def note_name(midi: int) -> str:
    return f"{NAMES[midi % 12]}{midi // 12 - 1}"


def clean_tune(raw: Any, *, keep_id: str | None = None) -> dict:
    """Validate a tune from the browser or the file. Raises ValueError with a readable reason."""
    if not isinstance(raw, dict):
        raise ValueError("tune must be an object")
    name = str(raw.get("name") or "").strip()[:NAME_MAX] or "Untitled tune"
    tempo = raw.get("tempo", 120)
    if isinstance(tempo, bool) or not isinstance(tempo, int | float) or tempo != int(tempo):
        raise ValueError("tempo must be a whole number")
    tempo = int(tempo)
    if not TEMPO_MIN <= tempo <= TEMPO_MAX:
        raise ValueError(f"tempo must be {TEMPO_MIN} to {TEMPO_MAX}")
    notes_in = raw.get("notes") or []
    if not isinstance(notes_in, list):
        raise ValueError("notes must be a list")
    if len(notes_in) > MAX_NOTES:
        raise ValueError(f"at most {MAX_NOTES} notes")
    notes = []
    for n in notes_in:
        if (
            not isinstance(n, list | tuple)
            or len(n) != 3
            or not all(isinstance(v, int) and not isinstance(v, bool) for v in n)
        ):
            raise ValueError("each note must be [step, pitch, length]")
        step, midi, length = n
        if length not in LEN_TOKEN:
            raise ValueError(f"note length {length} is not one the buzzer can play")
        if step < 0 or step + length > MAX_STEPS:
            raise ValueError(f"notes must fit in {MAX_STEPS // 16} bars")
        if not MIDI_MIN <= midi <= MIDI_MAX:
            raise ValueError(f"{note_name(midi)} is outside the buzzer's range")
        notes.append([step, midi, length])
    notes.sort()
    for a, b in zip(notes, notes[1:], strict=False):
        if b[0] < a[0] + a[2]:
            a_name, b_name = note_name(a[1]), note_name(b[1])
            raise ValueError(f"{a_name} and {b_name} overlap: the buzzer plays one note at a time")
    tid = keep_id if keep_id is not None else raw.get("id")
    out = {"name": name, "tempo": tempo, "notes": notes}
    if tid:
        out["id"] = str(tid)
    return out


def _rest_tokens(steps: int) -> list[str]:
    out = []
    for size in (16, 12, 8, 6, 4, 3, 2, 1):
        while steps >= size:
            out.append("P" + REST_TOKEN[size])
            steps -= size
    return out


def render(tune: dict, max_chars: int = MAX_CHARS) -> Rendered:
    """MML for a cleaned tune, whole and split into parts of at most ``max_chars``."""
    tempo = int(tune["tempo"])
    notes = sorted(tune["notes"])
    header = f"MFT{tempo}L16"
    # (start_step, end_step, kind, payload): rests between notes, then the note.
    events: list[tuple[int, int, str, Any]] = []
    t = 0
    for step, midi, length in notes:
        if step > t:
            pos = t
            for tok in _rest_tokens(step - t):
                n = _rest_len(tok)
                events.append((pos, pos + n, "rest", tok))
                pos += n
        events.append((step, step + length, "note", (midi, length)))
        t = step + length

    def token(ev, octave: int | None) -> tuple[str, int | None]:
        _, _, kind, payload = ev
        if kind == "rest":
            return payload, octave
        midi, length = payload
        o = ap_octave(midi)
        if octave is None or abs(o - octave) > 1:
            prefix = f"O{o}"
        elif o == octave + 1:
            prefix = ">"
        elif o == octave - 1:
            prefix = "<"
        else:
            prefix = ""
        return prefix + NAMES[midi % 12] + LEN_TOKEN[length], o

    whole, octave = header, None
    for ev in events:
        tok, octave = token(ev, octave)
        whole += tok

    parts: list[Part] = []
    cur: Part | None = None
    octave = None
    for ev in events:
        if cur is None and ev[2] == "rest":
            continue  # a part starts on its first note; the gap is timing, not text
        if cur is None:
            cur, octave = Part(header, ev[0], ev[1]), None
        tok, new_oct = token(ev, octave)
        if len(cur.mml) + len(tok) > max_chars:
            parts.append(cur)
            if ev[2] == "rest":
                cur = None
                continue
            cur, octave = Part(header, ev[0], ev[1]), None
            tok, new_oct = token(ev, None)
        cur.mml += tok
        cur.end_step = ev[1]
        octave = new_oct
    if cur is not None:
        parts.append(cur)
    # Trailing rests inside a part add nothing audible; drop them.
    for p in parts:
        p.mml = re.sub(r"(P\d+\.?)+$", "", p.mml)
    return Rendered(whole, parts, tempo, notes[-1][0] + notes[-1][2] if notes else 0)


def _rest_len(tok: str) -> int:
    return {"P" + v: k for k, v in REST_TOKEN.items()}[tok]


def split_fields(mml: str) -> tuple[bytes, bytes]:
    """PLAY_TUNE's ``tune`` and ``tune2`` for one string of at most 99 characters."""
    data = mml.encode("ascii")
    if len(data) > MAX_CHARS:
        raise ValueError(f"one PLAY_TUNE holds at most {MAX_CHARS} characters")
    return data[:FIRST_FIELD], data[FIRST_FIELD:]


# ----- sending ---------------------------------------------------------------


class TunePlayer:
    """Sends tunes to the buzzer, one at a time. A new tune replaces one still playing."""

    def __init__(self, link, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.link = link
        self.clock = clock
        self._task: asyncio.Task | None = None
        self.sent: int = 0
        self.last: dict | None = None

    def send_mml(self, mml: str) -> bool:
        tune, tune2 = split_fields(mml)
        ok = self.link.send(
            lambda m: m.play_tune_send(
                self.link.target_system, self.link.target_component, tune, tune2
            )
        )
        if ok:
            self.sent += 1
        return ok

    def play(self, tune: dict, reason: str = "play") -> bool:
        """Start playing; returns False if the first part could not be sent."""
        r = render(tune)
        if not r.parts:
            return False
        self.cancel()
        if not self.send_mml(r.parts[0].mml):
            return False
        self.last = {"name": tune.get("name"), "reason": reason, "at": time.time()}
        log_event(
            log,
            logging.INFO,
            "tune",
            name=tune.get("name"),
            reason=reason,
            parts=len(r.parts),
            chars=len(r.mml),
        )
        if len(r.parts) > 1:
            self._task = asyncio.get_running_loop().create_task(self._rest(r))
        return True

    def silence(self, reason: str = "silent") -> bool:
        self.cancel()
        ok = self.send_mml(SILENT_MML)
        if ok:
            log_event(log, logging.INFO, "tune", name=SILENT, reason=reason)
        return ok

    def cancel(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
        self._task = None

    @property
    def busy(self) -> bool:
        return self._task is not None and not self._task.done()

    async def _rest(self, r: Rendered) -> None:
        t0 = self.clock()
        for part in r.parts[1:]:
            wait = r.seconds(part.start_step - r.parts[0].start_step) - (self.clock() - t0)
            if wait > 0:
                await asyncio.sleep(wait)
            if not self.send_mml(part.mml):
                return


# ----- storage ---------------------------------------------------------------


def _slug(name: str, taken: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:30] or "tune"
    tid, i = base, 2
    while tid in taken:
        tid, i = f"{base}-{i}", i + 1
    return tid


class TuneStore:
    """config/tunes.yaml: tunes, event bindings and the two switches."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path).expanduser() if path else TUNES_FILE
        self.doc = self._load()

    def _defaults(self) -> dict:
        return {
            "enabled": True,
            "quiet_while_armed": False,
            "tunes": copy.deepcopy(STARTER_TUNES),
            "events": {},
            "modes": {},
        }

    def _load(self) -> dict:
        doc = self._defaults()
        if not self.path.exists():
            return doc
        try:
            raw = yaml.safe_load(self.path.read_text("utf-8")) or {}
        except (OSError, yaml.YAMLError) as exc:
            log_event(log, logging.ERROR, "tunes_unreadable", file=str(self.path), error=str(exc))
            self.error = f"could not read {self.path.name}: {exc}"
            return doc
        if not isinstance(raw, dict):
            return doc
        doc["enabled"] = bool(raw.get("enabled", True))
        doc["quiet_while_armed"] = bool(raw.get("quiet_while_armed", False))
        tunes, seen = [], set()
        for t in raw.get("tunes") or []:
            try:
                t = clean_tune(t)
            except ValueError as exc:
                log_event(log, logging.WARNING, "tune_skipped", error=str(exc))
                continue
            t["id"] = t.get("id") if t.get("id") and t["id"] not in seen else _slug(t["name"], seen)
            seen.add(t["id"])
            tunes.append(t)
        doc["tunes"] = tunes
        ids = seen | {SILENT}
        ev = raw.get("events") or {}
        doc["events"] = {k: v for k, v in ev.items() if k in EVENT_KEYS and v in ids}
        md = raw.get("modes") or {}
        doc["modes"] = {k: v for k, v in md.items() if k in MODES and v in ids}
        return doc

    error: str | None = None

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            self.path.with_name(self.path.name + ".bak").write_text(
                self.path.read_text("utf-8"), "utf-8"
            )
        tmp = self.path.with_name(self.path.name + ".tmp")
        header = (
            "# Buzzer tunes and the events that play them. The dashboard's buzzer editor\n"
            f"# writes this file; the previous version is in {self.path.name}.bak.\n"
            "# notes are [step, MIDI pitch, length]; a step is a sixteenth note.\n"
        )
        body = yaml.safe_dump(self.doc, sort_keys=False, default_flow_style=None, width=100)
        tmp.write_text(header + body, "utf-8")
        tmp.replace(self.path)
        self.error = None

    # -- queries --
    def tune(self, tid: str) -> dict | None:
        return next((t for t in self.doc["tunes"] if t["id"] == tid), None)

    def binding(self, event: str, mode: str | None = None) -> str | None:
        if event == "mode_changed" and mode and mode in self.doc["modes"]:
            return self.doc["modes"][mode]
        return self.doc["events"].get(event)

    # -- changes --
    def put_tune(self, raw: Any) -> dict:
        tid = raw.get("id") if isinstance(raw, dict) else None
        existing = self.tune(tid) if tid else None
        if existing is None and len(self.doc["tunes"]) >= MAX_TUNES:
            raise ValueError(f"at most {MAX_TUNES} tunes")
        taken = {t["id"] for t in self.doc["tunes"]}
        tune = clean_tune(
            raw, keep_id=tid if existing else _slug(str(raw.get("name") or ""), taken)
        )
        if not tune["notes"]:
            raise ValueError("add at least one note before saving")
        if existing:
            existing.update(tune)
        else:
            self.doc["tunes"].append(tune)
        self.save()
        return tune

    def delete_tune(self, tid: str) -> None:
        if self.tune(tid) is None:
            raise ValueError("no such tune")
        self.doc["tunes"] = [t for t in self.doc["tunes"] if t["id"] != tid]
        for table in ("events", "modes"):
            self.doc[table] = {k: v for k, v in self.doc[table].items() if v != tid}
        self.save()

    def bind(self, event: str | None, mode: str | None, value: Any) -> None:
        if value is not None and value != SILENT and self.tune(str(value)) is None:
            raise ValueError("no such tune")
        if mode is not None:
            if mode not in MODES:
                raise ValueError(f"unknown flight mode {mode!r}")
            table, key = self.doc["modes"], mode
        else:
            if event not in EVENT_KEYS:
                raise ValueError(f"unknown event {event!r}")
            table, key = self.doc["events"], event
        if value is None:
            table.pop(key, None)
        else:
            table[key] = str(value)
        self.save()

    def set_options(self, values: Any) -> None:
        if not isinstance(values, dict) or not values:
            raise ValueError("nothing to change")
        for key, value in values.items():
            if key not in ("enabled", "quiet_while_armed") or not isinstance(value, bool):
                raise ValueError(f"{key} cannot be changed here")
            self.doc[key] = value
        self.save()


# ----- events ----------------------------------------------------------------


def _distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    k = 111_320.0
    dx = (lon2 - lon1) * k * math.cos(math.radians((lat1 + lat2) / 2))
    dy = (lat2 - lat1) * k
    return math.hypot(dx, dy)


@dataclass
class _Watch:
    """What the event player remembers between messages."""

    heard: bool = False
    armed: bool | None = None
    mode: str | None = None
    gps3d: bool | None = None
    airborne: bool = False
    took_off: bool = False
    steady_since: float | None = None
    low_since: float | None = None
    alt: float | None = None
    climb: float = 0.0
    lat: float | None = None
    lon: float | None = None
    home: tuple[float, float] | None = None
    home_from_fc: bool = False
    away_from_home: bool = False
    reached_home: bool = False
    mission_count: int | None = None
    last_reached: int | None = None
    fired: list[tuple[float, str]] = field(default_factory=list)


class EventPlayer:
    """Watches the MAVLink stream for flight events and plays the bound tunes.

    Read-only toward the aircraft apart from PLAY_TUNE and two harmless
    requests: the mission item count (MISSION_REQUEST_LIST, when AUTO starts,
    to know which item is the last) and the home position (MAV_CMD_GET_HOME_POSITION
    at arming).
    """

    COOLDOWN_S = 1.0  # the same event never plays twice within this
    CLIMB_STEADY = 0.3  # m/s
    STEADY_FOR_S = 1.5
    AIRBORNE_M = 1.0
    LANDED_M = 0.5

    def __init__(self, link, store: TuneStore, player: TunePlayer, *, clock=time.monotonic):
        self.link = link
        self.store = store
        self.player = player
        self.clock = clock
        self.w = _Watch()
        self._last_fire: dict[str, float] = {}
        self.history: list[dict] = []
        link.subscribe(self.on_message)

    # -- firing --
    def fire(self, event: str, mode: str | None = None) -> str:
        """Play what is bound to ``event``. Returns what happened, for logs and tests."""
        now = self.clock()
        key = f"{event}:{mode}" if mode else event
        outcome = self._decide(event, mode, now)
        self.history.append({"event": event, "mode": mode, "outcome": outcome, "at": time.time()})
        del self.history[:-20]
        if outcome.startswith("play") or outcome == "silent":
            self._last_fire[key] = now
        return outcome

    def _decide(self, event: str, mode: str | None, now: float) -> str:
        doc = self.store.doc
        binding = self.store.binding(event, mode)
        if binding is None:
            return "default"
        if not doc["enabled"]:
            return "off"
        if doc["quiet_while_armed"] and self.w.armed:
            return "quiet"
        key = f"{event}:{mode}" if mode else event
        if now - self._last_fire.get(key, -1e9) < self.COOLDOWN_S:
            return "cooldown"
        if binding == SILENT:
            return "silent" if self.player.silence(reason=event) else "not-sent"
        tune = self.store.tune(binding)
        if tune is None:
            return "default"
        try:
            ok = self.player.play(tune, reason=event)
        except RuntimeError:  # no running loop (tests calling outside asyncio)
            ok = self.player.send_mml(render(tune).parts[0].mml)
        return f"play {binding}" if ok else "not-sent"

    # -- watching --
    def on_message(self, msg) -> None:
        kind = msg.get_type()
        handler = getattr(self, f"_on_{kind.lower()}", None)
        if handler is not None:
            handler(msg, self.clock())

    def _on_heartbeat(self, msg, now: float) -> None:
        from quad_controller.mavlink import is_armed, is_autopilot_heartbeat, mode_name

        if not is_autopilot_heartbeat(msg):
            return
        w = self.w
        armed, mode = is_armed(msg), mode_name(msg)
        if not w.heard:
            w.heard = True
            w.armed, w.mode = armed, mode
            self.fire("pi_connected")
            if mode == "AUTO":
                self._ask_mission_count()
            return
        if armed != w.armed:
            w.armed = armed
            if armed:
                self._on_armed()
                self.fire("armed")
            else:
                w.airborne = False
                self.fire("disarmed")
        if mode != w.mode:
            w.mode = mode
            w.reached_home = False
            w.away_from_home = False
            if mode == "AUTO":
                self._ask_mission_count()
            self.fire("mode_changed", mode=mode if mode in self.store.doc["modes"] else None)

    def _on_armed(self) -> None:
        w = self.w
        w.took_off = False
        w.airborne = False
        w.steady_since = w.low_since = None
        w.reached_home = False
        if w.lat is not None and not w.home_from_fc:
            w.home = (w.lat, w.lon)  # ArduCopter sets home where it arms
        w.home_from_fc = False
        self.link.command_long(410, [])  # MAV_CMD_GET_HOME_POSITION (3.6 supports it)

    def _ask_mission_count(self) -> None:
        self.w.mission_count = None
        self.w.last_reached = None
        self.link.send(
            lambda m: m.mission_request_list_send(
                self.link.target_system, self.link.target_component
            )
        )

    def _on_gps_raw_int(self, msg, now: float) -> None:
        good = msg.fix_type >= 3
        if self.w.gps3d is False and good:
            self.fire("gps_fix")
        self.w.gps3d = good

    def _on_global_position_int(self, msg, now: float) -> None:
        w = self.w
        w.alt = msg.relative_alt / 1000.0
        w.climb = -msg.vz / 100.0
        if msg.lat or msg.lon:
            w.lat, w.lon = msg.lat / 1e7, msg.lon / 1e7
        if not w.armed:
            return
        steady = abs(w.climb) < self.CLIMB_STEADY
        if w.alt >= self.AIRBORNE_M:
            w.airborne = True
            w.low_since = None
            if not w.took_off:
                w.steady_since = (w.steady_since or now) if steady else None
                if w.steady_since is not None and now - w.steady_since >= self.STEADY_FOR_S:
                    w.took_off = True
                    self.fire("takeoff")
        elif w.airborne and w.alt < self.LANDED_M:
            w.low_since = (w.low_since or now) if steady else None
            if w.low_since is not None and now - w.low_since >= self.STEADY_FOR_S:
                w.airborne = False
                w.took_off = False
                self.fire("landed")
        if w.mode == "RTL" and w.home is not None and w.lat is not None:
            d = _distance_m(w.lat, w.lon, *w.home)
            if d > HOME_RADIUS_M * 2:
                w.away_from_home = True
            elif d <= HOME_RADIUS_M and w.away_from_home and not w.reached_home:
                w.reached_home = True
                self.fire("reached_home")

    def _on_home_position(self, msg, now: float) -> None:
        self.w.home = (msg.latitude / 1e7, msg.longitude / 1e7)
        self.w.home_from_fc = True

    def _on_mission_count(self, msg, now: float) -> None:
        if getattr(msg, "mission_type", 0) == 0:
            self.w.mission_count = int(msg.count)

    def _on_mission_item_reached(self, msg, now: float) -> None:
        w = self.w
        seq = int(msg.seq)
        if seq == w.last_reached:
            return  # ArduPilot may repeat it
        w.last_reached = seq
        if w.mission_count is not None and seq >= w.mission_count - 1:
            self.fire("mission_complete")
        else:
            self.fire("waypoint")


# ----- the page's API --------------------------------------------------------


class Buzzer:
    """Everything /api/buzzer needs, in one place."""

    PLAY_GAP_S = 0.3  # Play on quad presses closer than this are refused

    def __init__(self, link, store: TuneStore | None = None, *, clock=time.monotonic) -> None:
        self.link = link
        self.store = store or TuneStore()
        self.player = TunePlayer(link, clock=clock)
        self.events = EventPlayer(link, self.store, self.player, clock=clock)
        self.clock = clock
        self._last_play = -1e9

    def describe(self) -> dict:
        doc = self.store.doc
        hb = self.link.state.heartbeat
        tunes = []
        for t in doc["tunes"]:
            used = [e.key for e in EVENTS if doc["events"].get(e.key) == t["id"]]
            used += [f"mode:{m}" for m, v in doc["modes"].items() if v == t["id"]]
            tunes.append({**t, **render(t).as_dict(), "used_by": used})
        return {
            "file": str(self.store.path),
            "error": self.store.error,
            "enabled": doc["enabled"],
            "quiet_while_armed": doc["quiet_while_armed"],
            "tunes": tunes,
            "events": [
                {
                    "key": e.key,
                    "group": e.group,
                    "label": e.label,
                    "help": e.help,
                    "stock": e.stock,
                    "available": e.available,
                    "tune": doc["events"].get(e.key),
                }
                for e in EVENTS
            ],
            "modes": [{"mode": m, "tune": doc["modes"].get(m)} for m in MODES],
            "warnings": [list(w) for w in WARNINGS],
            "history": self.events.history[-8:],
            "link_up": not hb.is_stale(),
            "armed": bool(hb.armed),
            "limits": {
                "max_chars": MAX_CHARS,
                "midi_min": MIDI_MIN,
                "midi_max": MIDI_MAX,
                "tempo_min": TEMPO_MIN,
                "tempo_max": TEMPO_MAX,
                "max_steps": MAX_STEPS,
                "lengths": sorted(LEN_TOKEN),
            },
        }

    def run(self, action: str, doc: dict) -> dict:
        if action == "play":
            now = self.clock()
            if now - self._last_play < self.PLAY_GAP_S:
                raise ValueError("slow down: one tune at a time")
            raw = doc.get("tune")
            if raw is None and doc.get("id"):
                raw = self.store.tune(str(doc["id"]))
                if raw is None:
                    raise ValueError("no such tune")
            tune = clean_tune(raw)
            if not tune["notes"]:
                raise ValueError("the tune has no notes")
            if not self.player.play(tune, reason="play on quad"):
                raise ValueError("no link to the Pixhawk, so the tune was not sent")
            self._last_play = now
            return {"sent": True, **render(tune).as_dict()}
        if action == "stop":
            return {"stopped": self.player.silence(reason="stop")}
        if action == "save":
            tune = self.store.put_tune(doc.get("tune"))
            return {"saved": tune["id"]}
        if action == "delete":
            self.store.delete_tune(str(doc.get("id", "")))
            return {"deleted": True}
        if action == "bind":
            mode = doc.get("mode")
            self.store.bind(doc.get("event"), None if mode is None else str(mode), doc.get("tune"))
            return {"bound": True}
        if action == "options":
            self.store.set_options(doc.get("values"))
            return {"saved": True}
        raise ValueError(f"unknown action {action!r}")
