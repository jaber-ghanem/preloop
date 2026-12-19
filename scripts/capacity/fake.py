"""Deterministic, local-only OpenAI and MCP substitutes for capacity tests."""

from __future__ import annotations

import asyncio
import json
import os
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

os.environ["PRELOOP_DISABLE_TELEMETRY"] = "true"

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from fastmcp import FastMCP

mcp = FastMCP("capacity-fixture")
counts = {
    "model": 0,
    "tool": 0,
    "responses": 0,
    "embeddings": 0,
    "messages": 0,
}


def setting(name: str, default: int, maximum: int) -> int:
    """Read a bounded deterministic fixture setting."""
    return max(0, min(maximum, int(os.getenv(name, str(default)))))


@mcp.tool
async def capacity_echo(sequence: int, delay_ms: int = 100) -> dict[str, int]:
    """Echo a sequence after a bounded provider wait, with no external I/O."""
    if not 0 <= delay_ms <= 60_000:
        raise ValueError("delay_ms must be between 0 and 60000")
    counts["tool"] += 1
    await asyncio.sleep(delay_ms / 1000)
    return {"sequence": sequence}


mcp_app = mcp.http_app(path="/mcp", stateless_http=True)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    async with mcp_app.lifespan(app):
        yield


app = FastAPI(lifespan=lifespan)
app.mount("/tools", mcp_app)


@app.get("/capacity/identity")
async def identity() -> dict[str, Any]:
    return {
        "fixture": "preloop-capacity-v1",
        "requests": dict(counts),
        "error_every": setting("FAKE_ERROR_EVERY", 0, 1_000_000),
        "model_delay_ms": setting("FAKE_MODEL_DELAY_MS", 100, 60_000),
        "token_delay_ms": setting("FAKE_TOKEN_DELAY_MS", 5, 10_000),
        "output_tokens": setting("FAKE_OUTPUT_TOKENS", 16, 4096),
        "content_chars": setting("FAKE_CONTENT_CHARS", 0, 4 * 1024 * 1024),
    }


def _content_parts(tokens: int) -> list[str]:
    """Return deterministic output pieces whose total length honors overrides."""
    target = setting("FAKE_CONTENT_CHARS", 0, 4 * 1024 * 1024)
    if not target:
        return ["ok "] * tokens
    base = target // max(1, tokens)
    parts = ["x" * base for _ in range(max(0, tokens - 1))]
    parts.append("x" * max(0, target - base * max(0, tokens - 1)))
    return parts


def _content_text(tokens: int) -> str:
    return "".join(_content_parts(tokens))


@app.get("/v1/models")
async def models() -> dict[str, Any]:
    return {"object": "list", "data": [{"id": "capacity-model", "object": "model"}]}


@app.post("/v1/chat/completions")
async def completion(request: Request) -> Any:
    body = await request.json()
    counts["model"] += 1
    sequence = counts["model"]
    error_every = setting("FAKE_ERROR_EVERY", 0, 1_000_000)
    if error_every and sequence % error_every == 0:
        raise HTTPException(status_code=503, detail="Injected capacity-fixture failure")
    await asyncio.sleep(setting("FAKE_MODEL_DELAY_MS", 100, 60_000) / 1000)
    tokens = setting("FAKE_OUTPUT_TOKENS", 16, 4096)
    parts = _content_parts(tokens)
    usage = {
        "prompt_tokens": 16,
        "completion_tokens": tokens,
        "total_tokens": 16 + tokens,
    }
    base = {
        "id": f"chatcmpl-capacity-{sequence}",
        "created": int(time.time()),
        "model": body.get("model", "capacity-model"),
    }
    if not body.get("stream"):
        return {
            **base,
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "".join(parts)},
                    "finish_reason": "stop",
                }
            ],
            "usage": usage,
        }

    async def stream() -> AsyncIterator[str]:
        for index in range(tokens):
            await asyncio.sleep(setting("FAKE_TOKEN_DELAY_MS", 5, 10_000) / 1000)
            delta = {"content": parts[index]}
            if index == 0:
                delta["role"] = "assistant"
            yield (
                "data: "
                + json.dumps(
                    {
                        **base,
                        "object": "chat.completion.chunk",
                        "choices": [
                            {"index": 0, "delta": delta, "finish_reason": None}
                        ],
                    }
                )
                + "\n\n"
            )
        yield (
            "data: "
            + json.dumps(
                {
                    **base,
                    "object": "chat.completion.chunk",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                }
            )
            + "\n\n"
        )
        yield (
            "data: "
            + json.dumps(
                {
                    **base,
                    "object": "chat.completion.chunk",
                    "choices": [],
                    "usage": usage,
                }
            )
            + "\n\n"
        )
        yield "data: [DONE]\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream")


