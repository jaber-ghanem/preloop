"""The seventh recorded slice: accounting and runtime sessions (matrix S1-S3, S9, G9).

Half of the drop-in contract is invisible on the wire. A Rust gateway can
return byte-identical responses and still bill the wrong amount, name the
wrong cost source, lose a retry correlation, forget a rejected key or split
the wrong runtime session. These cases pin what each request *costs and why*
and what it leaves behind.

Pricing cases run on a public endpoint (``public_endpoint``): the loopback
upstream would otherwise count as local inference and be priced at $0, which
hides every cost source. Prices are pinned on the model rather than read from
the vendored catalog, so a catalog refresh never moves a fixture. Writers that
run off the request (quota windows, price lookups, admin alerts, credential
notices, session-ended events) are captured at their seam: what they are
*handed* is the contract.
"""

from __future__ import annotations

import json
from typing import Any

from ..recorder import (
    BEARER_PLACEHOLDER,
    FixtureCase,
    RequestSpec,
    SeedSpec,
)
from ..upstream import UpstreamReply, UpstreamScript
from ._shared import (
    ANTHROPIC_HEADERS,
    anthropic_reply,
    messages_body,
    script_messages,
)
from .anthropic import (
    _CLAUDE_ALIAS,
    _ORG,
    _SEAT_ALIAS,
    _SEAT_HEADERS,
    _SEAT_SEED,
    _SUB_IDENTIFIER,
    _SUB_SEED,
    _profile,
)
from .anthropic import _post as _anthropic_post
from .openai import _CHAT_REPLY

_CHAT_PATH = "/openai/v1/chat/completions"
_ALIAS = "golden/openai-chat"
_HEADERS = {"authorization": BEARER_PLACEHOLDER, "content-type": "application/json"}

#: $1 per thousand tokens either way: 11 + 9 tokens cost $0.02.
_PRICED = {"pricing": {"input_price_per_1k": 1, "output_price_per_1k": 1}}

_SESSION = "x-preloop-session-id"


def _chat(*, session: str | None = None, stream: bool = False) -> RequestSpec:
    headers = dict(_HEADERS)
    if session:
        headers[_SESSION] = session
    body: dict[str, Any] = {
        "model": _ALIAS,
        "messages": [{"role": "user", "content": "Say hello."}],
    }
    if stream:
        body["stream"] = True
    return RequestSpec(
        method="POST", path=_CHAT_PATH, headers=headers, body=body, stream=stream
    )


def _reply(usage: dict[str, Any], **extra: Any) -> dict[str, Any]:
    reply: dict[str, Any] = json.loads(json.dumps(_CHAT_REPLY))
    reply["usage"] = usage
    reply.update(extra)
    return reply


def _upstream(reply: dict[str, Any], **headers: str) -> Any:
    def script(upstream: UpstreamScript) -> None:
        upstream.push(
            "/chat/completions",
            UpstreamReply(status=200, body=reply, headers=dict(headers)),
        )

    return script


def _upstream_error(status: int, message: str, error_type: str, **headers: str) -> Any:
    def script(upstream: UpstreamScript) -> None:
        upstream.push(
            "/chat/completions",
            UpstreamReply(
                status=status,
                body={"error": {"message": message, "type": error_type}},
                headers=dict(headers),
            ),
        )

    return script


def _stream(usage: dict[str, Any]) -> Any:
    base = {"id": "chatcmpl-golden-acct", "object": "chat.completion.chunk"}
    frames = [
        {
            **base,
            "created": 1710000000,
            "choices": [
                {"index": 0, "delta": {"role": "assistant", "content": "Hello there."}}
            ],
        },
        {
            **base,
            "created": 1710000000,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": usage,
        },
    ]
    body = "".join(f"data: {json.dumps(f)}\n\n" for f in frames) + "data: [DONE]\n\n"

    def script(upstream: UpstreamScript) -> None:
        upstream.push("/chat/completions", UpstreamReply(status=200, sse=body))

    return script


