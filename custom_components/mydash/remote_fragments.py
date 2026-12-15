"""Bound tunnel frames independently of application message size."""
import base64
import json
from time import monotonic
from uuid import uuid4

from .remote_limits import FRAGMENT_BYTES, FRAGMENT_THRESHOLD_BYTES, HA_TO_BROWSER, TIMEOUT

REASSEMBLY_BYTES = HA_TO_BROWSER["maxMessageBytes"]


def fragment_frames(frame):
    raw = frame.get('data')
    if frame['type'] == 'ws_message' and isinstance(raw, memoryview):
        yield from binary_frames(frame, raw)
        return
    text = json.dumps(frame, ensure_ascii=False, separators=(',', ':'))
    if len(text.encode()) <= FRAGMENT_THRESHOLD_BYTES:
        yield frame
        return
    encoding = 'json'
    payload = text.encode()
    if frame['type'] == 'ws_message' and isinstance(frame.get('data'), str):
        encoding, payload = 'text', frame['data'].encode()
    if frame['type'] == 'ws_message' and isinstance(frame.get('data_b64'), str):
        encoding, payload = 'binary', base64.b64decode(frame['data_b64'], validate=True)
    if frame['type'] in ('http_request_body', 'http_response_body'):
        encoding, payload = 'chunk', base64.b64decode(frame['chunk_b64'], validate=True)
    yield from payload_fragments(frame, memoryview(payload), encoding)


def binary_frames(frame, payload):
    if len(payload) <= FRAGMENT_BYTES:
        yield {'type': frame['type'], 'id': frame['id'], 'data_b64': base64.b64encode(payload).decode('ascii')}
        return
    yield from payload_fragments(frame, payload, 'binary')


def payload_fragments(frame, payload, encoding):
    if len(payload) > REASSEMBLY_BYTES:
        raise ValueError('Message too large')
    fragment_id = str(uuid4())
    for index, offset in enumerate(range(0, len(payload), FRAGMENT_BYTES)):
        yield {'type': frame['type'], 'id': frame['id'], 'fragment_id': fragment_id, 'index': index,
               'final': offset + FRAGMENT_BYTES >= len(payload), 'encoding': encoding,
               'chunk_b64': base64.b64encode(payload[offset:offset + FRAGMENT_BYTES]).decode()}


class FragmentAssembler:
    def __init__(self):
        self.clear()

    def clear(self):
        self.parts = []
        self.size = 0
        self.identity = None
        self.started = monotonic()

    def receive(self, frame, maximum=REASSEMBLY_BYTES):
        if 'fragment_id' not in frame:
            return frame
        identity = (frame.get('id'), frame.get('type'), frame.get('fragment_id'), frame.get('encoding'))
        if not isinstance(frame.get('fragment_id'), str) or len(frame['fragment_id']) > 128 or type(frame.get('final')) is not bool:
            raise ValueError('Invalid fragment')
        if frame.get('encoding') not in ('text', 'binary', 'chunk', 'json'):
            raise ValueError('Invalid encoding')
        if type(frame.get('index')) is not int or frame['index'] != len(self.parts) or self.parts and identity != self.identity:
            raise ValueError('Fragment sequence mismatch')
        if self.parts and monotonic() - self.started > TIMEOUT:
            raise ValueError('Fragment deadline')
        chunk = frame.get('chunk_b64')
        if not isinstance(chunk, str) or len(chunk) > ((FRAGMENT_BYTES + 2) // 3) * 4:
            raise ValueError('Invalid fragment bytes')
        payload = base64.b64decode(chunk, validate=True)
        if not payload or len(payload) > FRAGMENT_BYTES or self.size + len(payload) > maximum:
            raise ValueError('Message too large')
        if not self.parts:
            self.started = monotonic()
        self.identity = identity
        self.parts.append(payload)
        self.size += len(payload)
        if not frame['final']:
            return None
        data = b''.join(self.parts)
        self.clear()
        if frame['encoding'] == 'binary' and frame['type'] == 'ws_message':
            return {'type': frame['type'], 'id': frame['id'], 'data_b64': base64.b64encode(data).decode()}
        if frame['encoding'] == 'chunk' and frame['type'] in ('http_request_body', 'http_response_body'):
            return {'type': frame['type'], 'id': frame['id'], 'chunk_b64': base64.b64encode(data).decode()}
        if frame['encoding'] == 'text' and frame['type'] == 'ws_message':
            return {'type': frame['type'], 'id': frame['id'], 'data': data.decode()}
        if frame['encoding'] != 'json':
            raise ValueError('Invalid payload encoding')
        result = json.loads(data)
        if not isinstance(result, dict) or result.get('id') != frame['id'] or result.get('type') != frame['type'] or 'fragment_id' in result:
            raise ValueError('Invalid payload identity')
        return result
