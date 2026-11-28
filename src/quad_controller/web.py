"""Phase 2 web dashboard: live telemetry and the camera in the browser.

The dashboard runs inside the ``quadctl run`` service, because that process
owns the Pixhawk link (a serial port has one owner). It is read-only: there is
no route here that sends anything to the autopilot.

    GET  /                  the dashboard page
    GET  /api/state         one telemetry snapshot (JSON)
    WS   /ws                telemetry at ``web.rate_hz``; answers {"ping": x} with {"pong": x}
    *    /camera/...        proxied to the camera service (python -m quad_controller.camera)
    GET  /healthz           "ok"

The camera runs as its own process so video can never starve the MAVLink link.
Proxying it here keeps everything on one origin, which is what the Cloudflare
tunnel publishes as drone01.<domain>.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections import deque
from importlib import resources
from typing import Any

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from quad_controller import __version__
from quad_controller.watchdog import LinkEvent, LinkStatus

log = logging.getLogger("quad_controller.web")

# Headers that describe one hop, not the message, so a proxy must not pass them on.
HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
}
CAMERA_BODY_LIMIT = 64 * 1024


class LinkHistory:
    """Recent link status changes, so the page can show how often the link dips."""

    def __init__(self, watchdog, keep: int = 50) -> None:
        self.events: deque[tuple[float, LinkEvent]] = deque(maxlen=keep)
        watchdog.subscribe(self._on_event)

    def _on_event(self, event: LinkEvent) -> None:
        self.events.append((time.monotonic(), event))

    def summary(self, now: float, window_s: float = 600.0) -> dict:
        recent = [(t, e) for t, e in self.events if now - t <= window_s]
        dips = [(t, e) for t, e in recent if e.status in (LinkStatus.DEGRADED, LinkStatus.LOST)]
        last = dips[-1] if dips else None
        return {
            "dips_10min": len(dips),
            "last_dip": None
            if last is None
            else {
                "ago_s": round(now - last[0], 1),
                "status": str(last[1].status),
                "reason": last[1].reason,
            },
        }


def snapshot(
    link,
    info: dict[str, Any] | None = None,
    now: float | None = None,
    history: LinkHistory | None = None,
) -> dict:
    """Everything the page shows, as plain JSON-able data."""
    now = time.monotonic() if now is None else now
    s = link.state
    rx, tx = link.watchdog.rx_age(now), link.watchdog.tx_age(now)
    return {
        "time": time.time(),
        "link": {
            "status": str(link.watchdog.status),
            "reason": link.watchdog.evaluate(now)[1],
            **(history.summary(now) if history else {}),
            "rx_age_s": None if rx is None else round(rx, 2),
            "tx_age_s": None if tx is None else round(tx, 2),
            "hb_age_s": _r(s.heartbeat.age(now)),
            "messages": link.messages_received,
            "reconnects": link.reconnects,
        },
        "derived": {
            "heading_deg": s.attitude.heading_deg,
            "gps_fix": s.gps.fix_name,
            "ekf_attitude_ok": s.ekf.attitude_ok,
            "ekf_position_ok": s.ekf.position_ok,
            "stale": {
                name: getattr(s, name).is_stale(now)
                for name in ("heartbeat", "attitude", "position", "gps", "battery", "hud", "ekf")
            },
        },
        "state": s.to_dict(now),
        "info": info or {},
    }


def _r(v: float | None) -> float | None:
    return None if v is None else round(v, 2)


def dashboard_page() -> str:
    return resources.files("quad_controller").joinpath("static/dashboard.html").read_text("utf-8")


def create_app(
    link,
    *,
    info: dict[str, Any] | None = None,
    rate_hz: float = 10.0,
    camera_url: str | None = "http://127.0.0.1:8001",
    camera_transport: httpx.AsyncBaseTransport | None = None,
) -> Starlette:
    info = {"version": __version__, "read_only": True, **(info or {})}
    period = 1.0 / max(0.5, min(rate_hz, 30.0))
    page = dashboard_page()
    history = LinkHistory(link.watchdog)
    camera: dict[str, httpx.AsyncClient] = {}

    async def index(_request: Request) -> Response:
        return Response(page, media_type="text/html; charset=utf-8", headers=_NO_STORE)

    async def state(_request: Request) -> Response:
        return JSONResponse(snapshot(link, info, history=history), headers=_NO_STORE)

    async def healthz(_request: Request) -> Response:
        return PlainTextResponse("ok\n")

    async def ws(socket: WebSocket) -> None:
        await socket.accept()
        receiver = asyncio.create_task(_answer_pings(socket))
        try:
            while not receiver.done():
                # One send at a time: a slow browser gets fewer frames, never a queue.
                await socket.send_text(json.dumps(snapshot(link, info, history=history)))
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(receiver), period)
        except (WebSocketDisconnect, RuntimeError, OSError):
            pass
        finally:
            receiver.cancel()
            with contextlib.suppress(BaseException):
                await receiver

    async def camera_proxy(request: Request) -> Response:
        if not camera_url:
            return PlainTextResponse("camera is turned off in the config\n", status_code=404)
        client = camera.get("client")
        if client is None:
            client = camera["client"] = httpx.AsyncClient(
                base_url=camera_url.rstrip("/"),
                transport=camera_transport,
                timeout=httpx.Timeout(15.0, connect=2.0),
            )
        body = await request.body()
        if len(body) > CAMERA_BODY_LIMIT:
            return PlainTextResponse("body too large\n", status_code=413)
        url = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP_HEADERS}
        try:
            upstream = await client.send(
                client.build_request(request.method, url, headers=headers, content=body or None),
                stream=True,
            )
        except httpx.HTTPError as exc:
            log.debug("camera proxy: %s", exc)
            return JSONResponse(
                {"error": "camera service is not running", "detail": str(exc)},
                status_code=503,
                headers=_NO_STORE,
            )
        out_headers = {k: v for k, v in upstream.headers.items() if k.lower() not in HOP_HEADERS}

        async def relay():
            try:
                async for chunk in upstream.aiter_raw():
                    yield chunk
            except httpx.HTTPError:
                pass
            finally:
                await upstream.aclose()

        return StreamingResponse(relay(), status_code=upstream.status_code, headers=out_headers)

    async def camera_redirect(_request: Request) -> Response:
        return Response(status_code=301, headers={"Location": "/camera/"})

    async def shutdown() -> None:
        client = camera.pop("client", None)
        if client is not None:
            await client.aclose()

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        yield
        await shutdown()

    routes = [
        Route("/", index),
        Route("/api/state", state),
        Route("/healthz", healthz),
        WebSocketRoute("/ws", ws),
        Route("/camera", camera_redirect),
        Route("/camera/{path:path}", camera_proxy, methods=["GET", "HEAD", "POST"]),
    ]
    return Starlette(routes=routes, lifespan=lifespan)


_NO_STORE = {"Cache-Control": "no-store"}


async def _answer_pings(socket: WebSocket) -> None:
    """Echo {"ping": x} as {"pong": x} so the page can show round-trip time."""
    while True:
        text = await socket.receive_text()
        try:
            msg = json.loads(text)
        except ValueError:
            continue
        if isinstance(msg, dict) and "ping" in msg:
            await socket.send_text(json.dumps({"pong": msg["ping"]}))


class _Server(uvicorn.Server):
    """uvicorn without its own signal handling; the service owns SIGTERM/SIGINT."""

    @contextlib.contextmanager
    def capture_signals(self):
        yield

    def install_signal_handlers(self) -> None:  # older uvicorn
        pass


class WebServer:
    """Runs the dashboard in the current event loop next to the link."""

    def __init__(self, app: Starlette, host: str, port: int) -> None:
        self.host, self.port = host, port
        self.server = _Server(
            uvicorn.Config(
                app,
                host=host,
                port=port,
                log_config=None,
                access_log=False,
                lifespan="on",
                ws_ping_interval=20,
                ws_ping_timeout=20,
            )
        )
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._serve(), name="web")

    async def _serve(self) -> None:
        try:
            await self.server.serve()
        except SystemExit:  # uvicorn exits when it cannot bind the port
            log.error(
                "dashboard could not start on %s:%d (port in use?); telemetry link keeps running",
                self.host,
                self.port,
            )

    @property
    def started(self) -> bool:
        return self.server.started

    async def stop(self) -> None:
        if self._task is None:
            return
        self.server.should_exit = True
        try:
            await asyncio.wait_for(self._task, 5)
        except TimeoutError:
            self.server.force_exit = True
            self._task.cancel()
            with contextlib.suppress(BaseException):
                await self._task
