"""Phase 2 web dashboard: live telemetry and the camera in the browser.

The dashboard runs inside the ``quadctl run`` service, because that process
owns the Pixhawk link (a serial port has one owner). Watching needs no login.
Commands need the dashboard password (see quad_controller.auth) and are only
allowed where quad_controller.control.command_policy says so: the simulator,
never the real aircraft until Phase 5.

    GET  /                  the dashboard page
    GET  /api/state         one telemetry snapshot (JSON)
    WS   /ws                telemetry at ``web.rate_hz``; answers {"ping": x} with {"pong": x}
    *    /camera/...        proxied to the camera service (python -m quad_controller.camera)
    GET  /healthz           "ok"
    GET  /api/session       signed in? password set? are commands allowed here?
    POST /api/login         {"password": ...} -> session cookie
    POST /api/logout
    POST /api/command       {"action": "arm|disarm|takeoff|land|rtl|mode", "mode", "alt_m"}
    GET  /motors            the motor setup wizard (Phase 4)
    GET  /api/motors        frame, motor layout, outputs, safety checks
    POST /api/motors        {"action": "ack|spin|stop|swap|set_spin|undo|profile|esc_*", ...}
                            (stop needs no sign-in, so it always works)
    GET  /settings          the settings page
    GET  /api/settings      editable settings, their saved and running values
    POST /api/settings      {"action": "save", "values": {...}} or {"action": "restart"}
    GET  /wiring            the wiring guide (one Pixhawk connection per step)
    GET  /api/wiring        live verdict per wiring step
    POST /api/wiring        {"action": "tune|reset"} (tune plays a buzzer test; needs sign-in)
    GET  /buzzer            the buzzer tune editor and event list (Phase 5b)
    GET  /api/buzzer        tunes (with their MML), event bindings, switches
    POST /api/buzzer        {"action": "play|stop|save|delete|bind|options", ...} (needs sign-in)

POSTs to /api/ need the header ``X-QC-Request: 1``, which a page on another
site cannot send without a CORS preflight that we never allow, and the
session cookie is SameSite=Strict.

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


def dashboard_page(name: str = "dashboard.html") -> str:
    return resources.files("quad_controller").joinpath(f"static/{name}").read_text("utf-8")


def create_app(
    link,
    *,
    info: dict[str, Any] | None = None,
    rate_hz: float = 10.0,
    camera_url: str | None = "http://127.0.0.1:8001",
    camera_transport: httpx.AsyncBaseTransport | None = None,
    controller=None,
    auth=None,
    motors=None,
    settings=None,
    wiring=None,
    buzzer=None,
) -> Starlette:
    read_only = controller is None or not controller.allowed
    info = {"version": __version__, "read_only": read_only, **(info or {})}
    period = 1.0 / max(0.5, min(rate_hz, 30.0))
    page = dashboard_page()
    motors_page = dashboard_page("motors.html")
    settings_page = dashboard_page("settings.html")
    wiring_page = dashboard_page("wiring.html")
    buzzer_page = dashboard_page("buzzer.html")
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

    def session_token(request: Request) -> str | None:
        return request.cookies.get(COOKIE)

    def signed_in(request: Request) -> bool:
        return auth is not None and auth.valid(session_token(request))

    def same_site_post(request: Request) -> bool:
        if request.headers.get("x-qc-request") != "1":
            return False
        origin = request.headers.get("origin")
        return not origin or origin.split("://", 1)[-1] == request.headers.get("host")

    async def read_json(request: Request, limit: int = 4096) -> dict:
        body = await request.body()
        if len(body) > limit:
            raise ValueError("body too large")
        doc = json.loads(body or b"{}")
        if not isinstance(doc, dict):
            raise ValueError("body must be an object")
        return doc

    async def session(request: Request) -> Response:
        doc = {
            "signed_in": signed_in(request),
            "password_set": auth is not None and auth.password_set(),
            "login_enabled": auth is not None,
            "control": controller.policy()
            if controller
            else {"allowed": False, "reason": "commands are off"},
        }
        return JSONResponse(doc, headers=_NO_STORE)

    async def login(request: Request) -> Response:
        if auth is None:
            return _err(404, "login is turned off")
        if not same_site_post(request):
            return _err(403, "missing X-QC-Request header or cross-site request")
        try:
            doc = await read_json(request)
        except ValueError as exc:
            return _err(400, str(exc))
        password = doc.get("password")
        if not isinstance(password, str) or not password:
            return _err(400, "password missing")
        if not auth.password_set():
            return _err(409, "no password set yet. On the Pi run: quadctl set-password")
        try:
            token = auth.login(password)
        except PermissionError as exc:
            return _err(429, str(exc))
        if token is None:
            log.warning("dashboard login failed from %s", _client(request))
            return _err(401, "wrong password")
        log.info("dashboard login from %s", _client(request))
        resp = JSONResponse({"signed_in": True}, headers=_NO_STORE)
        resp.set_cookie(
            COOKIE,
            token,
            max_age=int(auth.session_s),
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
            path="/",
        )
        return resp

    async def logout(request: Request) -> Response:
        if not same_site_post(request):
            return _err(403, "missing X-QC-Request header or cross-site request")
        if auth is not None:
            auth.logout(session_token(request))
        resp = JSONResponse({"signed_in": False}, headers=_NO_STORE)
        resp.delete_cookie(COOKIE, path="/")
        return resp

    async def command(request: Request) -> Response:
        if controller is None:
            return _err(404, "commands are off")
        if not same_site_post(request):
            return _err(403, "missing X-QC-Request header or cross-site request")
        if not signed_in(request):
            return _err(401, "sign in first")
        try:
            doc = await read_json(request)
            outcome = await controller.run(
                str(doc.get("action", "")), mode=doc.get("mode"), alt_m=doc.get("alt_m")
            )
        except PermissionError as exc:
            return _err(403, str(exc))
        except ValueError as exc:
            return _err(400, str(exc))
        return JSONResponse(outcome.as_dict(), headers=_NO_STORE)

    async def motors_index(_request: Request) -> Response:
        return Response(motors_page, media_type="text/html; charset=utf-8", headers=_NO_STORE)

    async def motors_info(_request: Request) -> Response:
        if motors is None:
            return JSONResponse(
                {"allowed": False, "reason": "motor setup is off", "connected": False},
                headers=_NO_STORE,
            )
        doc = await motors.describe()
        doc["checks"] = motors.checks()
        return JSONResponse(doc, headers=_NO_STORE)

    async def motors_action(request: Request) -> Response:
        if motors is None:
            return _err(404, "motor setup is off")
        if not same_site_post(request):
            return _err(403, "missing X-QC-Request header or cross-site request")
        try:
            doc = await read_json(request)
        except ValueError as exc:
            return _err(400, str(exc))
        action = str(doc.get("action", ""))
        # Stopping is always allowed, signed in or not.
        if action != "stop" and not signed_in(request):
            return _err(401, "sign in first")
        try:
            result = await motors.run(action, doc)
        except PermissionError as exc:
            return _err(403, str(exc))
        except ValueError as exc:
            return _err(400, str(exc))
        out = result.as_dict()
        out["checks"] = motors.checks()
        return JSONResponse(out, headers=_NO_STORE)

    async def settings_index(_request: Request) -> Response:
        return Response(settings_page, media_type="text/html; charset=utf-8", headers=_NO_STORE)

    async def settings_info(request: Request) -> Response:
        if settings is None:
            return _err(404, "settings are off")
        if not signed_in(request):
            return _err(401, "sign in first")
        try:
            doc = settings.describe()
        except Exception as exc:  # a broken local.yaml should still show a message
            return _err(500, f"could not read the config: {exc}")
        return JSONResponse(doc, headers=_NO_STORE)

    async def settings_action(request: Request) -> Response:
        if settings is None:
            return _err(404, "settings are off")
        if not same_site_post(request):
            return _err(403, "missing X-QC-Request header or cross-site request")
        if not signed_in(request):
            return _err(401, "sign in first")
        try:
            doc = await read_json(request)
            action = doc.get("action")
            if action == "save":
                out = settings.save(doc.get("values"))
            elif action == "restart":
                settings.restart(armed=bool(link.state.heartbeat.armed))
                out = {"restarting": True}
            else:
                raise ValueError(f"unknown action {action!r}")
        except PermissionError as exc:
            return _err(403, str(exc))
        except ValueError as exc:
            return _err(400, str(exc))
        log.info("settings %s from %s", action, _client(request))
        return JSONResponse({**out, **settings.describe()}, headers=_NO_STORE)

    async def wiring_index(_request: Request) -> Response:
        return Response(wiring_page, media_type="text/html; charset=utf-8", headers=_NO_STORE)

    async def wiring_info(_request: Request) -> Response:
        if wiring is None:
            return _err(404, "wiring guide is off")
        return JSONResponse(wiring.checks(), headers=_NO_STORE)

    async def wiring_action(request: Request) -> Response:
        if wiring is None:
            return _err(404, "wiring guide is off")
        if not same_site_post(request):
            return _err(403, "missing X-QC-Request header or cross-site request")
        if not signed_in(request):
            return _err(401, "sign in first")
        try:
            doc = await read_json(request)
            out = wiring.run(str(doc.get("action", "")))
        except ValueError as exc:
            return _err(400, str(exc))
        return JSONResponse({**out, **wiring.checks()}, headers=_NO_STORE)

    async def buzzer_index(_request: Request) -> Response:
        return Response(buzzer_page, media_type="text/html; charset=utf-8", headers=_NO_STORE)

    async def buzzer_info(request: Request) -> Response:
        if buzzer is None:
            return _err(404, "buzzer tunes are off")
        return JSONResponse(
            {**buzzer.describe(), "signed_in": signed_in(request)}, headers=_NO_STORE
        )

    async def buzzer_action(request: Request) -> Response:
        if buzzer is None:
            return _err(404, "buzzer tunes are off")
        if not same_site_post(request):
            return _err(403, "missing X-QC-Request header or cross-site request")
        if not signed_in(request):
            return _err(401, "sign in first")
        try:
            doc = await read_json(request, limit=64 * 1024)
            action = str(doc.get("action", ""))
            out = buzzer.run(action, doc)
        except ValueError as exc:
            return _err(400, str(exc))
        except OSError as exc:
            return _err(500, f"could not save the tunes file: {exc}")
        if action not in ("play", "stop"):
            log.info("buzzer %s from %s", action, _client(request))
        return JSONResponse({**out, **buzzer.describe(), "signed_in": True}, headers=_NO_STORE)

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
        Route("/api/session", session),
        Route("/api/login", login, methods=["POST"]),
        Route("/api/logout", logout, methods=["POST"]),
        Route("/api/command", command, methods=["POST"]),
        Route("/settings", settings_index),
        Route("/api/settings", settings_info),
        Route("/api/settings", settings_action, methods=["POST"]),
        Route("/motors", motors_index),
        Route("/api/motors", motors_info),
        Route("/api/motors", motors_action, methods=["POST"]),
        Route("/wiring", wiring_index),
        Route("/api/wiring", wiring_info),
        Route("/api/wiring", wiring_action, methods=["POST"]),
        Route("/buzzer", buzzer_index),
        Route("/api/buzzer", buzzer_info),
        Route("/api/buzzer", buzzer_action, methods=["POST"]),
        WebSocketRoute("/ws", ws),
        Route("/camera", camera_redirect),
        Route("/camera/{path:path}", camera_proxy, methods=["GET", "HEAD", "POST"]),
    ]
    return Starlette(routes=routes, lifespan=lifespan)


_NO_STORE = {"Cache-Control": "no-store"}
COOKIE = "qc_session"


def _err(code: int, message: str) -> Response:
    return JSONResponse({"error": message}, status_code=code, headers=_NO_STORE)


def _client(request: Request) -> str:
    # Through the tunnel, cloudflared passes the visitor's address along.
    return request.headers.get("cf-connecting-ip") or (
        request.client.host if request.client else "?"
    )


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