_PRICED_SEED: dict[str, Any] = {"extra_meta": _PRICED, "public_endpoint": True}

_RATE_HEADERS = {
    "x-ratelimit-limit-requests": "60",
    "x-ratelimit-remaining-requests": "59",
    "x-ratelimit-reset-requests": "1s",
    "x-ratelimit-limit-tokens": "100000",
    "x-ratelimit-remaining-tokens": "99980",
    "x-ratelimit-reset-tokens": "6m0s",
}

#: What a subscription upstream says about its quota windows (reset times are
#: fixed epochs so the parsed windows are stable).
_QUOTA_HEADERS = {
    "anthropic-ratelimit-requests-limit": "1000",
    "anthropic-ratelimit-requests-remaining": "999",
    "anthropic-ratelimit-requests-reset": "2026-01-01T00:00:00Z",
    "anthropic-ratelimit-unified-status": "allowed",
    "anthropic-ratelimit-unified-5h-utilization": "0.42",
    "anthropic-ratelimit-unified-5h-reset": "1767225600",
    "anthropic-ratelimit-unified-5h-status": "allowed",
    "anthropic-ratelimit-unified-7d-utilization": "0.1",
    "anthropic-ratelimit-unified-7d-reset": "1767571200",
    "anthropic-ratelimit-unified-7d-status": "allowed",
}


def _quota_script(body: dict[str, Any], *, seat: bool = False) -> Any:
    """A subscription answer that carries its quota-window headers."""

    def script(upstream: UpstreamScript) -> None:
        if seat:
            upstream.push("/api/oauth/profile", _profile(_ORG))
        upstream.push(
            "/messages",
            UpstreamReply(status=200, body=body, headers=dict(_QUOTA_HEADERS)),
        )

    return script


_PRINCIPAL_SESSION_OLD = "2020-01-01T00:00:00+00:00"


def _principal(kind: str) -> dict[str, str]:
    return {"type": kind, "id": f"golden-{kind}", "name": f"Golden {kind}"}


