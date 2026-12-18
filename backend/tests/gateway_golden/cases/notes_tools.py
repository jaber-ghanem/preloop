"""T0.3b slice 12: operator notes and governance tool stripping (T4.4).

Operator notes (matrix G6) are what an operator types to a running agent: a
pending ``agent_control_command`` of kind ``note``. The gateway claims the
agent's pending notes once, after the request policy and before anything is
sent upstream, and appends them to the request in the protocol's own shape.
The claim, its audit row, the session timeline entry and the search chunk
are written in the request's transaction; a store that cannot be read is
skipped and the note waits for the next turn.

Tool stripping (G5) removes tools the account's subject governance disables
for the calling API key, and rewrites a ``tool_choice`` naming one to
``auto``. Tool attribution (G7) records each tool the client sent, before
stripping, on the usage row.
"""

from __future__ import annotations

from typing import Any

from ..recorder import FixtureCase, RequestSpec, SeedSpec
from ..upstream import UpstreamReply, UpstreamScript
from ._shared import (
    ANTHROPIC_HEADERS,
    MESSAGES_PATH,
    OPENAI_HEADERS,
    RESPONSES_PATH,
    anthropic_reply,
    responses_reply,
)
from .openai import _CHAT_REPLY

_CHAT_PATH = "/openai/v1/chat/completions"
_ALIAS = "golden/openai-chat"
_CLAUDE_ALIAS = "golden/claude-api"
_CLAUDE_IDENTIFIER = "claude-sonnet-4-5"

_NOTE = {
    "note_id": "golden-note-0001",
    "body": "Please run the test suite before you open the pull request.",
    "author": "Jane Doe",
    "target": "agent:a",
}

_NOTE_OBSERVE = ["operator_notes", "realtime_events"]


def _note_seed(**overrides: Any) -> SeedSpec:
    """A managed agent ``a`` with one pending note, keyed to it."""
    base: dict[str, Any] = {
        "agents": [{"name": "a", "agent_kind": "codex"}],
        "key": {"agent": "a"},
        "notes": [_NOTE],
        "observe": list(_NOTE_OBSERVE),
    }
    base.update(overrides)
    return SeedSpec(**base)


def _chat(**extra: Any) -> dict[str, Any]:
    return {
        "model": _ALIAS,
        "messages": [{"role": "user", "content": "Say hello."}],
        **extra,
    }


def _chat_request(body: dict[str, Any]) -> RequestSpec:
    return RequestSpec(
        method="POST", path=_CHAT_PATH, headers=dict(OPENAI_HEADERS), body=body
    )


def _script(endpoint: str, body: dict[str, Any]) -> Any:
    def script(upstream: UpstreamScript) -> None:
        upstream.push(endpoint, UpstreamReply(status=200, body=body))

    return script


_TOOL_HISTORY = [
    {"role": "user", "content": "What is the weather in Paris?"},
    {
        "role": "assistant",
        "content": [
            {
                "type": "tool_use",
                "id": "toolu_golden_1",
                "name": "lookup_weather",
                "input": {"city": "Paris"},
            }
        ],
    },
    {
        "role": "user",
        "content": [
            {
                "type": "tool_result",
                "tool_use_id": "toolu_golden_1",
                "content": "Sunny, 21 C.",
            }
        ],
    },
]