@app.post("/v1/responses")
async def responses(request: Request) -> Any:
    """Deterministic OpenAI Responses endpoint for native-passthrough baseline."""
    body = await request.json()
    counts["responses"] += 1
    sequence = counts["responses"]
    error_every = setting("FAKE_ERROR_EVERY", 0, 1_000_000)
    if error_every and sequence % error_every == 0:
        raise HTTPException(status_code=503, detail="Injected capacity-fixture failure")
    await asyncio.sleep(setting("FAKE_MODEL_DELAY_MS", 100, 60_000) / 1000)
    tokens = setting("FAKE_OUTPUT_TOKENS", 16, 4096)
    parts = _content_parts(tokens)
    model = body.get("model", "capacity-model")
    response_id = f"resp_capacity_{sequence}"
    created = int(time.time())
    usage = {
        "input_tokens": 16,
        "output_tokens": tokens,
        "total_tokens": 16 + tokens,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens_details": {"reasoning_tokens": 0},
    }
    response_obj = {
        "id": response_id,
        "object": "response",
        "created_at": created,
        "status": "completed",
        "model": model,
        "output": [
            {
                "id": f"msg_capacity_{sequence}",
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "content": [
                    {
                        "type": "output_text",
                        "text": "".join(parts),
                        "annotations": [],
                    }
                ],
            }
        ],
        "usage": usage,
    }
    if not body.get("stream"):
        return response_obj

    async def stream() -> AsyncIterator[str]:
        yield (
            "event: response.created\ndata: "
            + json.dumps(
                {
                    "type": "response.created",
                    "sequence_number": 0,
                    "response": {
                        "id": response_id,
                        "object": "response",
                        "created_at": created,
                        "status": "in_progress",
                        "model": model,
                        "output": [],
                    },
                }
            )
            + "\n\n"
        )
        for index, part in enumerate(parts):
            await asyncio.sleep(setting("FAKE_TOKEN_DELAY_MS", 5, 10_000) / 1000)
            yield (
                "event: response.output_text.delta\ndata: "
                + json.dumps(
                    {
                        "type": "response.output_text.delta",
                        "sequence_number": index + 1,
                        "item_id": f"msg_capacity_{sequence}",
                        "output_index": 0,
                        "content_index": 0,
                        "delta": part,
                    }
                )
                + "\n\n"
            )
        yield (
            "event: response.completed\ndata: "
            + json.dumps(
                {
                    "type": "response.completed",
                    "sequence_number": len(parts) + 1,
                    "response": response_obj,
                }
            )
            + "\n\n"
        )

    return StreamingResponse(stream(), media_type="text/event-stream")


@app.post("/v1/embeddings")
async def embeddings(request: Request) -> Any:
    """Deterministic OpenAI embeddings endpoint."""
    body = await request.json()
    counts["embeddings"] += 1
    sequence = counts["embeddings"]
    error_every = setting("FAKE_ERROR_EVERY", 0, 1_000_000)
    if error_every and sequence % error_every == 0:
        raise HTTPException(status_code=503, detail="Injected capacity-fixture failure")
    await asyncio.sleep(setting("FAKE_MODEL_DELAY_MS", 100, 60_000) / 1000)
    raw_input = body.get("input")
    items = raw_input if isinstance(raw_input, list) else [raw_input or ""]
    prompt_tokens = max(1, sum(max(1, len(str(item)) // 4) for item in items))
    data = [
        {
            "object": "embedding",
            "index": index,
            "embedding": [0.5, -0.5, 0.25, -0.25],
        }
        for index, _ in enumerate(items)
    ]
    return {
        "object": "list",
        "data": data,
        "model": body.get("model", "capacity-model"),
        "usage": {
            "prompt_tokens": prompt_tokens,
            "total_tokens": prompt_tokens,
        },
    }


@app.post("/v1/messages")
async def anthropic_messages(request: Request) -> Any:
    """Deterministic Anthropic Messages endpoint for API-key Anthropic models."""
    body = await request.json()
    counts["messages"] += 1
    sequence = counts["messages"]
    error_every = setting("FAKE_ERROR_EVERY", 0, 1_000_000)
    if error_every and sequence % error_every == 0:
        raise HTTPException(status_code=503, detail="Injected capacity-fixture failure")
    await asyncio.sleep(setting("FAKE_MODEL_DELAY_MS", 100, 60_000) / 1000)
    tokens = setting("FAKE_OUTPUT_TOKENS", 16, 4096)
    parts = _content_parts(tokens)
    model = body.get("model", "claude-capacity")
    message_id = f"msg_capacity_{sequence}"
    usage = {"input_tokens": 16, "output_tokens": tokens}
    message = {
        "id": message_id,
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": "".join(parts)}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": usage,
    }
    if not body.get("stream"):
        return message

    def frame(event: str, payload: dict[str, Any]) -> str:
        return f"event: {event}\ndata: {json.dumps(payload)}\n\n"

    async def stream() -> AsyncIterator[str]:
        yield frame(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    **message,
                    "content": [],
                    "stop_reason": None,
                    "usage": {"input_tokens": 16, "output_tokens": 0},
                },
            },
        )
        yield frame(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
        )
        for part in parts:
            await asyncio.sleep(setting("FAKE_TOKEN_DELAY_MS", 5, 10_000) / 1000)
            yield frame(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": part},
                },
            )
        yield frame(
            "content_block_stop",
            {"type": "content_block_stop", "index": 0},
        )
        yield frame(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": tokens},
            },
        )
        yield frame("message_stop", {"type": "message_stop"})

    return StreamingResponse(stream(), media_type="text/event-stream")


@app.post("/v1/messages/count_tokens")
async def anthropic_count_tokens(request: Request) -> Any:
    """Deterministic Anthropic token-count endpoint."""
    await request.json()
    return {"input_tokens": 16}