ACCOUNTING_CASES: list[FixtureCase] = [
    # -- ApiUsage ledger ---------------------------------------------------
    FixtureCase(
        id="gf.side.api_usage.success",
        matrix_rows=["S1"],
        description=(
            "Synthetic. A priced non-stream chat whose upstream usage carries "
            "cached-input and reasoning token details: every token column, "
            "the cost, its source and the usage source land on one row."
        ),
        seed=SeedSpec(**_PRICED_SEED, observe=["accounting_meta"]),
        request=_chat(),
        script=_upstream(
            _reply(
                {
                    "prompt_tokens": 100,
                    "completion_tokens": 40,
                    "total_tokens": 140,
                    "prompt_tokens_details": {"cached_tokens": 30},
                    "completion_tokens_details": {"reasoning_tokens": 12},
                }
            )
        ),
    ),
    FixtureCase(
        id="gf.side.api_usage.error",
        matrix_rows=["S1"],
        description=(
            "Synthetic. The upstream refuses the request (400): the row "
            "records the status with no error class (as every upstream 400 "
            "does), no tokens and no cost."
        ),
        seed=SeedSpec(**_PRICED_SEED, observe=["accounting_meta"]),
        request=_chat(),
        script=_upstream_error(400, "Unsupported parameter", "invalid_request_error"),
    ),
    FixtureCase(
        id="gf.side.api_usage.stream_deferred",
        matrix_rows=["S1"],
        description=(
            "Synthetic. A streamed chat writes one usage row, priced, with "
            "the totals the final chunk reported. LiteLLM rebuilds that usage "
            "and writes its own catalog estimate into usage.cost; the "
            "gateway takes that out, so usage_details holds no cost the "
            "upstream did not report."
        ),
        seed=SeedSpec(**_PRICED_SEED, observe=["accounting_meta"]),
        request=_chat(stream=True),
        script=_stream(
            {"prompt_tokens": 11, "completion_tokens": 9, "total_tokens": 20}
        ),
    ),
    FixtureCase(
        id="gf.side.api_usage.budget_rollup",
        matrix_rows=["S1"],
        description=(
            "Synthetic. A priced request under account, user and key budgets "
            "rolls its cost into one spend bucket per subject, committed "
            "with the usage row."
        ),
        seed=SeedSpec(
            **_PRICED_SEED,
            budget_policies=[
                {"subject": "account", "hard_limit_usd": 10},
                {"subject": "user", "hard_limit_usd": 10},
                {"subject": "api_key", "hard_limit_usd": 10},
            ],
            observe=["budget_spend"],
        ),
        request=_chat(),
        script=_upstream(_CHAT_REPLY),
    ),
    # -- Pricing and cost source ------------------------------------------
    FixtureCase(
        id="gf.side.pricing.override",
        matrix_rows=["S2"],
        description=(
            "Synthetic. An account price override wins over the model's own "
            "price: the row carries the override's cost, cost_source "
            "override and the override id."
        ),
        seed=SeedSpec(
            **_PRICED_SEED,
            price_override={"input_price_per_1k": 5, "output_price_per_1k": 5},
            observe=["accounting_meta"],
        ),
        request=_chat(),
        script=_upstream(_CHAT_REPLY),
    ),
    FixtureCase(
        id="gf.side.pricing.provider_cost",
        matrix_rows=["S2"],
        description=(
            "Synthetic. OpenRouter reports the cost of the call: with no "
            "configured price it is authoritative, and the row says "
            "cost_source provider."
        ),
        seed=SeedSpec(
            alias="golden/openrouter",
            provider_name="openrouter",
            model_identifier="openai/gpt-4o-mini",
            public_endpoint=True,
            observe=["accounting_meta"],
        ),
        request=RequestSpec(
            method="POST",
            path=_CHAT_PATH,
            headers=dict(_HEADERS),
            body={
                "model": "golden/openrouter",
                "messages": [{"role": "user", "content": "Say hello."}],
            },
        ),
        script=_upstream(
            _reply(
                {
                    "prompt_tokens": 11,
                    "completion_tokens": 9,
                    "total_tokens": 20,
                    "cost": 0.0042,
                },
                id="gen-golden-cost",
                model="openai/gpt-4o-mini",
            )
        ),
    ),
    FixtureCase(
        id="gf.side.pricing.subscription_zero",
        matrix_rows=["S2"],
        description=(
            "Synthetic. A Claude subscription (OAuth) request bills $0 and "
            "records what the same tokens would cost at API prices as "
            "api_equivalent_cost."
        ),
        seed=SeedSpec(
            **{
                **_SUB_SEED,
                "extra_meta": {
                    **_SUB_SEED.get("extra_meta", {}),
                    "pricing": {"input_price_per_1k": 3, "output_price_per_1k": 15},
                },
                "public_endpoint": True,
                "observe": ["accounting_meta"],
            }
        ),
        request=_anthropic_post(messages_body(_CLAUDE_ALIAS)),
        script=script_messages(_SUB_IDENTIFIER),
    ),
    FixtureCase(
        id="gf.side.pricing.unpriced_lookup",
        matrix_rows=["S2"],
        description=(
            "Synthetic. A model nobody has a price for: the row is "
            "unpriced, a live price lookup is scheduled, and admins are "
            "alerted once."
        ),
        seed=SeedSpec(
            model_identifier="golden-unlisted-model",
            public_endpoint=True,
            observe=["accounting_meta", "unpriced_alert", "audit_log"],
        ),
        request=_chat(),
        script=_upstream(_CHAT_REPLY),
    ),
    # -- Retry and ledger invariants --------------------------------------
    FixtureCase(
        id="gf.side.usage.fingerprint_retry",
        matrix_rows=["S11"],
        description=(
            "Synthetic. The client sends the same request twice in one "
            "session: the second row has the same fingerprint, "
            "gateway_attempt 2, is_retry, and points at the first row."
        ),
        seed=SeedSpec(**_PRICED_SEED, observe=["accounting_meta"]),
        request=_chat(session="golden-retry-session"),
        prelude=[_chat(session="golden-retry-session")],
        script=_upstream(_CHAT_REPLY),
    ),
    FixtureCase(
        id="gf.side.usage.internal_summary",
        matrix_rows=["S11"],
        description=(
            "Synthetic. The first call of a session triggers the gateway's "
            "own summary call: a second, priced row tagged purpose "
            "session_summary, rolled into the budget buckets with the "
            "request ($0.04 together)."
        ),
        seed=SeedSpec(
            **_PRICED_SEED,
            budget_policies=[{"subject": "account", "hard_limit_usd": 10}],
            observe=["accounting_meta", "budget_spend"],
        ),
        request=_chat(session="golden-summary-session"),
        script=_upstream(_CHAT_REPLY),
    ),
    FixtureCase(
        id="gf.side.usage.total_consistent",
        matrix_rows=["S11"],
        description=(
            "Synthetic. An upstream whose reported total is below input "
            "plus output: the stored total is the sum, the provider's own "
            "figure stays in usage_details, and the row carries a warning."
        ),
        seed=SeedSpec(**_PRICED_SEED, observe=["accounting_meta"]),
        request=_chat(),
        script=_upstream(
            _reply({"prompt_tokens": 11, "completion_tokens": 9, "total_tokens": 5})
        ),
    ),
    # -- Rate-limit telemetry ---------------------------------------------
    FixtureCase(
        id="gf.gov.rate_limit.headers_success",
        matrix_rows=["G9"],
        description=(
            "Synthetic. Rate-limit headers on a 200 are parsed into the "
            "usage row's rate_limit snapshot."
        ),
        seed=SeedSpec(**_PRICED_SEED),
        request=_chat(),
        script=_upstream(_CHAT_REPLY, **_RATE_HEADERS),
    ),
    FixtureCase(
        id="gf.gov.rate_limit.headers_429",
        matrix_rows=["G9"],
        description=(
            "Synthetic. A 429 with retry-after and rate-limit headers: the "
            "snapshot records them and classifies the refusal's subtype."
        ),
        seed=SeedSpec(**_PRICED_SEED),
        request=_chat(),
        script=_upstream_error(
            429,
            "Rate limit reached for requests",
            "requests",
            **{
                **_RATE_HEADERS,
                "retry-after": "2",
                "x-ratelimit-remaining-requests": "0",
            },
        ),
    ),
    # -- Credential health ------------------------------------------------
    FixtureCase(
        id="gf.side.credential_health.reject",
        matrix_rows=["S9"],
        description=(
            "Synthetic. The provider rejects the model's stored key (401): "
            "the secret is marked rejected, an audit row is written and the "
            "owner notice is handed off, once."
        ),
        seed=SeedSpec(
            observe=["model_secret", "audit_log", "credential_effects"],
        ),
        request=_chat(),
        script=_upstream_error(
            401, "Incorrect API key provided", "invalid_request_error"
        ),
    ),
    FixtureCase(
        id="gf.side.credential_health.clear",
        matrix_rows=["S9"],
        description=(
            "Synthetic. A model whose key was marked rejected answers a "
            "request successfully: the verdict is cleared and no notice is "
            "sent."
        ),
        seed=SeedSpec(
            credential_rejected="auth",
            observe=["model_secret", "credential_effects"],
        ),
        request=_chat(),
        script=_upstream(_CHAT_REPLY),
    ),
    # -- Subscription quota windows ---------------------------------------
    FixtureCase(
        id="gf.gov.subscription_quota.capture",
        matrix_rows=["G9", "S9"],
        description=(
            "Synthetic. A Claude subscription response reports its 5-hour "
            "and weekly windows: the reading handed to the quota writer "
            "names the provider, the windows and the credential."
        ),
        seed=SeedSpec(**{**_SUB_SEED, "observe": ["quota_readings"]}),
        request=_anthropic_post(messages_body(_CLAUDE_ALIAS)),
        script=_quota_script(
            {
                "id": "msg_golden_quota",
                "type": "message",
                "role": "assistant",
                "model": _SUB_IDENTIFIER,
                "content": [{"type": "text", "text": "Hello there."}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 11, "output_tokens": 9},
            }
        ),
    ),
    FixtureCase(
        id="gf.side.quota.windows",
        matrix_rows=["S9"],
        description=(
            "Synthetic. A Claude seat's response reports its windows: the "
            "reading is keyed by the seat's organization and account, not "
            "by a stored credential."
        ),
        seed=SeedSpec(**{**_SEAT_SEED, "observe": ["quota_readings"]}),
        request=_anthropic_post(messages_body(_SEAT_ALIAS), _SEAT_HEADERS),
        script=_quota_script(anthropic_reply("claude-sonnet-4-5"), seat=True),
    ),
    # -- Runtime session identity -----------------------------------------
    FixtureCase(
        id="gf.side.session.vendor_header",
        matrix_rows=["S3"],
        description=(
            "Synthetic. An OpenCode principal's own X-Session-Id header "
            "names the runtime session, keyed under the principal."
        ),
        seed=SeedSpec(principal=_principal("opencode")),
        request=RequestSpec(
            method="POST",
            path=_CHAT_PATH,
            headers={**_HEADERS, "x-session-id": "oc-session-1"},
            body={
                "model": _ALIAS,
                "messages": [{"role": "user", "content": "Say hello."}],
            },
        ),
        script=_upstream(_CHAT_REPLY),
    ),
    FixtureCase(
        id="gf.side.session.body_id",
        matrix_rows=["S3"],
        description=(
            "Synthetic. With no session header, a Codex principal's "
            "prompt_cache_key names the runtime session."
        ),
        seed=SeedSpec(principal=_principal("codex")),
        request=RequestSpec(
            method="POST",
            path=_CHAT_PATH,
            headers=dict(_HEADERS),
            body={
                "model": _ALIAS,
                "messages": [{"role": "user", "content": "Say hello."}],
                "prompt_cache_key": "codex-thread-1",
            },
        ),
        script=_upstream(_CHAT_REPLY),
    ),
    FixtureCase(
        id="gf.side.session.parent_lineage",
        matrix_rows=["S3"],
        description=(
            "Synthetic. A Claude Code subagent's first turn arrives before "
            "its parent has any: the gateway creates the parent row and "
            "records it as the child's parent."
        ),
        seed=SeedSpec(principal=_principal("claude_code")),
        request=_anthropic_post(
            messages_body(_ALIAS),
            {
                **ANTHROPIC_HEADERS,
                "x-claude-code-session-id": "11111111-2222-4333-8444-555555555555",
                "x-claude-code-agent-id": "agent-sub-1",
            },
        ),
        script=_upstream(_CHAT_REPLY),
    ),
    FixtureCase(
        id="gf.side.session.idle_generation",
        matrix_rows=["S3"],
        description=(
            "Synthetic. A principal with no session signal whose last "
            "session went idle: the old session is closed at its last "
            "activity, a new generation opens, and the end is announced."
        ),
        seed=SeedSpec(
            principal=_principal("opencode"),
            principal_sessions=[{"last_activity_at": _PRINCIPAL_SESSION_OLD}],
            observe=["session_events"],
        ),
        request=_chat(),
        script=_upstream(_CHAT_REPLY),
    ),
]