_NOTE_CASES = [
    FixtureCase(
        id="gf.gov.notes.chat",
        matrix_rows=["G6"],
        description=(
            "Synthetic. A managed agent's key with one pending note: the chat "
            "request reaches the upstream with the note appended as a trailing "
            "user message, an <operator-notes> block naming the note and its "
            "author. The note is claimed in the request's transaction "
            "(delivered on channel gateway at turn 1, bound to the session), "
            "with an agent.note_delivered audit row, an agent_control_message "
            "timeline entry, an operator_note search chunk and a "
            "runtime_session_updated realtime event. The client's answer is "
            "the upstream's, unchanged."
        ),
        seed=_note_seed(),
        request=_chat_request(_chat()),
        script=_script("/chat/completions", _CHAT_REPLY),
    ),
    FixtureCase(
        id="gf.gov.notes.responses",
        matrix_rows=["G6"],
        description=(
            "Synthetic. The same note on a native Responses request: a string "
            "input becomes a list and the note is appended as a user message "
            "with one input_text part, forwarded verbatim to the upstream's "
            "/responses."
        ),
        seed=_note_seed(),
        request=RequestSpec(
            method="POST",
            path=RESPONSES_PATH,
            headers=dict(OPENAI_HEADERS),
            body={"model": _ALIAS, "input": "Say hello."},
        ),
        script=_script("/responses", responses_reply("gpt-4o-mini")),
    ),
    FixtureCase(
        id="gf.gov.notes.anthropic",
        matrix_rows=["G6"],
        description=(
            "Synthetic. The same note on an Anthropic messages request whose "
            "last user turn carries a tool_result: the note joins that turn as "
            "a text block after the tool result, because Anthropic refuses two "
            "user turns in a row."
        ),
        seed=_note_seed(
            alias=_CLAUDE_ALIAS,
            provider_name="anthropic",
            model_identifier=_CLAUDE_IDENTIFIER,
        ),
        request=RequestSpec(
            method="POST",
            path=MESSAGES_PATH,
            headers=dict(ANTHROPIC_HEADERS),
            body={
                "model": _CLAUDE_ALIAS,
                "max_tokens": 64,
                "messages": _TOOL_HISTORY,
            },
        ),
        script=_script("/messages", anthropic_reply(_CLAUDE_IDENTIFIER)),
    ),
    FixtureCase(
        id="gf.gov.notes.none",
        matrix_rows=["G6"],
        description=(
            "Synthetic. The same agent with no pending note: the upstream "
            "receives the client's messages unchanged and nothing is "
            "written for notes."
        ),
        seed=_note_seed(notes=[]),
        request=_chat_request(_chat()),
        script=_script("/chat/completions", _CHAT_REPLY),
    ),
    FixtureCase(
        id="gf.gov.notes.store_failure",
        matrix_rows=["G6"],
        description=(
            "Synthetic. The note store cannot be read when the gateway looks "
            "for notes (seed fault note_store_failure). Delivery fails open: "
            "the request goes upstream unchanged, succeeds, and the note "
            "stays pending for the next turn."
        ),
        seed=_note_seed(fault="note_store_failure"),
        request=_chat_request(_chat()),
        script=_script("/chat/completions", _CHAT_REPLY),
    ),
]


# ---------------------------------------------------------------------------
# G5, G7: tool stripping and attribution
# ---------------------------------------------------------------------------


def _tool(name: str, description: str, properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties},
        },
    }


_WEATHER = _tool(
    "lookup_weather",
    "Current weather for a city.",
    {"city": {"type": "string"}},
)
_CALENDAR = _tool(
    "list_calendar_events",
    "Upcoming events on the user's calendar between two dates.",
    {
        "start": {"type": "string", "description": "ISO date"},
        "end": {"type": "string", "description": "ISO date"},
        "limit": {"type": "integer"},
    },
)

_DISABLE_WEATHER = {"tool_enabled_overrides": {"lookup_weather": False}}


def _tools_case(
    fixture_id: str,
    rows: list[str],
    description: str,
    key: dict[str, Any],
    **extra: Any,
) -> FixtureCase:
    return FixtureCase(
        id=fixture_id,
        matrix_rows=rows,
        description=description,
        seed=SeedSpec(key=key),
        request=_chat_request(_chat(tools=[_WEATHER, _CALENDAR], **extra)),
        script=_script("/chat/completions", _CHAT_REPLY),
    )


_TOOL_CASES = [
    _tools_case(
        "gf.gov.tools.strip",
        ["G5"],
        "Synthetic. The account's governance disables lookup_weather for "
        "this API key: the upstream receives only list_calendar_events, and "
        "the usage row's context_optimization names the stripped tool.",
        _DISABLE_WEATHER,
    ),
    _tools_case(
        "gf.gov.tools.choice_sanitize",
        ["G5"],
        "Synthetic. As tools.strip, with tool_choice naming the stripped "
        "tool: the upstream receives tool_choice auto rather than a choice "
        "it would reject.",
        _DISABLE_WEATHER,
        tool_choice={"type": "function", "function": {"name": "lookup_weather"}},
    ),
    _tools_case(
        "gf.gov.tools_meta.present",
        ["G7"],
        "Synthetic. Two tools and no governance: both reach the upstream, "
        "and the usage row's tools_meta lists each with source payload, a "
        "schema token estimate (the calendar tool's larger schema costs "
        "more) and stripped false.",
        {},
    ),
    _tools_case(
        "gf.gov.tools_meta.stripped",
        ["G7", "G5"],
        "Synthetic. tools_meta is taken before stripping: with lookup_weather "
        "disabled it still lists both tools, and marks lookup_weather "
        "stripped.",
        _DISABLE_WEATHER,
    ),
]

NOTES_TOOLS_CASES = [*_NOTE_CASES, *_TOOL_CASES]
