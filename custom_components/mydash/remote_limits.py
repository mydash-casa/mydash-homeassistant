"""Read the same directional protocol limits bundled into the Worker."""
import json
from pathlib import Path

LIMITS = json.loads(Path(__file__).with_name('remote_limits.json').read_text())
FRAGMENT_BYTES = LIMITS['fragmentBytes']
FRAGMENT_THRESHOLD_BYTES = LIMITS['fragmentThresholdBytes']
MAX_ACTIVE = LIMITS['maxActive']
MAX_DISPATCHERS = LIMITS['maxDispatchers']
MAX_FRAME_BYTES = LIMITS['maxFrameBytes']
TIMEOUT = LIMITS['deadlineMs'] / 1000
UPLOAD = LIMITS['upload']
WINDOW_MESSAGES = LIMITS['windowMessages']


def direction(source):
    window_bytes = source['maxMessageBytes']
    dispatch_frames = (window_bytes + FRAGMENT_BYTES - 1) // FRAGMENT_BYTES + WINDOW_MESSAGES
    return {**source, 'windowBytes': window_bytes, 'reassemblyBytes': window_bytes,
            'totalBytes': window_bytes * source['totalWindows'], 'dispatchFrames': dispatch_frames,
            'dispatchBytes': ((window_bytes + 2) // 3) * 4 + dispatch_frames * 1024}


BROWSER_TO_HA = direction(LIMITS['browserToHa'])
HA_TO_BROWSER = direction(LIMITS['haToBrowser'])


def downstream_stall_seconds(outstanding_bytes):
    return HA_TO_BROWSER['stallMs'] / 1000 + outstanding_bytes / HA_TO_BROWSER['minimumBytesPerSecond']


# HA cannot observe browser drainage; allow the largest legal outstanding queue.
WS_CREDIT_TIMEOUT = max(TIMEOUT, downstream_stall_seconds(
    HA_TO_BROWSER['maxMessageBytes'] + FRAGMENT_THRESHOLD_BYTES) + HA_TO_BROWSER['pollMs'] / 1000)
