"""Frame-accurate ``text/event-stream`` parsing for the golden wire corpus.

The gateway speaks three SSE dialects and the differences between them are
part of the drop-in contract: OpenAI chat and Responses send anonymous
``data:`` frames terminated by ``data: [DONE]``, Anthropic sends *named*
``event:`` frames terminated by ``message_stop`` and no ``[DONE]``, and
Gemini sends anonymous frames with no terminal marker at all.

Existing test helpers cannot express that. ``_sse_chunks`` in
``tests/endpoints/test_gateway_streaming_accuracy.py`` splits on lines, drops
``event:`` names and discards ``[DONE]``, which is fine for OpenAI chat deltas
and useless for the other two. Parsing here keeps the record boundaries, the
event names and the terminal frame, because a Rust implementation that
reorders or renames a frame has broken a client even when every payload still
decodes to the same object.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Iterable


@dataclass(frozen=True)
class SseFrame:
    """One blank-line delimited ``text/event-stream`` record.

    Attributes:
        event: The ``event:`` field, or ``None`` for an anonymous frame.
        data: The decoded ``data:`` payload. JSON objects are decoded; a
            payload that is not JSON (notably ``[DONE]``) is kept as text.
        data_is_json: Whether ``data`` was decoded from JSON. Stored
            explicitly so a JSON payload that happens to be a bare string
            still round-trips to the same bytes.
    """

    event: str | None
    data: Any
    data_is_json: bool

    def to_json(self) -> dict[str, Any]:
        """Return the fixture-file representation of this frame."""
        return {
            "event": self.event,
            "data": self.data,
            "data_is_json": self.data_is_json,
        }

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> SseFrame:
        """Rebuild a frame from its fixture-file representation."""
        return cls(
            event=payload.get("event"),
            data=payload.get("data"),
            data_is_json=bool(payload.get("data_is_json", True)),
        )

    def encode(self) -> str:
        """Re-encode this frame as it would appear on the wire."""
        text = (
            json.dumps(self.data, ensure_ascii=False)
            if self.data_is_json
            else str(self.data)
        )
        prefix = f"event: {self.event}\n" if self.event else ""
        body = "\n".join(f"data: {line}" for line in text.split("\n"))
        return f"{prefix}{body}\n\n"


def parse_sse(payload: str | bytes) -> list[SseFrame]:
    """Parse an SSE body into its frames, preserving order and event names.

    Comment lines (``:`` prefixed keepalives) and ``id:``/``retry:`` fields are
    dropped: they carry no gateway contract. A record with no ``data:`` field
    at all yields no frame, which is how a bare keepalive disappears.

    Args:
        payload: The response body, as text or UTF-8 bytes.

    Returns:
        The frames in wire order.
    """
    text = payload.decode("utf-8") if isinstance(payload, bytes) else payload
    frames: list[SseFrame] = []
    event: str | None = None
    data_lines: list[str] = []
    saw_data = False

    def flush() -> None:
        nonlocal event, data_lines, saw_data
        if saw_data:
            frames.append(_build_frame(event, "\n".join(data_lines)))
        event = None
        data_lines = []
        saw_data = False

    for raw_line in text.split("\n"):
        line = raw_line.rstrip("\r")
        if not line:
            flush()
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        value = value[1:] if value.startswith(" ") else value
        if field == "data":
            data_lines.append(value)
            saw_data = True
        elif field == "event":
            event = value
    # A stream that ends without a trailing blank line still delivered its
    # last record; uvicorn does send the blank line, but a recorded corpus
    # must not depend on that to stay lossless.
    flush()
    return frames


def _build_frame(event: str | None, text: str) -> SseFrame:
    try:
        return SseFrame(event=event, data=json.loads(text), data_is_json=True)
    except json.JSONDecodeError:
        return SseFrame(event=event, data=text, data_is_json=False)


def encode_sse(frames: Iterable[SseFrame]) -> str:
    """Re-encode frames as an SSE body."""
    return "".join(frame.encode() for frame in frames)


def frames_to_json(frames: Iterable[SseFrame]) -> list[dict[str, Any]]:
    """Return the fixture-file representation of a frame sequence."""
    return [frame.to_json() for frame in frames]


def frames_from_json(payload: Iterable[dict[str, Any]]) -> list[SseFrame]:
    """Rebuild a frame sequence from its fixture-file representation."""
    return [SseFrame.from_json(item) for item in payload]
