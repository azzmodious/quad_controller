"""Dashboard settings screen: change a safe subset of the config from the browser.

Changes are written to config/local.yaml (or the file named by QC_CONFIG /
--config), the same file you would edit by hand. Before anything is written the
whole new config is loaded and validated, the old file is kept as
``local.yaml.bak``, and the new file replaces it atomically.

Some settings take effect straight away (``live``); the rest need the service
to restart, which the page can do when it runs under systemd.

Deliberately not editable here: the connection to the Pixhawk (a typo would cut
the link you'd need to fix it), the web host/port and password file, and
``safety.allow_real_aircraft_arming``, which stays a file-only switch until the
Phase 5 safety checks exist.
"""

from __future__ import annotations

import copy
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from quad_controller.config import LOCAL_CONFIG, Config, ConfigError, load_config
from quad_controller.logging_setup import log_event

log = logging.getLogger("quad_controller.settings")

LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")


@dataclass(frozen=True)
class Setting:
    key: str  # dotted path, e.g. "safety.allow_motor_test"
    section: str
    label: str
    help: str
    kind: str  # bool | int | float | choice
    live: bool
    min: float | None = None
    max: float | None = None
    step: float | None = None
    unit: str = ""
    choices: tuple[str, ...] = ()

    def check(self, value: Any) -> Any:
        if self.kind == "bool":
            if not isinstance(value, bool):
                raise ValueError(f"{self.label}: must be on or off")
            return value
        if self.kind == "choice":
            if value not in self.choices:
                raise ValueError(f"{self.label}: must be one of {', '.join(self.choices)}")
            return value
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ValueError(f"{self.label}: must be a number")
        if self.kind == "int":
            if value != int(value):
                raise ValueError(f"{self.label}: must be a whole number")
            value = int(value)
        else:
            value = float(value)
        if self.min is not None and value < self.min or self.max is not None and value > self.max:
            raise ValueError(f"{self.label}: must be {self.min:g} to {self.max:g}{self.unit}")
        return value


SETTINGS = (
    Setting(
        "safety.allow_motor_test",
        "Safety",
        "Allow motor setup on the real quad",
        "Turns on the motor setup wizard for the real aircraft. Props off, on the bench. "
        "It never arms for flight.",
        "bool",
        live=True,
    ),
    Setting(
        "motors.max_test_pct",
        "Motor setup",
        "Highest test throttle",
        "The wizard can never ask for more than this.",
        "int",
        live=True,
        min=1,
        max=30,
        step=1,
        unit="%",
    ),
    Setting(
        "motors.max_test_s",
        "Motor setup",
        "Longest single spin",
        "The Pixhawk stops the motor by itself after this.",
        "float",
        live=True,
        min=0.5,
        max=5,
        step=0.5,
        unit=" s",
    ),
    Setting(
        "motors.default_test_pct",
        "Motor setup",
        "Default test throttle",
        "Used until the wizard measures where your motors start.",
        "int",
        live=True,
        min=1,
        max=30,
        step=1,
        unit="%",
    ),
    Setting(
        "link.degraded_after_s",
        "Link",
        "Link degraded after",
        "Show the link as degraded when nothing has arrived for this long.",
        "float",
        live=False,
        min=0.3,
        max=10,
        step=0.1,
        unit=" s",
    ),
    Setting(
        "link.lost_after_s",
        "Link",
        "Link lost after",
        "Show the link as lost after this long. Must be more than 'degraded after'.",
        "float",
        live=False,
        min=0.5,
        max=30,
        step=0.5,
        unit=" s",
    ),
    Setting(
        "link.heartbeat_hz",
        "Link",
        "Pi heartbeat rate",
        "How often the Pi tells the Pixhawk it is alive.",
        "float",
        live=False,
        min=0.5,
        max=10,
        step=0.5,
        unit=" Hz",
    ),
    Setting(
        "web.rate_hz",
        "Dashboard",
        "Telemetry updates",
        "Updates per second sent to each browser. Lower helps a slow connection.",
        "float",
        live=False,
        min=1,
        max=30,
        step=1,
        unit=" Hz",
    ),
    Setting(
        "recorder.rate_hz",
        "Recording",
        "Recording rate",
        "Snapshots per second when recording a flight.",
        "float",
        live=False,
        min=1,
        max=50,
        step=1,
        unit=" Hz",
    ),
    Setting(
        "logging.level",
        "Logging",
        "Log level",
        "DEBUG is chatty; use it while chasing a problem.",
        "choice",
        live=True,
        choices=LEVELS,
    ),
)
BY_KEY = {s.key: s for s in SETTINGS}


def _get(cfg_dict: dict, key: str):
    node: Any = cfg_dict
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def _set(doc: dict, key: str, value) -> None:
    parts = key.split(".")
    node = doc
    for part in parts[:-1]:
        if not isinstance(node.get(part), dict):
            node[part] = {}
        node = node[part]
    node[parts[-1]] = value


def _as_dict(cfg: Config) -> dict:
    from dataclasses import asdict

    return asdict(cfg)


def under_systemd() -> bool:
    return bool(os.environ.get("INVOCATION_ID"))


