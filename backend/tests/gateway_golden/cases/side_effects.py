"""The ninth recorded slice: what a request leaves behind (matrix S4-S8, S10).

None of this reaches the client. After the usage row, the gateway writes an
audit row, exports an OTLP span, appends activity and tool evidence,
publishes realtime events, queues a search document, indexes session chunks
and, on a session's first and every tenth successful call, asks the account's
default model for a session summary. ``_record_gateway_request`` swallows
every exception on the way, so a Rust gateway that drops one of these returns
the same bytes and leaves only a missing row behind. These cases pin each
one.

Writers are read back from the database where they commit inside the request
(audit, activity, execution logs, session chunks, the summary). Where they
hand off to something the suite does not run, they are captured at the
hand-off: realtime events at the NATS publisher's ``submit`` (no broker runs,
so it would drop them), the search document at the index queue's
``submit``, spans at an in-memory OTLP exporter.
"""

from __future__ import annotations

import json
from typing import Any

from ..recorder import FixtureCase, RequestSpec, SeedSpec
from ..upstream import UpstreamReply, UpstreamScript
from .openai import _CHAT_REPLY, _JSON_HEADERS, _TOOL_REPLY, _WEATHER_TOOL

_CHAT_PATH = "/openai/v1/chat/completions"
_ALIAS = "golden/openai-chat"
_SESSION_HEADER = "x-preloop-session-id"

#: $1 per thousand tokens either way: 11 + 9 tokens cost $0.02.
_PRICED_SEED: dict[str, Any] = {
    "extra_meta": {"pricing": {"input_price_per_1k": 1, "output_price_per_1k": 1}},
    "public_endpoint": True,
}

_RUNNING_FLOW = {"status": "RUNNING", "model": _ALIAS}
_FLOW_KEY = {"flow_principal": True}

