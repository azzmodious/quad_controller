"""Read and write autopilot parameters (PARAM_REQUEST_READ / PARAM_SET / PARAM_VALUE).

ArduPilot answers both a read and a write with PARAM_VALUE, and a write is
saved to the Pixhawk's storage straight away. Values are floats on the wire;
integer parameters come back as exact whole numbers.
"""

from __future__ import annotations

import asyncio
import logging

from quad_controller.logging_setup import log_event
from quad_controller.mavlink import mavlink

log = logging.getLogger(__name__)


class ParamError(RuntimeError):
    """The autopilot did not answer, or did not take the new value."""


def _name(raw) -> str:
    if isinstance(raw, bytes):
        raw = raw.decode("ascii", "replace")
    return raw.split("\0", 1)[0].strip()


class ParamClient:
    def __init__(self, link) -> None:
        self.link = link
        self.values: dict[str, float] = {}
        self.types: dict[str, int] = {}
        self._waiters: dict[str, list[asyncio.Future]] = {}
        link.subscribe(self._on_message)

    def _on_message(self, msg) -> None:
        if msg.get_type() != "PARAM_VALUE":
            return
        name = _name(msg.param_id)
        self.values[name] = float(msg.param_value)
        self.types[name] = int(msg.param_type)
        for fut in self._waiters.pop(name, []):
            if not fut.done():
                fut.set_result(float(msg.param_value))

    async def _wait(self, name: str, send, timeout_s: float, retries: int, accept=None):
        loop = asyncio.get_running_loop()
        for _ in range(retries + 1):
            fut = loop.create_future()
            self._waiters.setdefault(name, []).append(fut)
            send()
            try:
                value = await asyncio.wait_for(fut, timeout_s)
            except TimeoutError:
                continue
            if accept is None or accept(value):
                return value
        return None

    async def get(self, name: str, *, timeout_s: float = 1.0, retries: int = 2) -> float | None:
        """The parameter's value, or None if the autopilot does not have it or did not answer."""
        link = self.link
        pid = name.encode("ascii")
        return await self._wait(
            name,
            lambda: link.send(
                lambda m: m.param_request_read_send(
                    link.target_system, link.target_component, pid, -1
                )
            ),
            timeout_s,
            retries,
        )

    async def get_many(self, names: list[str], batch: int = 5) -> dict[str, float | None]:
        # A few at a time: old firmware on a slow link drops big bursts.
        out: dict[str, float | None] = {}
        for i in range(0, len(names), batch):
            chunk = names[i : i + batch]
            got = await asyncio.gather(*(self.get(n, timeout_s=0.6, retries=1) for n in chunk))
            out.update(zip(chunk, got, strict=True))
        return out

    async def set(
        self, name: str, value: float, *, timeout_s: float = 1.0, retries: int = 2
    ) -> float:
        """Write a parameter and return the value the autopilot reports back."""
        link = self.link
        pid = name.encode("ascii")
        ptype = self.types.get(name, mavlink.MAV_PARAM_TYPE_REAL32)
        got = await self._wait(
            name,
            lambda: link.send(
                lambda m: m.param_set_send(
                    link.target_system, link.target_component, pid, float(value), ptype
                )
            ),
            timeout_s,
            retries,
            accept=lambda v: abs(v - float(value)) < 1e-4,
        )
        log_event(log, logging.INFO, "param_set", name=name, value=value, ok=got is not None)
        if got is None:
            raise ParamError(f"the autopilot did not confirm {name} = {value:g}")
        return got
