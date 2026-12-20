"""One outbound WebSocket from the home to the platform; directives arrive on it and answers go back on it."""
import asyncio
import json
import logging
import random
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

import aiohttp
from homeassistant.components.alexa.state_report import AlexaResponse

from .remote import MAX_FRAME, RemoteRelay
from .remote_limits import BROWSER_TO_HA, MAX_DISPATCHERS
from .uplink import PrioritizedWriter, REMOTE_SEND_TIMEOUT
from .identity import HomeIdentity, IdentityRefused, connection_headers

_LOGGER = logging.getLogger(__name__)

FIRST_RETRY_SECONDS = 1.0
LONGEST_RETRY_SECONDS = 60.0
HEARTBEAT_SECONDS = 30.0
# Allow the platform's five-second gateway barrier to settle before tolerating a missing ack.
ALEXA_READY_FALLBACK_SECONDS = 10.0

DirectiveHandler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
# Frames the platform relays from an assistant; each is answered on a "response" frame with the same id.
ASSISTANT_FRAMES = {"directive": "directive", "google_intent": "intent"}


class TokenRefused(Exception):
    """The platform no longer accepts this home's token: only signing in again helps."""


class PlatformConnection:
    """Keeps the socket open, reconnecting with backoff, until stopped or the token is refused."""

    def __init__(self, session: aiohttp.ClientSession, url: str, token: str, handle: DirectiveHandler,
                 on_token_refused: Callable[[], None], *, instance_id: str = "", identity: HomeIdentity | None = None, on_connected: Callable[[], None] | None = None, on_remote_disabled: Callable[[], Awaitable[None]] | None = None, on_remote_enable: Callable[[], Awaitable[None]] | None = None, handle_google: DirectiveHandler | None = None, on_google_refresh: Callable[[], None] | None = None) -> None:
        self.alexa_limit: int | None = None
        self._on_google_refresh = on_google_refresh or (lambda: None)
        self._session = session
        self._url = url
        self._token = token
        self._identity = identity
        self._on_connected = on_connected
        self._on_remote_disabled = on_remote_disabled
        self._on_remote_enable = on_remote_enable
        self._alexa_exposed_endpoints: list[str] | None = None
        self._alexa_endpoints: list[str] | None = None
        self._published_alexa_snapshot: dict | None = None
        self._alexa_connection_ready = False
        self._alexa_ready_timer: asyncio.TimerHandle | None = None
        self._handle = handle
        self._handle_google = handle_google
        self._on_token_refused = on_token_refused
        self._socket: aiohttp.ClientWebSocketResponse | None = None
        self._stopped = False
        self._tasks: set[asyncio.Task] = set()
        self._remote_control_tail: asyncio.Task | None = None
        self._remote_tasks: dict[str, asyncio.Task] = {}
        self._remote_frames: dict[str, deque] = {}
        self._remote_bytes: dict[str, int] = {}
        self._remote: RemoteRelay | None = None
        self._pending_explicit_remote = False
        self._pending_explicit_source = "options"
        self.remote_lock = asyncio.Lock()
        self._uplinks = {}

    async def set_alexa_endpoints(self, endpoints: list[str], exposed_endpoints: list[str] | None = None) -> None:
        current = sorted(set(endpoints))
        self._alexa_endpoints = current
        exposed = sorted(set(exposed_endpoints)) if exposed_endpoints is not None else None
        self._alexa_exposed_endpoints = exposed
        snapshot = self._alexa_snapshot()
        if self._published_alexa_snapshot == snapshot:
            return
        if self._socket is None:
            return
        socket = self._socket
        try:
            await self._send(socket, snapshot)
            if socket is not self._socket or self._stopped:
                return
            self._published_alexa_snapshot = snapshot
            self._arm_alexa_ready_timer(socket)
        except Exception as error:
            _LOGGER.debug("Alexa endpoint publication failed: %s", type(error).__name__)

    def _alexa_snapshot(self) -> dict:
        frame = {"type": "alexa_endpoints", "endpoints": self._alexa_endpoints}
        if self._alexa_exposed_endpoints is not None:
            frame["exposed_endpoints"] = self._alexa_exposed_endpoints
        return frame

    async def set_remote(self, remote: RemoteRelay | None) -> None:
        await self._replace_remote(remote, {"type": "remote_status", "enabled": remote is not None})

    async def enable_remote(self, remote: RemoteRelay | None, *, source: str = "options") -> None:
        """Publish an explicit owner action from options or the dashboard."""
        if remote is not None and not self._stopped:
            self._pending_explicit_remote = True
            self._pending_explicit_source = source
        await self._replace_remote(remote, {"type": "remote_status", "enabled": remote is not None})

    async def _replace_remote(self, remote: RemoteRelay | None, status: dict | None) -> None:
        if self._stopped and remote is not None:
            await remote.close()
            return
        previous = self._remote
        self._remote = remote
        if previous is not None:
            await previous.close()
        if self._socket is None or status is None:
            return
        try:
            await self._publish_remote_status(self._socket)
        except Exception as error:
            _LOGGER.debug("Remote status failed: %s", type(error).__name__)

    async def _publish_remote_status(self, socket) -> None:
        status = {"type": "remote_status", "enabled": self._remote is not None, "capabilities": ["remote_enable"]}
        if self._pending_explicit_remote and self._remote is not None:
            status["explicit"] = True
        if self._pending_explicit_remote and self._pending_explicit_source == "dashboard" and self._remote is not None:
            status["source"] = "dashboard"
        await self._send(socket, status)
        # A failed transport must retain the local options action for the next connection.
        self._pending_explicit_remote = False

    async def _remote_enable(self) -> None:
        if self._stopped or self._remote is not None or self._on_remote_enable is None:
            return
        await self._on_remote_enable()

    def _queue_remote_control(self, control: Callable[[], Awaitable[None]]) -> None:
        # Slow policy discovery must not hold up Alexa, but later stops must still win.
        task = asyncio.create_task(self._run_remote_control(self._remote_control_tail, control))
        self._remote_control_tail = task
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _run_remote_control(self, previous: asyncio.Task | None, control: Callable[[], Awaitable[None]]) -> None:
        if previous is not None:
            await previous
        try:
            await control()
        except Exception as error:
            _LOGGER.warning("Remote control failed: %s", type(error).__name__)

    async def _remote_disabled(self) -> None:
        async with self.remote_lock:
            # The platform already knows its stop; echoing status would create a notification loop.
            await self._replace_remote(None, None)
            if self._on_remote_disabled is not None:
                await self._on_remote_disabled()

    async def run(self) -> None:
        """Connect, serve, and reconnect after any drop; returns when stopped or the token is refused."""
        delay = FIRST_RETRY_SECONDS
        while not self._stopped:
            try:
                await self._serve_once()
                delay = FIRST_RETRY_SECONDS
            except TokenRefused:
                self._stopped = True
                self._on_token_refused()
                return
            except Exception as error:
                _LOGGER.warning("Platform connection failed: %s", type(error).__name__)
            if self._stopped:
                return
            # Jitter keeps thousands of homes from reconnecting in the same instant after a platform restart.
            await asyncio.sleep(delay * random.uniform(0.5, 1.0))
            delay = min(delay * 2, LONGEST_RETRY_SECONDS)

    async def stop(self) -> None:
        self._stopped = True
        self._cancel_alexa_ready_timer()
        await self._cancel_answers()
        await self._cancel_remote_tasks()
        async with self.remote_lock:
            await self.set_remote(None)
        if self._socket is not None:
            await self._close_uplink(self._socket)
            await self._socket.close()

    async def _cancel_answers(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.difference_update(tasks)
        self._remote_control_tail = None

    async def _cancel_remote_tasks(self):
        tasks = list(self._remote_tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._remote_tasks.clear()
        self._remote_frames.clear()
        self._remote_bytes.clear()

    async def _serve_once(self) -> None:
        if self._identity is None:
            raise TokenRefused
        try:
            headers = await connection_headers(self._session, self._url, self._token, self._identity)
            self._socket = await self._session.ws_connect(
                self._url, headers=headers, heartbeat=HEARTBEAT_SECONDS, max_msg_size=MAX_FRAME)
        except IdentityRefused as error:
            raise TokenRefused from error
        except aiohttp.WSServerHandshakeError as error:
            if error.status in (401, 403, 409):
                raise TokenRefused from error
            raise
        _LOGGER.info("Connected to MyDash Casa")
        socket = self._socket
        # Google frames are dropped while disconnected, so each connection resends the list and the states.
        self._on_google_refresh()
        try:
            self._queue_remote({"type": "publish_remote_status", "id": "status"}, socket)
            await asyncio.sleep(0)
            if self._alexa_endpoints is not None:
                snapshot = self._alexa_snapshot()
                await self._send(socket, snapshot)
                self._published_alexa_snapshot = snapshot
                self._arm_alexa_ready_timer(socket)
            # The platform's close code is read from its CLOSE frame: a send racing that close fails the transport
            # and makes socket.close_code 1006, which would turn a refusal into an ordinary reconnect.
            received_close_code = None
            while True:
                message = await socket.receive()
                if message.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                    if message.type is aiohttp.WSMsgType.CLOSE:
                        received_close_code = message.data
                    break
                if self._stopped:
                    return
                if message.type is not aiohttp.WSMsgType.TEXT:
                    continue
                try:
                    envelope = json.loads(message.data)
                except ValueError:
                    continue
                if not isinstance(envelope, dict):
                    continue
                if envelope.get("type") == "alexa_allowance":
                    self._receive_allowance(envelope)
                    continue
                if envelope.get("type") == "remote_enable":
                    self._queue_remote_control(self._remote_enable)
                    await asyncio.sleep(0)
                    continue
                if envelope.get("type") == "remote_disabled":
                    self._queue_remote_control(self._remote_disabled)
                    await asyncio.sleep(0)
                    continue
                if envelope.get("type") == "alexa_endpoints_ready":
                    self._alexa_snapshot_ready(envelope)
                    continue
                if envelope.get("type") not in ASSISTANT_FRAMES:
                    self._queue_remote(envelope, socket)
                    await asyncio.sleep(0)
                    continue
                task = asyncio.create_task(self._answer(message.data, socket))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            if received_close_code in (4000, 1008) or socket.close_code in (4000, 1008):
                raise TokenRefused
        finally:
            self._cancel_alexa_ready_timer()
            self._socket = None
            await self._cancel_answers()
            await self._cancel_remote_tasks()
            if self._remote is not None:
                await self._remote.disconnect()
            await self._close_uplink(socket)
            await socket.close()
            self._published_alexa_snapshot = None
            self._alexa_connection_ready = False

    def _receive_allowance(self, envelope) -> None:
        if "limit" not in envelope:
            return
        limit = envelope["limit"]
        if limit is None or (type(limit) is int and limit >= 0):
            self.alexa_limit = limit
            # A new plan changes which devices Google may see.
            self._on_google_refresh()

    async def send_google(self, frame: dict) -> None:
        """State reports and sync requests are advisory: without a connection Google asks again on its own."""
        socket = self._socket
        if socket is None:
            return
        try:
            await self._send(socket, frame)
        except Exception as error:
            _LOGGER.debug("Google report failed: %s", type(error).__name__)

    def _alexa_snapshot_ready(self, envelope) -> None:
        # Exposure changes have their own delta reports; only reconnect needs a full resync.
        if self._alexa_connection_ready:
            return
        # The platform acknowledges only after older gateway sends settle.
        snapshot = self._alexa_snapshot()
        if envelope.get("endpoints") != snapshot.get("endpoints"):
            return
        if envelope.get("exposed_endpoints") != snapshot.get("exposed_endpoints"):
            return
        self._notify_alexa_connected(self._socket)

    def _arm_alexa_ready_timer(self, socket) -> None:
        if self._alexa_connection_ready or self._alexa_ready_timer is not None or self._stopped:
            return
        self._alexa_ready_timer = asyncio.get_running_loop().call_later(
            ALEXA_READY_FALLBACK_SECONDS, self._notify_alexa_connected, socket)

    def _cancel_alexa_ready_timer(self) -> None:
        if self._alexa_ready_timer is None:
            return
        self._alexa_ready_timer.cancel()
        self._alexa_ready_timer = None

    def _notify_alexa_connected(self, socket) -> None:
        if socket is None or socket is not self._socket or self._stopped:
            return
        if socket.closed or self._alexa_connection_ready:
            return
        self._cancel_alexa_ready_timer()
        self._alexa_connection_ready = True
        if self._on_connected is not None:
            self._on_connected()

    def _queue_remote(self, envelope, socket):
        if self._stopped:
            return
        request_id = envelope.get("id")
        if not isinstance(request_id, str) or not 0 < len(request_id) <= 128:
            return
        queue = self._remote_frames.get(request_id)
        if queue is None:
            queue = self._open_remote_queue(request_id, socket)
        if queue is None:
            return
        size = len(json.dumps(envelope, ensure_ascii=False).encode("utf-8"))
        if len(queue) >= BROWSER_TO_HA['dispatchFrames'] or self._remote_bytes[request_id] + size > BROWSER_TO_HA['dispatchBytes']:
            queue.clear()
            envelope = {"type": "remote_overflow", "id": request_id, "websocket": str(envelope.get("type", "")).startswith("ws_")}
            size = 0
            self._remote_bytes[request_id] = 0
        queue.append((envelope, size))
        self._remote_bytes[request_id] += size

    def _open_remote_queue(self, request_id, socket):
        # Dispatchers include control work beyond the admitted remote sessions.
        if len(self._remote_tasks) >= MAX_DISPATCHERS:
            return None
        queue = deque()
        self._remote_frames[request_id] = queue
        self._remote_bytes[request_id] = 0
        self._remote_tasks[request_id] = asyncio.create_task(self._drain_remote(request_id, socket))
        return queue

    async def _drain_remote(self, request_id, socket):
        try:
            queue = self._remote_frames[request_id]
            while queue:
                envelope, size = queue.popleft()
                self._remote_bytes[request_id] -= size
                try:
                    await self._remote_frame(envelope, socket)
                except Exception as error:
                    _LOGGER.debug("Remote dispatch failed: %s", type(error).__name__)
        finally:
            self._remote_tasks.pop(request_id, None)
            self._remote_frames.pop(request_id, None)
            self._remote_bytes.pop(request_id, None)

    async def _send(self, socket, frame):
        writer = self._uplinks.setdefault(socket, PrioritizedWriter(socket, REMOTE_SEND_TIMEOUT))
        await writer.send(frame)

    async def _close_uplink(self, socket):
        writer = self._uplinks.pop(socket, None)
        if writer is not None:
            await writer.close()

    async def _remote_frame(self, envelope, socket):
        async def send(frame):
            await self._send(socket, frame)
        if envelope.get("type") == "publish_remote_status":
            async with self.remote_lock:
                await self._publish_remote_status(socket)
            return
        if envelope.get("type") == "remote_overflow":
            await self._reject_remote(envelope, send)
            return
        if self._remote is not None:
            await self._remote.receive(envelope, send)
            return
        if envelope.get("type") == "http_request":
            await send({"type": "http_response_start", "id": envelope.get("id"), "status": 503, "headers": []})
            await send({"type": "http_response_end", "id": envelope.get("id")})
        if envelope.get("type") == "ws_open":
            await send({"type": "ws_close", "id": envelope.get("id"), "code": 1013})

    async def _reject_remote(self, envelope, send):
        if self._remote is not None:
            await self._remote.receive({"type": "http_cancel", "id": envelope["id"], "code": 1013}, send)
        kind = "ws_close" if envelope["websocket"] else "http_response_error"
        await send({"type": kind, "id": envelope["id"], "code": 1013})

    async def _answer(self, text: str, socket: aiohttp.ClientWebSocketResponse | None = None) -> None:
        try:
            envelope = json.loads(text)
        except ValueError:
            return
        if not isinstance(envelope, dict) or envelope.get("type") not in ASSISTANT_FRAMES or not isinstance(envelope.get("id"), str):
            return
        message = envelope.get(ASSISTANT_FRAMES[envelope["type"]]) or {}
        handle, failed = (self._handle_google, google_error) if envelope["type"] == "google_intent" else (self._handle, internal_error)
        try:
            response = await handle(message)
        except Exception as error:
            _LOGGER.error("Directive failed: %s", type(error).__name__)
            response = failed(message)
        socket = socket or self._socket
        if socket is None:
            return
        try:
            await self._send(socket, {"type": "response", "id": envelope["id"], "response": response})
        except Exception as error:
            _LOGGER.warning("Reply failed: %s", type(error).__name__)


def as_record(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def google_error(message: Any) -> dict:
    return {"requestId": as_record(message).get("requestId"), "payload": {"errorCode": "protocolError"}}


def internal_error(message: Any) -> dict:
    directive = as_record(as_record(message).get("directive"))
    header = as_record(directive.get("header"))
    response = AlexaResponse("ErrorResponse", "Alexa",
                             {"type": "INTERNAL_ERROR", "message": "The directive could not be processed"})
    correlation = header.get("correlationToken")
    if isinstance(correlation, str):
        response.set_correlation_token(correlation)
    endpoint_id = as_record(directive.get("endpoint")).get("endpointId")
    if isinstance(endpoint_id, str):
        response.set_endpoint({"endpointId": endpoint_id})
    return response.serialize()
