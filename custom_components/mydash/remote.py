"""Multiplex browser requests over the existing outbound platform connection."""
import asyncio
import base64
import binascii
from dataclasses import dataclass, field
import logging
import json
import re
from time import monotonic

from .remote_fragments import FragmentAssembler, fragment_frames
from .remote_limits import BROWSER_TO_HA, HA_TO_BROWSER, MAX_ACTIVE, MAX_FRAME_BYTES, TIMEOUT, UPLOAD, WINDOW_MESSAGES, WS_CREDIT_TIMEOUT

import aiohttp
from yarl import URL

from .remote_security import PinnedResolver, RemotePolicy, UnsafeRemoteAccess, sanitize_headers

MAX_BODY = UPLOAD['maxBytes']
MAX_FRAME = MAX_FRAME_BYTES
MAX_QUEUED_BYTES = HA_TO_BROWSER['windowBytes']
MAX_QUEUED_MESSAGES = WINDOW_MESSAGES
HTTP_WINDOW_MESSAGES = UPLOAD['windowMessages']
CHUNK_SIZE = UPLOAD['chunkBytes']
HTTP_WINDOW_BYTES = HTTP_WINDOW_MESSAGES * CHUNK_SIZE
_LOGGER = logging.getLogger(__name__)


class CreditWindow:
    def __init__(self):
        self.messages = 0
        self.bytes = 0
        self.changed = asyncio.Event()

    def grant(self, messages, size, limits):
        maximum_messages, maximum_bytes = limits
        if type(messages) is not int or type(size) is not int or messages < 0 or size < 0:
            raise ValueError("Invalid remote credit")
        if self.messages + messages > maximum_messages or self.bytes + size > maximum_bytes:
            raise ValueError("Remote credit overflow")
        self.messages += messages
        self.bytes += size
        self.changed.set()

    async def take(self, size, timeout=TIMEOUT):
        while self.messages < 1 or self.bytes < size:
            self.changed.clear()
            await asyncio.wait_for(self.changed.wait(), timeout)
        self.messages -= 1
        self.bytes -= size


@dataclass
class RequestState:
    task: asyncio.Task | None = None
    credit: CreditWindow = field(default_factory=CreditWindow)
    socket: aiohttp.ClientWebSocketResponse | None = None
    started: bool = False
    writer: asyncio.Task | None = None
    outgoing: asyncio.Queue = field(default_factory=lambda: asyncio.Queue())
    upload: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=HTTP_WINDOW_MESSAGES))
    upload_credit: int = 0
    upload_bytes: int = 0
    queued_messages: int = 0
    queued_bytes: int = 0
    close_code: int = 1000
    assembling_open: bool = False
    assembler: FragmentAssembler = field(default_factory=FragmentAssembler)
    upload_started: float = field(default_factory=monotonic)
    upload_pending_messages: int = 0
    upload_pending_bytes: int = 0
    upload_credit_elapsed: float = 0
    upload_credit_updated: float = 0

    def update_upload_clock(self):
        now = monotonic()
        # Reserved credit admits reentrant replies, but unpublished grants cannot blame the browser.
        if self.has_published_upload_credit():
            self.upload_credit_elapsed += max(0, now - self.upload_credit_updated)
        self.upload_credit_updated = now

    def has_published_upload_credit(self):
        return self.upload_credit > self.upload_pending_messages and self.upload_bytes > self.upload_pending_bytes


def encode_frame(frame):
    text = json.dumps(frame, ensure_ascii=False, separators=(",", ":"))
    if len(text.encode("utf-8")) > MAX_FRAME:
        raise ValueError("Remote frame too large")
    return text