class SettingsManager:
    def __init__(self, cfg: Config, *, path: str | Path | None = None, on_change=None) -> None:
        self.cfg = cfg
        self.path = Path(path) if path else self._file_for(cfg)
        self.on_change = on_change or (lambda cfg, changed: None)
        self.pending_restart: set[str] = set()
        self.restart_requested = False
        self.request_stop = None  # set by the service: a callable that stops it

    @staticmethod
    def _file_for(cfg: Config) -> Path:
        # The last source is the override file when there is one.
        if len(cfg.sources) > 1:
            return Path(cfg.sources[-1])
        return LOCAL_CONFIG

    def describe(self) -> dict:
        current = _as_dict(self.cfg)
        saved = _as_dict(self._load_candidate({}))
        return {
            "file": str(self.path),
            "can_restart": under_systemd() and self.request_stop is not None,
            "pending_restart": sorted(self.pending_restart),
            "locked": {
                "safety.allow_real_aircraft_arming": {
                    "label": "Allow arming and flight commands on the real quad",
                    "value": self.cfg.safety.allow_real_aircraft_arming,
                    "why": "Stays a file-only switch until the Phase 5 safety checks pass.",
                },
                "target.connection": {
                    "label": "Pixhawk connection",
                    "value": self.cfg.target.connection,
                    "why": "A typo here would cut the link you'd need to fix it.",
                },
            },
            "settings": [
                {
                    "key": s.key,
                    "section": s.section,
                    "label": s.label,
                    "help": s.help,
                    "kind": s.kind,
                    "live": s.live,
                    "min": s.min,
                    "max": s.max,
                    "step": s.step,
                    "unit": s.unit,
                    "choices": list(s.choices),
                    "value": _get(saved, s.key),
                    "running": _get(current, s.key),
                }
                for s in SETTINGS
            ],
        }

    def _read_file(self) -> dict:
        if not self.path.exists():
            return {}
        data = yaml.safe_load(self.path.read_text("utf-8")) or {}
        if not isinstance(data, dict):
            raise ConfigError(f"{self.path}: top level must be a mapping")
        return data

    def _load_candidate(self, changes: dict) -> Config:
        """The config the service would load with ``changes`` written to the file."""
        doc = copy.deepcopy(self._read_file())
        for key, value in changes.items():
            _set(doc, key, value)
        tmp = self.path.with_name(self.path.name + ".check")
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(yaml.safe_dump(doc, sort_keys=False), "utf-8")
        try:
            return load_config(tmp, target=self.cfg.target.name, env={})
        finally:
            tmp.unlink(missing_ok=True)

    def save(self, values: dict) -> dict:
        if not isinstance(values, dict) or not values:
            raise ValueError("nothing to save")
        clean = {}
        for key, value in values.items():
            setting = BY_KEY.get(key)
            if setting is None:
                raise ValueError(f"{key} cannot be changed here")
            clean[key] = setting.check(value)
        try:
            new_cfg = self._load_candidate(clean)
        except ConfigError as exc:
            raise ValueError(str(exc)) from exc
        doc = self._read_file()
        for key, value in clean.items():
            _set(doc, key, value)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            backup = self.path.with_name(self.path.name + ".bak")
            backup.write_text(self.path.read_text("utf-8"), "utf-8")
        tmp = self.path.with_name(self.path.name + ".tmp")
        header = (
            "# Local overrides for quad_controller. The dashboard's Settings page edits this\n"
            "# file too. Comments are not kept; the previous version is in "
            f"{self.path.name}.bak.\n"
        )
        tmp.write_text(header + yaml.safe_dump(doc, sort_keys=False), "utf-8")
        tmp.replace(self.path)

        live = {k: v for k, v in clean.items() if BY_KEY[k].live}
        later = {k for k in clean if not BY_KEY[k].live and _get(_as_dict(self.cfg), k) != clean[k]}
        self.pending_restart |= later
        self.pending_restart -= {k for k in clean if _get(_as_dict(self.cfg), k) == clean[k]}
        if live:
            self.cfg = _merge_live(self.cfg, new_cfg, live)
            self.on_change(self.cfg, set(live))
        log_event(log, logging.INFO, "settings_saved", changed=sorted(clean), file=str(self.path))
        return {"saved": sorted(clean), "live": sorted(live), "restart": sorted(later)}

    def restart(self, armed: bool) -> None:
        if not (under_systemd() and self.request_stop):
            raise PermissionError("not running as the systemd service; restart it yourself")
        if armed:
            raise PermissionError("the quad is armed; disarm before restarting the service")
        log_event(log, logging.WARNING, "restart_requested", pending=sorted(self.pending_restart))
        self.restart_requested = True
        self.request_stop()


def _merge_live(running: Config, new: Config, keys: dict) -> Config:
    """The running config with only the live settings taken from ``new``."""
    from dataclasses import replace

    out = running
    for key in keys:
        section, name = key.split(".", 1)
        part = replace(getattr(out, section), **{name: getattr(getattr(new, section), name)})
        out = replace(out, **{section: part})
    return out