#: The summary call's reply: a short session synopsis.
_SUMMARY_REPLY: dict[str, Any] = {
    **_CHAT_REPLY,
    "id": "chatcmpl-golden-summary",
    "choices": [
        {
            "index": 0,
            "message": {
                "role": "assistant",
                "content": "The user greeted the assistant, which replied.",
            },
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 40, "completion_tokens": 10, "total_tokens": 50},
}


def _chat(
    content: str = "Say hello.",
    *,
    session: str | None = None,
    **extra: Any,
) -> RequestSpec:
    headers = dict(_JSON_HEADERS)
    if session:
        headers[_SESSION_HEADER] = session
    body: dict[str, Any] = {
        "model": _ALIAS,
        "messages": [{"role": "user", "content": content}],
        **extra,
    }
    return RequestSpec(method="POST", path=_CHAT_PATH, headers=headers, body=body)


def _replies(*replies: UpstreamReply) -> Any:
    """Script the chat endpoint: the request first, then the summary call."""

    def script(upstream: UpstreamScript) -> None:
        upstream.push("/chat/completions", *replies)

    return script


def _ok(body: dict[str, Any] | None = None) -> UpstreamReply:
    return UpstreamReply(status=200, body=body or _CHAT_REPLY)


def _failure(status: int, message: str) -> UpstreamReply:
    return UpstreamReply(
        status=status, body={"error": {"message": message, "type": "server_error"}}
    )


def _summary_saying(content: str, finish_reason: str = "stop") -> UpstreamReply:
    reply: dict[str, Any] = json.loads(json.dumps(_SUMMARY_REPLY))
    reply["choices"][0]["message"]["content"] = content
    reply["choices"][0]["finish_reason"] = finish_reason
    return _ok(reply)


#: The session-bound request every summary and indexing case sends.
_SESSION_CHAT = _chat(session="golden-side-session")

_TOOL_REQUEST = _chat(
    "What is the weather in Lisbon?", tools=[_WEATHER_TOOL], tool_choice="auto"
)


_AUDIT_CASES = [
    FixtureCase(
        id="gf.side.audit.success",
        matrix_rows=["S5"],
        description=(
            "Synthetic. A priced call's `model_gateway_request` audit row: "
            "resource_id is the requested model, status `success`, and the "
            "details carry endpoint, attribution, tokens and cost. Keys whose "
            "value is None are left out, not written as null."
        ),
        seed=SeedSpec(**_PRICED_SEED, observe=["gateway_audit"]),
        request=_chat(),
        script=_replies(_ok()),
    ),
    FixtureCase(
        id="gf.side.audit.budget_denied",
        matrix_rows=["S5"],
        description=(
            "Synthetic. The key's governance allows only another model, so "
            "the request is refused with a 403 `model_not_allowed`. That "
            "refusal is recorded, and the audit row's outcome is "
            "`budget_denied`, the vocabulary audit uses for every governance "
            "refusal. The account-limit enforcer's 429 writes no usage row "
            "(gf.gov.budget.account) and so no audit row either."
        ),
        seed=SeedSpec(
            key={"allowed_models": ["golden/other-model"]},
            observe=["gateway_audit"],
        ),
        request=_chat(),
    ),
    FixtureCase(
        id="gf.side.audit.failure",
        matrix_rows=["S5"],
        description=(
            "Synthetic. The upstream answers 500 on all three attempts. The "
            "exhausted call is one usage row and so one audit row: outcome "
            "`failed`, error_type `upstream_error`, the upstream message in "
            "error_detail, status 502."
        ),
        seed=SeedSpec(observe=["gateway_audit"]),
        request=_chat(),
        script=_replies(_failure(500, "upstream exploded")),
    ),
]

_ACTIVITY_CASES = [
    FixtureCase(
        id="gf.side.activity.session_activity",
        matrix_rows=["S7"],
        description=(
            "Synthetic. A call in a runtime session and no flow execution "
            "logs one `model_gateway_call` activity row on the session, with "
            "the slimmed call payload as its metadata. The summary call that "
            "follows is internal and logs none."
        ),
        seed=SeedSpec(observe=["session_activity"]),
        request=_SESSION_CHAT,
        script=_replies(_ok(), _ok(_SUMMARY_REPLY)),
    ),
    FixtureCase(
        id="gf.side.activity.flow_log",
        matrix_rows=["S7"],
        description=(
            "Synthetic. A flow-execution call appends a `model_gateway_call` "
            "row to the execution's log, with the slimmed payload and its "
            "`body_compaction` marker, and logs no session activity. Every "
            "execution call also stores tool evidence, empty here. The "
            "execution's runtime session gets its first summary too."
        ),
        seed=SeedSpec(
            flow_execution=dict(_RUNNING_FLOW),
            key=dict(_FLOW_KEY),
            observe=["execution_logs", "session_activity"],
        ),
        request=_chat(),
        script=_replies(_ok(), _ok(_SUMMARY_REPLY)),
    ),
    FixtureCase(
        id="gf.side.activity.tool_evidence",
        matrix_rows=["S7"],
        description=(
            "Synthetic. A flow-execution call that offers a tool and gets a "
            "tool call back also stores the execution's tool evidence: an "
            "`execution_tool_evidence` row whose observations name the call "
            "and its arguments. The stored hash is the hash of the chunks."
        ),
        seed=SeedSpec(
            flow_execution=dict(_RUNNING_FLOW),
            key=dict(_FLOW_KEY),
            observe=["execution_logs"],
        ),
        request=_TOOL_REQUEST,
        script=_replies(_ok(_TOOL_REPLY), _ok(_SUMMARY_REPLY)),
    ),
    FixtureCase(
        id="gf.side.activity.redaction",
        matrix_rows=["S7", "S8"],
        description=(
            "Synthetic. The prompt carries a GitHub-token-shaped string "
            "(`<secret:prompt_token>` in the fixture). Every store masks it: "
            "the activity payload, the queued search document and the "
            "session chunks (the last marked `redacted`). It still reaches "
            "the upstream, in the request and in the summary call's excerpt, "
            "because it is the prompt."
        ),
        seed=SeedSpec(
            prompt_secrets=["prompt_token"],
            observe=["session_activity", "index_documents", "search_chunks"],
        ),
        request=_chat(
            "Use the token <secret:prompt_token> to open the repository.",
            session="golden-side-session",
        ),
        script=_replies(_ok(), _ok(_SUMMARY_REPLY)),
    ),
]

_EVENT_CASES = [
    FixtureCase(
        id="gf.side.events.request_started",
        matrix_rows=["S6"],
        description=(
            "Synthetic. Before the upstream call, the gateway publishes a "
            "pending `model_gateway_request_started` event on the account "
            "subject, from a worker thread. The fixture also shows every "
            "event that follows it."
        ),
        seed=SeedSpec(observe=["realtime_events"]),
        request=_chat(),
        script=_replies(_ok()),
    ),
    FixtureCase(
        id="gf.side.events.completed",
        matrix_rows=["S6"],
        description=(
            "Synthetic. A session call's completion events: "
            "`model_gateway_call` on `gateway_activity`, the `audit` event "
            "and the runtime-session update. The internal summary call "
            "publishes no `model_gateway_call` of its own."
        ),
        seed=SeedSpec(observe=["realtime_events"]),
        request=_SESSION_CHAT,
        script=_replies(_ok(), _ok(_SUMMARY_REPLY)),
    ),
    FixtureCase(
        id="gf.side.events.budget_health",
        matrix_rows=["S6"],
        description=(
            "Synthetic. Every recorded call carries a budget snapshot, so "
            "`budget_health_updated` is published with every completion; "
            "this priced call under an account budget shows its cost and "
            "preflight estimate. The snapshot's account and flow limit "
            "fields are always null in core: budget policies are enforced "
            "by the separate enforcer and do not appear here."
        ),
        seed=SeedSpec(
            **_PRICED_SEED,
            budget_policies=[
                {"subject": "account", "period": "all_time", "hard_limit_usd": 10}
            ],
            observe=["realtime_events"],
        ),
        request=_chat(),
        script=_replies(_ok()),
    ),
    FixtureCase(
        id="gf.side.events.nats_flow",
        matrix_rows=["S6", "S7"],
        description=(
            "Synthetic. A flow-execution call also publishes its "
            "`model_gateway_call` on `flow-updates.<execution>`, marked "
            "`persisted: true` because the same call was appended to the "
            "execution log first."
        ),
        seed=SeedSpec(
            flow_execution=dict(_RUNNING_FLOW),
            key=dict(_FLOW_KEY),
            observe=["realtime_events"],
        ),
        request=_chat(),
        script=_replies(_ok(), _ok(_SUMMARY_REPLY)),
    ),
]

_SEARCH_CASES = [
    FixtureCase(
        id="gf.side.search.gateway_document",
        matrix_rows=["S8"],
        description=(
            "Synthetic. A successful call queues one gateway search "
            "document: bounded searchable text (header lines, then the "
            "request and response flattened) and its metadata."
        ),
        seed=SeedSpec(observe=["index_documents"]),
        request=_chat(),
        script=_replies(_ok()),
    ),
    FixtureCase(
        id="gf.side.search.session_chunks",
        matrix_rows=["S8"],
        description=(
            "Synthetic. A session call is chunked into the session search "
            "corpus inline, newest turn first, `clear` and pending "
            "embedding. The summary call is internal and is not indexed."
        ),
        seed=SeedSpec(observe=["search_chunks"]),
        request=_SESSION_CHAT,
        script=_replies(_ok(), _ok(_SUMMARY_REPLY)),
    ),
    FixtureCase(
        id="gf.side.search.capture_disabled",
        matrix_rows=["S7", "S8"],
        description=(
            "Synthetic. With content capture off "
            "(`MODEL_GATEWAY_CAPTURE_CONTENT=false`), indexing still runs. "
            "The queued document carries headers and metadata only, the "
            "chunks are `metadata_only`, and the activity payload's content "
            "is redacted."
        ),
        seed=SeedSpec(
            settings={"model_gateway_capture_content": False},
            observe=["index_documents", "search_chunks", "session_activity"],
        ),
        request=_SESSION_CHAT,
        script=_replies(_ok(), _ok(_SUMMARY_REPLY)),
    ),
]

_SUMMARY_CASES = [
    FixtureCase(
        id="gf.side.summary.generated",
        matrix_rows=["S4"],
        description=(
            "Synthetic. A session's first successful call refreshes its "
            "summary inline, before the response returns. The second "
            "upstream request is the summary prompt, and the session stores "
            "the reply with a `session_summary` search chunk. "
            "gf.side.usage.internal_summary pins how that call is billed."
        ),
        seed=SeedSpec(observe=["session_summary"]),
        request=_SESSION_CHAT,
        script=_replies(_ok(), _ok(_SUMMARY_REPLY)),
    ),
    FixtureCase(
        id="gf.side.summary.empty_output",
        matrix_rows=["S4"],
        description=(
            "Synthetic. The summary call answers with empty content. The "
            "session records failure reason `empty_output` and no summary, "
            "and the client's own call is unaffected."
        ),
        seed=SeedSpec(observe=["session_summary"]),
        request=_SESSION_CHAT,
        script=_replies(_ok(), _summary_saying("")),
    ),
    FixtureCase(
        id="gf.side.summary.budget_denied",
        matrix_rows=["S4"],
        description=(
            "Synthetic. An account hard limit of $0.50. The request asks for "
            "one output token, so its preflight estimate fits; the summary "
            "call reserves 1024 output tokens (about $1.07), so its own "
            "budget check refuses it. Failure reason `budget_denied`, an "
            "internal 429 `session-summary` usage row, and no summary request "
            "goes upstream."
        ),
        seed=SeedSpec(
            **_PRICED_SEED,
            budget_policies=[
                {"subject": "account", "period": "all_time", "hard_limit_usd": 0.5}
            ],
            observe=["session_summary"],
        ),
        request=_chat(session="golden-side-session", max_tokens=1),
        script=_replies(_ok(), _ok(_SUMMARY_REPLY)),
    ),
    FixtureCase(
        id="gf.side.summary.usage_row",
        matrix_rows=["S4", "S11"],
        description=(
            "Synthetic. The session already has a summary, and the refresh "
            "fails upstream. Each summary attempt writes its own internal "
            "`session-summary` usage row with the failure. The session keeps "
            "its last good summary with failure reason `provider_error:…`, "
            "and the client's row is untouched."
        ),
        seed=SeedSpec(
            runtime_session={"summary": "An earlier synopsis of the session."},
            key={"runtime_session": True},
            observe=["session_summary", "usage_details"],
        ),
        request=_chat(),
        script=_replies(_ok(), _failure(500, "summary upstream exploded")),
    ),
]

_OTLP_CASES = [
    FixtureCase(
        id="gf.side.otlp.usage_span",
        matrix_rows=["S10"],
        description=(
            "Synthetic. With OTLP export on, a priced session call exports a "
            "`chat <model>` CLIENT span carrying the GenAI attributes, tokens "
            "and cost, and the summary call exports its own. Prompt and "
            "completion text are never attributes."
        ),
        seed=SeedSpec(**_PRICED_SEED, observe=["otlp_spans"]),
        request=_SESSION_CHAT,
        script=_replies(_ok(), _ok(_SUMMARY_REPLY)),
    ),
    FixtureCase(
        id="gf.side.otlp.list_models",
        matrix_rows=["S10"],
        description=(
            "Synthetic. Listing models exports one `list_models` SERVER span "
            "tagged with the account."
        ),
        seed=SeedSpec(observe=["otlp_spans"]),
        request=RequestSpec(
            method="GET",
            path="/openai/v1/models",
            headers={"authorization": _JSON_HEADERS["authorization"]},
        ),
    ),
    FixtureCase(
        id="gf.side.otlp.failure_nonfatal",
        matrix_rows=["S10"],
        description=(
            "Synthetic. OTLP export fails while mapping the usage row "
            "(injected: `otlp_export_failure`). No span is exported, and the "
            "response and usage row are those of an ordinary success."
        ),
        seed=SeedSpec(fault="otlp_export_failure", observe=["otlp_spans"]),
        request=_chat(),
        script=_replies(_ok()),
    ),
]

SIDE_EFFECTS_CASES = [
    *_AUDIT_CASES,
    *_ACTIVITY_CASES,
    *_EVENT_CASES,
    *_SEARCH_CASES,
    *_SUMMARY_CASES,
    *_OTLP_CASES,
]