def decode_body(value, maximum=MAX_BODY):
    if not isinstance(value, str) or len(value) > ((maximum + 2) // 3) * 4:
        raise ValueError("Invalid body")
    body = base64.b64decode(value, validate=True)
    if len(body) > maximum:
        raise ValueError("Body too large")
    return body


def safe_target(base, path):
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
        raise ValueError("Invalid target")
    if "\\" in path or "#" in path or any(ord(c) < 32 or ord(c) == 127 for c in path):
        raise ValueError("Invalid target")
    return URL(base + path, encoded=True)


def close_code(code):
    return code if isinstance(code, int) and (code in (1000, 1001, 1002, 1003, 1007, 1008, 1009, 1011, 1012, 1013, 1014) or 3000 <= code <= 4999) else 1000


class RemoteRelay:
    def __init__(self, policy: RemotePolicy):
        self.policy = policy
        self.active: dict[str, RequestState] = {}
        self._tasks: set[asyncio.Task] = set()
        trace = aiohttp.TraceConfig()
        async def reject_redirect(*_):
            raise aiohttp.ClientError("WebSocket redirect refused")
        trace.on_request_redirect.append(reject_redirect)
        self._session = aiohttp.ClientSession(trace_configs=[trace],connector=aiohttp.TCPConnector(resolver=PinnedResolver(policy.source_ip), local_addr=(policy.source_ip, 0)),
                                              cookie_jar=aiohttp.DummyCookieJar(), auto_decompress=False, trust_env=False,
                                              timeout=aiohttp.ClientTimeout(total=None, sock_connect=TIMEOUT, sock_read=TIMEOUT))

    async def receive(self, frame, send):
        async def fragmented_send(value):
            for part in fragment_frames(value):
                await send(part)
        await self._receive(frame, fragmented_send)

    async def _receive(self, frame, send):
        request_id = frame.get("id")
        if not isinstance(request_id, str) or not 0 < len(request_id) <= 128:
            return
        kind = frame.get("type")
        frame = await self._reassemble(frame, send)
        if frame is None:
            return
        state = self.active.get(request_id)
        if kind in ("http_request", "ws_open") and state is not None and state.task is not None:
            return
        if kind in ("http_request", "ws_open") and state is None and len(self.active) >= MAX_ACTIVE:
            await self._failure(frame, RequestState(), send, 503)
            return
        if kind in ("http_request", "ws_open"):
            state = state or RequestState()
            self.active[request_id] = state
            state.task = self._start_task(self._serve(frame, state, send))
            return
        if state is None:
            return
        if kind in ("http_pull", "ws_pull"):
            maximum_messages = MAX_QUEUED_MESSAGES if kind == "ws_pull" else HTTP_WINDOW_MESSAGES
            maximum_bytes = MAX_QUEUED_BYTES if kind == "ws_pull" else HTTP_WINDOW_BYTES
            try:
                state.credit.grant(frame.get("messages"), frame.get("bytes"), (maximum_messages, maximum_bytes))
            except ValueError:
                self._cancel(request_id, 1002)
            return
        if kind in ("http_cancel", "ws_close"):
            self._cancel(request_id, close_code(frame.get("code")))
            return
        if kind in ("http_request_body", "http_request_end"):
            self._receive_upload(request_id, state, frame)
            return
        if kind != "ws_message" or state.socket is None:
            return
        try:
            maximum = self._receive_budget(state)
            if isinstance(frame.get("data"), str) and len(frame["data"]) > maximum:
                self._cancel(request_id, 1009)
                return
            payload = frame["data"] if isinstance(frame.get("data"), str) else decode_body(frame.get("data_b64"), maximum)
            size = len(payload.encode("utf-8")) if isinstance(payload, str) else len(payload)
            if size > maximum or state.queued_messages >= MAX_QUEUED_MESSAGES:
                self._cancel(request_id, 1009)
                return
            await state.outgoing.put((payload, size))
            state.queued_bytes += size
            state.queued_messages += 1
            if state.writer is None:
                state.writer = self._start_task(self._write_socket(request_id, state, send))
        except (ValueError, binascii.Error):
            self._cancel(request_id, 1009)

    async def _reassemble(self, frame, send):
        if frame.get("fragment_id") is None:
            return frame
        request_id = frame["id"]
        kind = frame.get("type")
        state = self.active.get(request_id)
        opening = kind in ("http_request", "ws_open")
        if state is None and (not opening or len(self.active) >= MAX_ACTIVE):
            return None
        if opening and state is not None and not state.assembling_open:
            return None
        if state is None:
            state = RequestState(assembling_open=True)
            self.active[request_id] = state
            state.task = self._start_task(self._expire_fragments(request_id, state))
        try:
            result = state.assembler.receive(frame, self._fragment_budget(state, kind))
        except (ValueError, binascii.Error) as error:
            code = 1009 if str(error) == "Message too large" else 1002
            self._cancel(request_id, code)
            await send({"type": "ws_close" if kind in ("ws_open", "ws_message") else "http_response_error", "id": request_id, "code": code})
            return None
        if result is None or not opening:
            return result
        # Header fragments consume the same absolute upload deadline as the subsequent body.
        if state.task is not None:
            state.task.cancel()
        state.task = None
        state.assembling_open = False
        return result

    def _fragment_budget(self, state, kind):
        if kind == "http_request_body" and (not state.upload_credit or state.upload.full()):
            return 0
        if kind == "http_request_body":
            return min(CHUNK_SIZE, state.upload_bytes)
        if kind == "ws_message" and state.queued_messages >= MAX_QUEUED_MESSAGES:
            return 0
        return self._receive_budget(state)

    def _receive_budget(self, state):
        reserved = sum(other.queued_bytes + other.assembler.size for other in self.active.values() if other is not state)
        return max(0, min(BROWSER_TO_HA['windowBytes'], BROWSER_TO_HA['totalBytes'] - reserved) - state.queued_bytes)

    async def _expire_fragments(self, request_id, state):
        await asyncio.sleep(TIMEOUT)
        if self.active.get(request_id) is state:
            self._cancel(request_id, 1002)

    def _release(self, request_id, state):
        if self.active.get(request_id) is state:
            self.active.pop(request_id, None)

    def _receive_upload(self, request_id, state, frame):
        if not state.upload_credit or state.upload.full():
            self._cancel(request_id, 1009)
            return
        try:
            chunk = decode_body(frame.get("chunk_b64"), CHUNK_SIZE) if frame["type"] == "http_request_body" else None
            size = len(chunk) if chunk is not None else 0
            if size > state.upload_bytes:
                raise ValueError("Upload credit exceeded")
            state.update_upload_clock()
            state.upload_credit -= 1
            state.upload_bytes -= size
            state.upload.put_nowait(chunk)
        except (ValueError, binascii.Error):
            self._cancel(request_id, 1009)

    def _start_task(self, coroutine):
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._task_completed)
        return task

    async def _write_socket(self, request_id, state, acknowledge):
        try:
            while True:
                payload, size = await state.outgoing.get()
                send = state.socket.send_str if isinstance(payload, str) else state.socket.send_bytes
                await asyncio.wait_for(send(payload), TIMEOUT)
                state.queued_bytes -= size
                state.queued_messages -= 1
                await acknowledge({"type": "ws_ack", "id": request_id})
        except Exception:
            self._cancel(request_id, 1011)

    def _task_completed(self, task):
        self._tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            _LOGGER.debug("Remote relay failed: %s", type(error).__name__)

    async def _serve(self, frame, state, send):
        request_id = frame["id"]
        try:
            target = safe_target(self.policy.base_url, frame.get("path"))
            headers = self.policy.headers(frame.get("headers", []))
            if frame["type"] == "ws_open":
                await self._websocket(frame, state, send, target, headers)
                return
            await self._http(frame, state, send, target, headers)
        except UnsafeRemoteAccess:
            await self._failure(frame, state, send, 503)
        except (ValueError, binascii.Error):
            await self._failure(frame, state, send, 400)
        except Exception:
            await self._failure(frame, state, send, 502)
        finally:
            if self.active.get(request_id) is state:
                self.active.pop(request_id, None)
            if state.writer is not None:
                state.writer.cancel()

    async def _failure(self, frame, state, send, status):
        self._release(frame["id"], state)
        if state.started:
            await send({"type": "http_response_error", "id": frame["id"]})
            return
        if frame["type"] == "ws_open":
            await send({"type": "ws_close", "id": frame["id"], "code": 1011})
            return
        await send({"type": "http_response_start", "id": frame["id"], "status": status, "headers": []})
        await send({"type": "http_response_end", "id": frame["id"]})

    async def _http(self, frame, state, send, target, headers):
        method = frame.get("method")
        if not isinstance(method, str) or not re.fullmatch(r"[A-Z]+", method) or method in ("CONNECT", "TRACE"):
            raise ValueError("Invalid method")
        if "body_b64" in frame:
            raise ValueError("Whole-body uploads are unsupported")
        body = self._upload(frame, state, send) if frame.get("has_body") else None
        request = self._session.request(method, target, headers=headers, data=body, allow_redirects=False)
        async with asyncio.timeout(max(0, TIMEOUT - (monotonic() - state.upload_started))):
            response = await request.__aenter__()
        try:
            await send({"type": "http_response_start", "id": frame["id"], "status": response.status,
                        "headers": sanitize_headers([[k.decode("ascii"), v.decode("latin-1")] for k, v in response.raw_headers])})
            state.started = True
            _LOGGER.debug("Remote HTTP %s status=%s id=%s", method, response.status, frame["id"])
            while True:
                chunk = await response.content.read(CHUNK_SIZE)
                if not chunk:
                    break
                await state.credit.take(len(chunk))
                await send({"type": "http_response_body", "id": frame["id"], "chunk_b64": base64.b64encode(chunk).decode("ascii")})
            self._release(frame["id"], state)
            await send({"type": "http_response_end", "id": frame["id"]})
        finally:
            await request.__aexit__(None, None, None)

    async def _upload(self, frame, state, send):
        total = 0
        grace = UPLOAD['graceMs'] / 1000
        minimum_rate = UPLOAD['minimumBytesPerSecond']
        await self._grant_upload({"type": "http_upload_pull", "id": frame["id"],
                                  "messages": HTTP_WINDOW_MESSAGES, "bytes": HTTP_WINDOW_BYTES}, state, send)
        while True:
            elapsed = monotonic() - state.upload_started
            state.update_upload_clock()
            # Wake even if the peer never sends another chunk; progress cannot extend the deadline.
            rate_remaining = grace + total / minimum_rate - state.upload_credit_elapsed
            remaining = TIMEOUT - elapsed
            if state.has_published_upload_credit():
                remaining = min(remaining, max(0.001, rate_remaining))
            chunk = await asyncio.wait_for(state.upload.get(), remaining)
            elapsed = monotonic() - state.upload_started
            state.update_upload_clock()
            received = total + (len(chunk) if chunk else 0)
            if elapsed >= TIMEOUT or received < (state.upload_credit_elapsed - grace) * minimum_rate:
                raise ValueError("Upload deadline or minimum rate exceeded")
            if chunk is None:
                return
            total += len(chunk)
            if total > MAX_BODY:
                raise ValueError("Upload too large")
            yield chunk
            await self._grant_upload({"type": "http_upload_pull", "id": frame["id"],
                                      "messages": 1, "bytes": len(chunk)}, state, send)

    async def _grant_upload(self, frame, state, send):
        state.update_upload_clock()
        state.upload_credit += frame['messages']
        state.upload_bytes += frame['bytes']
        state.upload_pending_messages += frame['messages']
        state.upload_pending_bytes += frame['bytes']
        try:
            await send(frame)
        finally:
            state.update_upload_clock()
            state.upload_pending_messages -= frame['messages']
            state.upload_pending_bytes -= frame['bytes']

    async def _websocket(self, frame, state, send, target, headers):
        protocols = [part.strip() for key, value in headers if key.lower() == "sec-websocket-protocol" for part in value.split(",")]
        headers = [(k, v) for k, v in headers if k.lower() != "sec-websocket-protocol"]
        socket = await self._session.ws_connect(target, headers=headers, protocols=protocols, max_msg_size=HA_TO_BROWSER['maxMessageBytes'], autoclose=True)
        state.socket = socket
        try:
            await send({"type": "ws_opened", "id": frame["id"], "protocol": socket.protocol})
            async for message in socket:
                payload = self._socket_payload(message)
                if payload is None:
                    continue
                data, size = payload
                if size > MAX_QUEUED_BYTES:
                    raise ValueError("Remote frame too large")
                await send({"type": "ws_offer", "id": frame["id"], "bytes": size})
                await state.credit.take(size, WS_CREDIT_TIMEOUT)
                await send({"type": "ws_message", "id": frame["id"], **data})
            state.close_code = close_code(socket.close_code)
        finally:
            try:
                await asyncio.wait_for(socket.close(code=state.close_code), 5)
            finally:
                self._release(frame["id"], state)
                await send({"type": "ws_close", "id": frame["id"], "code": state.close_code})

    def _socket_payload(self, message):
        if message.type == aiohttp.WSMsgType.TEXT:
            return {"data": message.data}, len(message.data.encode("utf-8"))
        if message.type == aiohttp.WSMsgType.BINARY:
            return {"data": memoryview(message.data)}, len(message.data)
        return None

    def _cancel(self, request_id, code=1000):
        state = self.active.pop(request_id, None)
        if state is None:
            return
        state.close_code = code
        if state.writer is not None:
            state.writer.cancel()
        if state.task is not None:
            state.task.cancel()

    async def disconnect(self):
        for request_id in list(self.active):
            self._cancel(request_id)
        await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def close(self):
        await self.disconnect()
        await self._session.close()
