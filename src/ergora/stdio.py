"""Complete UTF-8 writes for command output and subprocess frames."""

import json
import sys
from typing import Any


def write_all(target: Any, remaining: str | memoryview) -> None:
    """Retry partial writes in the stream's native units, bytes or characters."""
    while remaining:
        try:
            written = target.write(remaining)
        except BlockingIOError as error:
            written = getattr(error, "characters_written", 0)
            if type(written) is not int or not 0 < written <= len(remaining):
                raise
        if type(written) is not int or not 0 < written <= len(remaining):
            raise OSError("No progress writing to stdout")
        remaining = remaining[written:]


def write_utf8(stream: Any, data: bytes) -> None:
    buffer = getattr(stream, "buffer", None)
    if buffer is None:
        write_all(stream, data.decode("utf-8"))
    else:
        write_all(buffer, memoryview(data))


def emit_utf8(data: bytes | str) -> None:
    """Honor the CLI's broken-pipe guard and preserve the caller's exact framing."""
    encoded = data.encode("utf-8") if isinstance(data, str) else data
    if guarded_write := getattr(sys.stdout, "write_utf8", None):
        guarded_write(encoded)
    else:
        write_utf8(sys.stdout, encoded)


def emit_json(payload: object) -> None:
    """Escape lone filesystem surrogates while keeping ordinary Unicode readable."""
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    emit_utf8(text.encode("utf-8", errors="backslashreplace"))
