"""The sixth recorded slice: core governance (matrix G1-G5, G10).

The gateway refuses requests before the upstream is called: an account kill
switch (G1), flow-execution ceilings, the failure breaker and the context
window (G2), budgets and allowlists (G3), and content policy (G4). Each case
pins the refusal on the wire *and* what it leaves behind, because the two
disagree in ways a port has to reproduce: some refusals write a usage row and
some deliberately do not, and an execution can be failed by a request that
itself succeeded.

Everything here is core. Budget spend caps exist for accounts, users, API
keys, agents and models; there is no flow spend scope, so ``gf.gov.budget.flow``
records the per-flow allowlist instead. Content policy reads account metadata
and nothing else; the harness registers no plugin.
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
from ._shared import ANTHROPIC_HEADERS, messages_body
from .openai import _CHAT_REPLY

_CHAT_PATH = "/openai/v1/chat/completions"
_ALIAS = "golden/openai-chat"
_HEADERS = {"authorization": BEARER_PLACEHOLDER, "content-type": "application/json"}

#: A model every budget case can price: $1 per thousand tokens either way.
_PRICED = {"pricing": {"input_price_per_1k": 1, "output_price_per_1k": 1}}

#: Rules read the scanned text with these; a slow runner must not turn a
#: detector into a timeout deny.
_DETECTOR_TIMEOUT_MS = 30000

_EMAIL = "alice@example.com"

_RUNNING_FLOW = {"status": "RUNNING", "model": _ALIAS}
_FLOW_KEY = {"flow_principal": True}


def _chat(content: str = "Say hello.", **extra: Any) -> RequestSpec:
    return RequestSpec(
        method="POST",
        path=_CHAT_PATH,
        headers=dict(_HEADERS),
        body={
            "model": _ALIAS,
            "messages": [{"role": "user", "content": content}],
            **extra,
        },
        stream=bool(extra.get("stream")),
    )


def _upstream(body: dict[str, Any] | None = None) -> Any:
    reply = body if body is not None else _CHAT_REPLY

    def script(upstream: UpstreamScript) -> None:
        upstream.push("/chat/completions", UpstreamReply(status=200, body=reply))

    return script


def _no_upstream(_upstream: UpstreamScript) -> None:
    """The case must be refused before anything is dispatched."""


def _reply_saying(text: str) -> dict[str, Any]:
    reply: dict[str, Any] = json.loads(json.dumps(_CHAT_REPLY))
    reply["choices"][0]["message"]["content"] = text
    return reply


def _stream_saying(text: str) -> str:
    base = {"id": "chatcmpl-golden-gov", "object": "chat.completion.chunk"}
    frames = [
        {
            **base,
            "created": 1710000000,
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}}],
        },
        {
            **base,
            "created": 1710000000,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 9, "total_tokens": 20},
        },
    ]
    return "".join(f"data: {json.dumps(f)}\n\n" for f in frames) + "data: [DONE]\n\n"


def _stream_upstream(text: str) -> Any:
    def script(upstream: UpstreamScript) -> None:
        upstream.push(
            "/chat/completions", UpstreamReply(status=200, sse=_stream_saying(text))
        )

    return script


def _case(
    fixture_id: str,
    rows: list[str],
    description: str,
    seed: SeedSpec,
    request: RequestSpec,
    script: Any = _no_upstream,
) -> FixtureCase:
    return FixtureCase(
        id=fixture_id,
        matrix_rows=rows,
        description=description,
        seed=seed,
        request=request,
        script=script,
    )


# ---------------------------------------------------------------------------
# G1: the account kill switch
# ---------------------------------------------------------------------------

_HALT = {"scopes": ["gateway"], "reason": "incident 42"}

_KILL_SWITCH_CASES = [
    _case(
        "gf.gov.kill_switch.openai",
        ["G1", "S1"],
        "Synthetic. An account halted for the gateway scope: 403 "
        "`preloop_account_halted` with the reason appended and the "
        "`kill_switch` error-class header, before any dispatch. The refusal "
        "is a post-auth denial, so it writes a 403 usage row.",
        SeedSpec(halt=_HALT),
        _chat(),
    ),
    _case(
        "gf.gov.kill_switch.anthropic",
        ["G1", "S1"],
        "Synthetic. The same halt on the Anthropic route is shaped for that "
        "protocol: a `permission_error` envelope with no `code` field. The "
        "error-class header still names the kill switch.",
        SeedSpec(
            alias="golden/claude-api",
            provider_name="anthropic",
            model_identifier="claude-sonnet-4-5",
            halt=_HALT,
        ),
        RequestSpec(
            method="POST",
            path="/anthropic/v1/messages",
            headers=dict(ANTHROPIC_HEADERS),
            body=messages_body("golden/claude-api"),
        ),
    ),
    _case(
        "gf.gov.kill_switch.ancestor",
        ["G1", "S1"],
        "Synthetic. The account has no halt of its own; the registered H6 "
        "halt-ancestry extension reports `gateway` as halted for it. Core "
        "reads no account hierarchy, so without that extension this request "
        "would run. There is no reason to append.",
        SeedSpec(halt_ancestry=["gateway"]),
        _chat(),
    ),
]

# ---------------------------------------------------------------------------
# G2: flow-execution ceilings, the failure breaker and the context window
# ---------------------------------------------------------------------------

_PAD = "Review this change. " * 400  # ~8k characters, ~2k estimated tokens
_HUGE = "abcd" * 9000  # 36k characters, ~9k estimated tokens

_EXECUTION_CASES = [
    _case(
        "gf.gov.execution.ceiling_denied",
        ["G2", "S1"],
        "Synthetic. The flow allows 10 tokens in total and the execution has "
        "already used 50. The refusal is a terminal 429 "
        "`execution_budget_exceeded` (`retry-after: 3600`, "
        "`x-should-retry: false`), writes no usage row so it is not itself a "
        "turn, and fails the execution as `budget_exceeded`. The limit key is "
        "`max_usd`, not the matrix's `max_cost`.",
        SeedSpec(
            flow_execution={**_RUNNING_FLOW, "limits": {"max_total_tokens": 10}},
            key=_FLOW_KEY,
            prior_usage=[{"total_tokens": 50}],
            observe=["flow_execution"],
        ),
        _chat(),
    ),
    _case(
        "gf.gov.execution.failure_breaker",
        ["G2", "S1"],
        "Synthetic. Three identical upstream 500s in a row for one "
        "execution. The fourth request is refused with a terminal 424 "
        "`repeated_upstream_failure` that nests the first failure as "
        "`cause`. No usage row is written; the execution is failed and one "
        "milestone is logged.",
        SeedSpec(
            flow_execution=dict(_RUNNING_FLOW),
            key=_FLOW_KEY,
            prior_usage=[
                {
                    "status_code": 500,
                    "error_class": "upstream_error",
                    "fingerprint": "fp-golden",
                }
            ]
            * 3,
            observe=["flow_execution"],
        ),
        _chat(),
    ),
    _case(
        "gf.gov.context.preflight_denied",
        ["G2", "S1"],
        "Synthetic. The final outbound input (about 2k estimated tokens) "
        "exceeds the model's registered 1024-token window. The refusal is a "
        "terminal 400 `context_truncated_suspected`, recorded as a 400 usage "
        "row carrying the signal, and fails the execution. Nothing is "
        "dispatched.",
        SeedSpec(
            model_parameters={"context_window": 1024},
            flow_execution=dict(_RUNNING_FLOW),
            key=_FLOW_KEY,
            observe=["flow_execution", "governance_meta"],
        ),
        _chat(_PAD),
    ),
    _case(
        "gf.gov.context.truncation_detected",
        ["G2", "S1"],
        "Synthetic. The request is about 9k estimated tokens but the "
        "upstream reports 100 prompt tokens, so the context was cut. The "
        "client still gets its 200; the usage row carries "
        "`context_truncated_suspected`, and the execution is failed with the "
        "evidence in its startup receipt. The session summary the gateway "
        "then requests for this execution is refused by the failed execution "
        "and recorded as a second, 400 row.",
        SeedSpec(
            flow_execution=dict(_RUNNING_FLOW),
            key=_FLOW_KEY,
            observe=["flow_execution", "governance_meta"],
        ),
        _chat(_HUGE),
        _upstream(
            {
                **_CHAT_REPLY,
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 9,
                    "total_tokens": 109,
                },
            }
        ),
    ),
]

# ---------------------------------------------------------------------------
# G5: context optimization
# ---------------------------------------------------------------------------

_TOOL_OUTPUT = "build log line: all 214 targets compiled without warnings. " * 6


def _tool_turn(call_id: str) -> list[dict[str, Any]]:
    return [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": "read_log", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": call_id, "content": _TOOL_OUTPUT},
    ]


_DEDUPE_REQUEST = RequestSpec(
    method="POST",
    path=_CHAT_PATH,
    headers=dict(_HEADERS),
    body={
        "model": _ALIAS,
        "messages": [
            {"role": "user", "content": "Check the build."},
            *_tool_turn("call_1"),
            *_tool_turn("call_2"),
            {"role": "user", "content": "Summarize."},
        ],
    },
)

_OPTIMIZATION_CASES = [
    _case(
        "gf.gov.context_optimize.dedupe",
        ["G5", "S1"],
        "Synthetic. The API key's governance turns on `dedupe_tool_results`. "
        "A tool result that repeats an earlier one (240 characters or more) "
        "is replaced upstream by a pointer to the first, and the usage row "
        "records what was saved. Only the litellm transcode path does this.",
        SeedSpec(key={"context_optimization": {"dedupe_tool_results": True}}),
        _DEDUPE_REQUEST,
        _upstream(),
    ),
]

# ---------------------------------------------------------------------------
# G3: budgets and allowlists
# ---------------------------------------------------------------------------

_BUDGET_OBSERVE = ["governance_meta"]

_BUDGET_CASES = [
    _case(
        "gf.gov.budget.account",
        ["G3", "S1"],
        "Synthetic. An account hard limit of $0.01 with $0.01 already spent "
        "on a priced model. The refusal is a 429 `insufficient_quota` / "
        "`budget_limit_exceeded` with `x-should-retry: false`; `all_time` "
        "has no period end, so `retry-after` is the fixed 3600. This "
        "enforcer path writes no usage row.",
        SeedSpec(
            extra_meta=_PRICED,
            budget_policies=[
                {
                    "subject": "account",
                    "period": "all_time",
                    "hard_limit_usd": 0.01,
                    "spend_usd": 0.01,
                }
            ],
        ),
        _chat(max_tokens=10),
    ),
    _case(
        "gf.gov.budget.user_agent",
        ["G3", "S1"],
        "Synthetic. A managed-agent key created by the fixture user, for an "
        "agent another user owns. Agent traffic counts against the agent "
        "owner's user budget, not the key creator's: the owner's spent "
        "user-level limit refuses it, though the creator has no limit at "
        "all, and the message names the `user` scope.",
        SeedSpec(
            extra_meta=_PRICED,
            agents=[{"name": "a", "agent_kind": "claude_code", "owner": "other_user"}],
            bindings=[{"agent": "a", "alias": _ALIAS}],
            key={"agent": "a"},
            budget_policies=[
                {
                    "subject": "agent_owner:a",
                    "period": "all_time",
                    "hard_limit_usd": 0.01,
                    "spend_usd": 0.01,
                }
            ],
        ),
        _chat(max_tokens=10),
    ),
    _case(
        "gf.gov.budget.flow",
        ["G3", "S1"],
        "Synthetic. Core has no flow-scoped spend limit (the budget API "
        "rejects one as not enforced; the matrix's `flow_*` budget fields "
        "are always empty). What core does have per flow is a model "
        "allowlist: a flow-execution key whose flow does not list this "
        "model gets a 403 `model_not_allowed`, recorded as a 403 usage row.",
        SeedSpec(
            flow_execution=dict(_RUNNING_FLOW),
            key={**_FLOW_KEY, "flow_allowed_models": ["golden/other-model"]},
            observe=_BUDGET_OBSERVE,
        ),
        _chat(),
    ),
    _case(
        "gf.gov.budget.allowlist",
        ["G3", "S1"],
        "Synthetic. The API key's governance allows only another model: a "
        "403 `model_not_allowed` without `x-should-retry`, recorded as a 403 "
        "usage row. Preflight denials, unlike the budget enforcer's, are "
        "recorded.",
        SeedSpec(
            key={"allowed_models": ["golden/other-model"]},
            observe=_BUDGET_OBSERVE,
        ),
        _chat(),
    ),
    _case(
        "gf.gov.budget.unpriced",
        ["G3", "S1"],
        "Synthetic. A model with no known price under an account hard "
        "limit is never blocked by a limit it cannot be measured against. "
        "The request runs and the client is told through "
        "`X-Preloop-Warning` (OpenAI route only); the usage row records "
        "`pricing_available: false` and $0 spend, and an unpriced-model "
        "alert is written to the audit log.",
        SeedSpec(
            model_identifier="golden-unpriced-model",
            public_endpoint=True,
            extra_meta={"pricing": {}},
            budget_policies=[
                {"subject": "account", "period": "all_time", "hard_limit_usd": 1.0}
            ],
            observe=[*_BUDGET_OBSERVE, "audit_log"],
        ),
        _chat(max_tokens=10),
        _upstream(),
    ),
    _case(
        "gf.gov.budget.hosted_trial",
        ["G3", "S1"],
        "Synthetic. A hosted built-in model on a trialing subscription "
        "whose estimated cost passes the trial's hosted-model cap. Core "
        "enforces this with no billing plugin registered: a 429 "
        "`insufficient_quota` that says the trial limit was reached, "
        "recorded as a `budget_exceeded` usage row.",
        SeedSpec(
            hosted=True,
            subscription={"status": "trialing"},
            extra_meta={"hosted": True, "pricing": {"price_per_1k": 100.0}},
            observe=_BUDGET_OBSERVE,
        ),
        _chat(max_tokens=100),
    ),
]

# ---------------------------------------------------------------------------
# G4 / G10: content policy
# ---------------------------------------------------------------------------


def _rules(*rules: dict[str, Any]) -> dict[str, Any]:
    return {
        "model_io_rules": [
            {"detector_timeout_ms": _DETECTOR_TIMEOUT_MS, **rule} for rule in rules
        ]
    }


_DENY_EMAIL_REQUEST = {
    "id": "deny-email",
    "target": "model.request",
    "detectors": {"pii": {"types": ["email"]}},
    "conditions": [{"expression": "pii.found == true", "action": "deny"}],
}

_DENY_EMAIL_RESPONSE = {
    "id": "deny-email-out",
    "target": "model.response",
    "detectors": {"pii": {"types": ["email"]}},
    "conditions": [{"expression": "pii.found == true", "action": "deny"}],
}

_POLICY_OBSERVE = ["policy_effects"]
_CONTACT = f"Write to {_EMAIL} about the release."

_POLICY_CASES = [
    _case(
        "gf.gov.policy.request_allow",
        ["G4", "S1"],
        "Synthetic. A request rule that allows: the request is forwarded "
        "unchanged and nothing is audited, because allow decisions write no "
        "audit row.",
        SeedSpec(
            account_meta=_rules(
                {
                    "id": "allow-all",
                    "target": "model.request",
                    "conditions": [{"expression": "true", "action": "allow"}],
                }
            ),
            observe=_POLICY_OBSERVE,
        ),
        _chat(),
        _upstream(),
    ),
    _case(
        "gf.gov.policy.request_deny",
        ["G4", "S1"],
        "Synthetic. A PII rule denies a request that contains an email "
        "address: 403 `content_policy_denied` naming the rule, no dispatch. "
        "The usage row is a 403 with no `error_class`. The audit row and the "
        "policy hit are handed to background writers, captured here.",
        SeedSpec(account_meta=_rules(_DENY_EMAIL_REQUEST), observe=_POLICY_OBSERVE),
        _chat(_CONTACT),
    ),
    _case(
        "gf.gov.policy.request_approval",
        ["G4", "S1"],
        "Synthetic. A rule that requires approval, naming a workflow the "
        "account does not have. With no workflow to hold the request for, "
        "the hold fails at once and the client gets the same 403 "
        "`content_policy_denied`. A configured workflow would instead block "
        "the request and poll for a decision; that is not recorded here.",
        SeedSpec(
            account_meta=_rules(
                {
                    "id": "hold-all",
                    "target": "model.request",
                    "approval_workflow": "high-risk",
                    "conditions": [
                        {"expression": "true", "action": "require_approval"}
                    ],
                }
            ),
            observe=_POLICY_OBSERVE,
        ),
        _chat(),
    ),
    _case(
        "gf.gov.policy.response_deny",
        ["G4", "S1"],
        "Synthetic. A response rule denies an upstream answer that contains "
        "an email address. The upstream is called and its tokens are spent, "
        "then the client gets the 403 `content_policy_denied`. The usage row "
        "is a 403 that keeps none of the withheld answer but bills the tokens "
        "it cost upstream.",
        SeedSpec(account_meta=_rules(_DENY_EMAIL_RESPONSE), observe=_POLICY_OBSERVE),
        _chat(),
        _upstream(_reply_saying(_CONTACT)),
    ),
    _case(
        "gf.gov.policy.response_stream_buffer",
        ["G4", "B12", "S1"],
        "Synthetic. A response rule that can block buffers the whole "
        "upstream stream before the first byte reaches the client. On deny "
        "the client sees HTTP 200 with exactly two frames, the error and "
        "`[DONE]`, and never the withheld text. The usage row is a 403 that "
        "bills the stream's tokens but keeps no answer (the gateway used to "
        "keep a 200 row holding the refused output).",
        SeedSpec(account_meta=_rules(_DENY_EMAIL_RESPONSE), observe=_POLICY_OBSERVE),
        _chat(stream=True),
        _stream_upstream(_CONTACT),
    ),
    _case(
        "gf.gov.policy.redaction",
        ["G4", "S1"],
        "Synthetic. A redact rule with `redact_upstream` rewrites the "
        "outbound request: the upstream receives `[REDACTED:email]`. The "
        "client's response is unchanged, and the audit row records counts, "
        "never the text.",
        SeedSpec(
            account_meta=_rules(
                {
                    "id": "redact-email",
                    "target": "model.request",
                    "redact_upstream": True,
                    "detectors": {"pii": {"types": ["email"]}},
                    "conditions": [
                        {"expression": "pii.found == true", "action": "redact"}
                    ],
                }
            ),
            observe=_POLICY_OBSERVE,
        ),
        _chat(_CONTACT),
        _upstream(),
    ),
    _case(
        "gf.gov.policy.notify",
        ["G4", "S1"],
        "Synthetic. A notify rule never blocks: the request runs and "
        "succeeds, while a policy hit, a notice and an audit row are handed "
        "to their writers (email, push and webhook delivery are downstream "
        "of the notice).",
        SeedSpec(
            account_meta=_rules(
                {
                    "id": "notify-project",
                    "target": "model.request",
                    "conditions": [
                        {
                            "expression": "request.text.contains('project-x')",
                            "action": "notify",
                        }
                    ],
                }
            ),
            observe=_POLICY_OBSERVE,
        ),
        _chat("Status of project-x?"),
        _upstream(),
    ),
    _case(
        "gf.gov.policy.unavailable",
        ["G4", "S1"],
        "Synthetic. Loading the account's rules times out. The gateway "
        "fails closed with a 503 `content_policy_unavailable` and does not "
        "dispatch. The usage row's `error_class` is `network`, because the "
        "message ('temporarily unavailable') matches the transport "
        "markers; only the stream wrapper records the policy class.",
        SeedSpec(policy_unavailable=True),
        _chat(),
    ),
    _case(
        "gf.gov.policy.no_plugin_contract",
        ["G10", "G4", "S1"],
        "Synthetic. Policy is core: there is no plugin `request_policy` "
        "service, and the harness registers no plugin at all. A deny comes "
        "from nothing but account metadata, here the `sensitive_data` "
        "block, which compiles into the same model I/O rules.",
        SeedSpec(
            account_meta={
                "sensitive_data": {
                    "rules": [
                        {
                            "id": "block-email",
                            "on": ["model.request"],
                            "types": ["email"],
                            "action": "deny",
                        }
                    ]
                }
            },
            observe=_POLICY_OBSERVE,
        ),
        _chat(_CONTACT),
    ),
]

GOVERNANCE_CASES: list[FixtureCase] = [
    *_KILL_SWITCH_CASES,
    *_EXECUTION_CASES,
    *_OPTIMIZATION_CASES,
    *_BUDGET_CASES,
    *_POLICY_CASES,
]
