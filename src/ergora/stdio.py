"""Complete UTF-8 writes for command output and subprocess frames."""

import sys
from typing import Any


def write_utf8(stream: Any, data: bytes) -> None:
    """Retry partial writes in the stream's native units, bytes or characters."""
    buffer = getattr(stream, "buffer", None)
    target = stream if buffer is None else buffer
    remaining = data.decode("utf-8") if buffer is None else memoryview(data)
    while remaining:
        written = target.write(remaining)
        if not written or written < 0 or written > len(remaining):
            raise OSError("No progress writing to stdout")
        remaining = remaining[written:]


def emit_utf8(data: bytes | str) -> None:
    """Honor the CLI's broken-pipe guard and preserve the caller's exact framing."""
    encoded = data.encode("utf-8") if isinstance(data, str) else data
    if guarded_write := getattr(sys.stdout, "write_utf8", None):
        guarded_write(encoded)
    else:
        write_utf8(sys.stdout, encoded)
