"""One writer bounds queued remote bytes and gives control traffic priority."""
import asyncio
from collections import deque

from .remote_fragments import fragment_frames
from .remote import encode_frame
from .remote_limits import LIMITS, MAX_FRAME_BYTES

REMOTE_SEND_TIMEOUT = LIMITS["writeDeadlineMs"] / 1000
REMOTE_BYTE_BUDGET = MAX_FRAME_BYTES * 2
CONTROL_TYPES = frozenset(('response', 'remote_status', 'ws_ack', 'ws_offer', 'ws_pull', 'http_pull', 'http_upload_pull',
                           'ws_close', 'http_response_end', 'http_response_error'))


class PrioritizedWriter:
    def __init__(self, socket, timeout=REMOTE_SEND_TIMEOUT):
        self.socket = socket
        self.timeout = timeout
        self.remote_bytes = 0
        self.control = deque()
        self.remote = {}
        self.condition = asyncio.Condition()
        self.task = None
        self.closed = False

    async def send(self, frame):
        for fragment in fragment_frames(frame):
            text = encode_frame(fragment)
            size = len(text.encode())
            control = frame['type'] in CONTROL_TYPES
            future = asyncio.get_running_loop().create_future()
            async with self.condition:
                await self.condition.wait_for(lambda: self.closed or control or self.remote_bytes + size <= REMOTE_BYTE_BUDGET)
                if self.closed:
                    raise ConnectionError('Uplink closed')
                entry = (text, size, future, control)
                if control:
                    self.control.append(entry)
                else:
                    self.remote.setdefault(frame.get('id', ''), deque()).append(entry)
                    self.remote_bytes += size
                if self.task is None:
                    self.task = asyncio.create_task(self._drain())
            await future

    def _next(self):
        if self.control:
            return self.control.popleft()
        key = next(iter(self.remote))
        queue = self.remote.pop(key)
        entry = queue.popleft()
        if queue:
            self.remote[key] = queue
        return entry

    async def _write(self, text, future):
        if future.cancelled():
            return
        try:
            await asyncio.wait_for(self.socket.send_str(text), self.timeout)
        except asyncio.CancelledError:
            future.cancel()
            raise
        except Exception as error:
            if not future.done():
                future.set_exception(error)
        else:
            if not future.done():
                future.set_result(None)

    async def _drain(self):
        try:
            while self.control or self.remote:
                text, size, future, control = self._next()
                try:
                    await self._write(text, future)
                finally:
                    self.remote_bytes -= 0 if control else size
                    async with self.condition:
                        self.condition.notify_all()
        finally:
            self.task = None

    async def close(self):
        async with self.condition:
            self.closed = True
            self.condition.notify_all()
        task = self.task
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        futures = [entry[2] for queue in [self.control, *self.remote.values()] for entry in queue]
        for future in futures:
            if future.done():
                continue
            future.set_exception(ConnectionError('Uplink closed'))
        self.control.clear()
        self.remote.clear()
        self.remote_bytes = 0
