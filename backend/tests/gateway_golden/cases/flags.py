"""T0.3b slice 13: the feature-flag and metadata-override matrix (T2.2).

Matrix section 6 lists the switches that live in data rather than in the
environment: model metadata (``F1``-``F3``, ``F5``), the account's subject
governance and content policy (``F6``, ``F7``) and the API key's scopes and
context (``F8``). Earlier slices recorded what most of them do when set; each
case here records the contrast the switch makes, the part a port gets wrong
by reading the obvious key and stopping there: the flat spelling a nested key
falls back to, an unknown value, precedence between scopes, a field another
scope inherits, a scope that is missing, a malformed block.
"""

from __future__ import annotations

from typing import Any

from ..recorder import (
    BEARER_PLACEHOLDER,
    UPSTREAM_SECRET_PLACEHOLDER,
    FixtureCase,
    RequestSpec,
    SeedSpec,
)
from ..upstream import UpstreamReply, UpstreamScript
from ._shared import (
    ANTHROPIC_HEADERS,
    OPENAI_HEADERS,
    messages_body,
    responses_reply,
    script_messages,
)
from .adapters import _BEDROCK_SECRET, _CONVERSE_REPLY, _bedrock
from .anthropic import _API_ALIAS, _API_IDENTIFIER, _API_SEED, _IDENTITY
from .notes_tools import _CALENDAR, _WEATHER
from .openai import _CHAT_REPLY
from .responses import _NO_RESPONSES, _TEXT_MESSAGE, _body, _chat_reply, _request

_CHAT_PATH = "/openai/v1/chat/completions"
_ALIAS = "golden/openai-chat"


def _chat_body(model: str = _ALIAS, content: str = "Say hello.", **extra: Any) -> Any:
    return {"model": model, "messages": [{"role": "user", "content": content}], **extra}


def _chat(body: dict[str, Any] | None = None) -> RequestSpec:
    return RequestSpec(
        method="POST",
        path=_CHAT_PATH,
        headers=dict(OPENAI_HEADERS),
        body=body if body is not None else _chat_body(),
    )


def _script(*pairs: tuple[str, UpstreamReply]) -> Any:
    def script(upstream: UpstreamScript) -> None:
        for endpoint, reply in pairs:
            upstream.push(endpoint, reply)

    return script


_CHAT_OK = _script(("/chat/completions", UpstreamReply(body=_CHAT_REPLY)))

# ---------------------------------------------------------------------------
# F1: gateway exposure, alias and URL
# ---------------------------------------------------------------------------

_GATEWAY_CASES = [
    FixtureCase(
        id="gf.flag.model.gateway_default_alias",
        matrix_rows=["F1", "M1"],
        description=(
            "Synthetic. Two gateway models, one with no "
            "meta_data.gateway.model_alias: the inventory lists it under the "
            "derived provider/model_identifier ('openai/gpt-4o-mini') beside "
            "the explicit alias of the other. gf.models.runtime.gateway_alias "
            "records that a chat resolves the derived name."
        ),
        seed=SeedSpec(
            alias="",
            models=[{"alias": "golden/explicit", "model_identifier": "gpt-4o"}],
        ),
        request=RequestSpec(
            method="GET",
            path="/openai/v1/models",
            headers={"authorization": BEARER_PLACEHOLDER},
        ),
    ),
    FixtureCase(
        id="gf.flag.model.gateway_url",
        matrix_rows=["F1"],
        description=(
            "Synthetic. meta_data.gateway.url names another gateway host. "
            "It is the URL the control plane hands to agents; the data plane "
            "ignores it, and the request is dispatched to the model's "
            "api_endpoint as usual."
        ),
        seed=SeedSpec(gateway_meta={"url": "https://gateway.example.com/openai/v1"}),
        request=_chat(),
        script=_CHAT_OK,
    ),
]

# ---------------------------------------------------------------------------
# F2: Responses ingress mode
# ---------------------------------------------------------------------------

_RESPONSES_OK = _script(
    ("/responses", UpstreamReply(body=responses_reply("gpt-4o-mini")))
)

_RESPONSES_MODE_CASES = [
    FixtureCase(
        id="gf.flag.model.responses_api.native",
        matrix_rows=["F2", "P11"],
        description=(
            "Synthetic. Only the flat meta_data.responses_api is set "
            "(native), with nothing under meta_data.gateway: the flat key is "
            "the fallback, so /responses is forwarded natively with only "
            "model rewritten."
        ),
        seed=SeedSpec(extra_meta={"responses_api": "native"}),
        request=_request(_body()),
        script=_RESPONSES_OK,
    ),
    FixtureCase(
        id="gf.flag.model.responses_api.transcode",
        matrix_rows=["F2", "B3"],
        description=(
            "Synthetic. meta_data.gateway.responses_api transcode on an "
            "upstream that does serve /responses, and the flat key says "
            "native: the nested key wins, the request is translated to chat "
            "and /responses is never called."
        ),
        seed=SeedSpec(
            gateway_meta={"responses_api": "transcode"},
            extra_meta={"responses_api": "native"},
        ),
        request=_request(_body()),
        script=_script(
            ("/responses", UpstreamReply(body=responses_reply("gpt-4o-mini"))),
            ("/chat/completions", UpstreamReply(body=_chat_reply(_TEXT_MESSAGE))),
        ),
    ),
    FixtureCase(
        id="gf.flag.model.responses_api.auto",
        matrix_rows=["F2", "P11"],
        description=(
            "Synthetic. An unknown mode ('sometimes') counts as auto: the "
            "gateway tries /responses first, the upstream has none (404), "
            "and the same request is served by translating it to chat."
        ),
        seed=SeedSpec(gateway_meta={"responses_api": "sometimes"}),
        request=_request(_body()),
        script=_script(
            ("/responses", _NO_RESPONSES),
            ("/chat/completions", UpstreamReply(body=_chat_reply(_TEXT_MESSAGE))),
        ),
    ),
]

# ---------------------------------------------------------------------------
# F3: hosted models
# ---------------------------------------------------------------------------

_HOSTED_TARIFF = {
    "input_usd_per_million": 1.0,
    "output_usd_per_million": 2.0,
}

_HOSTED_CASES = [
    FixtureCase(
        id="gf.flag.model.hosted",
        matrix_rows=["F3", "G3"],
        description=(
            "Synthetic. meta_data.hosted marks an account model as "
            "deployment-provided. On a hosted instance an account with no "
            "subscription gets the free hosted-model cap, which core enforces "
            "with no plugin: here a $0 cap, so a 429 insufficient_quota. The "
            "same model without the flag is the account's own (BYOK) and is "
            "never capped."
        ),
        seed=SeedSpec(
            hosted=True,
            extra_meta={"hosted": True, "pricing": {"price_per_1k": 1.0}},
            settings={"billing_free_hosted_model_hard_cap_usd": 0.0},
            observe=["governance_meta"],
        ),
        request=_chat(_chat_body(max_tokens=10)),
    ),
    FixtureCase(
        id="gf.flag.model.hosted_metering_missing",
        matrix_rows=["F3", "G8"],
        description=(
            "Synthetic. A hosted model whose meta_data.hosted_metering lacks "
            "request_usd. Core never reads the tariff: it asks the meter, "
            "here a stub that checks the tariff the way the billing plugin "
            "does, and renders its refusal as the terminal 503 "
            "hosted_tariff_unconfigured. Nothing is dispatched."
        ),
        seed=SeedSpec(
            extra_meta={
                "hosted": True,
                "hosted_metering": dict(_HOSTED_TARIFF),
                "pricing": {"input_price_per_1k": 1, "output_price_per_1k": 1},
            },
            public_endpoint=True,
            observe=["plugin_calls"],
            plugin={"services": {"hosted_spend": {"prepare": "tariff_from_meta"}}},
        ),
        request=_chat(),
    ),
]

# ---------------------------------------------------------------------------
# F5: Bedrock region, agent-managed rows
# ---------------------------------------------------------------------------

_MODEL_ROW_CASES = [
    FixtureCase(
        id="gf.flag.model.bedrock_region",
        matrix_rows=["F5", "P4"],
        description=(
            "Synthetic. A Bedrock model with IAM keys and no "
            "meta_data.provider_runtime.region: the imported secret's "
            "aws_region_name (us-east-1) is the fallback, and it is the "
            "region the SigV4 signature's credential scope names."
        ),
        seed=_bedrock(
            credential_json={
                "aws_access_key_id": "<secret:aws_access_key_id>",
                "aws_secret_access_key": "<secret:aws_secret_access_key>",
                "aws_region_name": _BEDROCK_SECRET["aws_region_name"],
            },
        ),
        request=_chat(_chat_body("golden/bedrock")),
        script=_script(("/converse", UpstreamReply(body=_CONVERSE_REPLY))),
    ),
    FixtureCase(
        id="gf.flag.model.managed_by",
        matrix_rows=["F5", "M4"],
        description=(
            "Synthetic. 'shared-chat' suffix-matches two rows, and the one "
            "first in inventory order carries meta_data.managed_by (an "
            "onboarding import). The flag outranks inventory order: the "
            "later, user-created row serves the request."
        ),
        seed=SeedSpec(
            alias="vendor-a/shared-chat",
            extra_meta={"managed_by": "preloop agents onboard"},
            models=[
                {
                    "alias": "vendor-b/shared-chat",
                    "provider_name": "openai",
                    "model_identifier": "gpt-4o",
                }
            ],
        ),
        request=_chat(_chat_body("shared-chat")),
        script=_CHAT_OK,
    ),
]

# ---------------------------------------------------------------------------
# F6: subject governance across scopes
# ---------------------------------------------------------------------------

_AGENT_KEY: dict[str, Any] = {
    "agents": [{"name": "a", "agent_kind": "codex"}],
    "key": {"agent": "a"},
}

_LONG_OUTPUT = "build log line: all 214 targets compiled without warnings. " * 25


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
        {"role": "tool", "tool_call_id": call_id, "content": _LONG_OUTPUT},
    ]


_GOVERNANCE_CASES = [
    FixtureCase(
        id="gf.flag.governance.allowlist",
        matrix_rows=["F6", "G3"],
        description=(
            "Synthetic. The managed agent's scope allows two models, the "
            "agent's API key scope only the other one: every scope must "
            "allow a model, so the requested alias is refused 403 "
            "model_not_allowed though the agent's own list names it."
        ),
        seed=SeedSpec(
            **_AGENT_KEY,
            governance=[
                {
                    "scope": "agent:a",
                    "config": {"allowed_models": [_ALIAS, "golden/other-model"]},
                },
                {"scope": "key", "config": {"allowed_models": ["golden/other-model"]}},
            ],
            observe=["governance_meta"],
        ),
        request=_chat(),
    ),
    FixtureCase(
        id="gf.flag.governance.context_opt",
        matrix_rows=["F6", "G5"],
        description=(
            "Synthetic. context_optimization resolves per field, most "
            "specific scope first. The agent turns on dedupe_tool_results and "
            "caps tool results at 1000 characters; the key turns dedupe off "
            "and says nothing about the cap. Upstream, the repeated result is "
            "not deduplicated, and both are cut to the agent's cap."
        ),
        seed=SeedSpec(
            **_AGENT_KEY,
            governance=[
                {
                    "scope": "agent:a",
                    "config": {
                        "context_optimization": {
                            "dedupe_tool_results": True,
                            "max_tool_result_chars": 1000,
                        }
                    },
                },
                {
                    "scope": "key",
                    "config": {"context_optimization": {"dedupe_tool_results": False}},
                },
            ],
        ),
        request=_chat(
            {
                "model": _ALIAS,
                "messages": [
                    {"role": "user", "content": "Check the build."},
                    *_tool_turn("call_1"),
                    *_tool_turn("call_2"),
                    {"role": "user", "content": "Summarize."},
                ],
            }
        ),
        script=_CHAT_OK,
    ),
    FixtureCase(
        id="gf.flag.governance.scope_chain",
        matrix_rows=["F6", "G5"],
        description=(
            "Synthetic. tool_enabled_overrides walk the scopes most specific "
            "first, and the first scope with a decision for a tool settles "
            "it. The agent disables both tools; the API key re-enables "
            "lookup_weather. Upstream, lookup_weather is kept (the key "
            "decided) and list_calendar_events is stripped (only the agent "
            "decided)."
        ),
        seed=SeedSpec(
            **_AGENT_KEY,
            governance=[
                {
                    "scope": "agent:a",
                    "config": {
                        "tool_enabled_overrides": {
                            "lookup_weather": False,
                            "list_calendar_events": False,
                        }
                    },
                },
                {
                    "scope": "key",
                    "config": {"tool_enabled_overrides": {"lookup_weather": True}},
                },
            ],
        ),
        request=_chat(_chat_body(tools=[_WEATHER, _CALENDAR])),
        script=_CHAT_OK,
    ),
]

# ---------------------------------------------------------------------------
# F8: API key scopes and context
# ---------------------------------------------------------------------------

_KEY_CASES = [
    FixtureCase(
        id="gf.flag.key.trusted_scope",
        matrix_rows=["F8", "A5"],
        description=(
            "Synthetic. The key stores a trusted-upstream secret but lacks "
            "the model_gateway:trusted_upstream scope. The scope is what "
            "makes a key trusted: the upstream secret and the identity "
            "headers are ignored, no gateway subject is created and the "
            "usage row is the key's own."
        ),
        seed=SeedSpec(
            **_API_SEED,
            key={"trusted_upstream": {"secret": True, "scope": False}},
            observe=["gateway_subject"],
        ),
        request=RequestSpec(
            method="POST",
            path="/anthropic/v1/messages",
            headers={
                **ANTHROPIC_HEADERS,
                **_IDENTITY,
                "x-preloop-upstream-secret": UPSTREAM_SECRET_PLACEHOLDER,
            },
            body=messages_body(_API_ALIAS),
        ),
        script=script_messages(_API_IDENTIFIER),
    ),
    FixtureCase(
        id="gf.flag.key.runtime_context",
        matrix_rows=["F8", "S3"],
        description=(
            "Synthetic. The key's context_data names a runtime_principal and "
            "pins a runtime_session_id. The usage row carries the principal's "
            "type, id and name, and is filed under the pinned session rather "
            "than one derived from the request."
        ),
        seed=SeedSpec(
            principal={
                "type": "custom",
                "id": "golden-principal",
                "name": "Golden CLI",
            },
            runtime_session={"ended": False},
            key={"runtime_session": True},
        ),
        request=_chat(),
        script=_CHAT_OK,
    ),
    FixtureCase(
        id="gf.flag.key.per_subject_budget",
        matrix_rows=["F8", "G2"],
        description=(
            "Synthetic. A trusted upstream key whose context_data sets a "
            "per_subject_budget with headroom: the developer named by the "
            "identity headers is served, and the cost is rolled into that "
            "gateway subject's own spend buckets beside the account's and the "
            "key's (with the session summary call made for the same subject). "
            "gf.anthropic.trusted_denial_429 records the budget exhausted."
        ),
        seed=SeedSpec(
            **_API_SEED,
            extra_meta={"pricing": {"input_price_per_1k": 1, "output_price_per_1k": 1}},
            public_endpoint=True,
            key={
                "trusted_upstream": {
                    "per_subject_budget": {"period": "monthly", "hard_limit_usd": 10.0}
                }
            },
            observe=["gateway_subject", "budget_spend"],
        ),
        request=RequestSpec(
            method="POST",
            path="/anthropic/v1/messages",
            headers={**ANTHROPIC_HEADERS, **_IDENTITY},
            body=messages_body(_API_ALIAS),
        ),
        script=script_messages(_API_IDENTIFIER),
    ),
]

# ---------------------------------------------------------------------------
# F7: content policy blocks
# ---------------------------------------------------------------------------

_POLICY_OBSERVE = ["policy_effects"]

_POLICY_CASES = [
    FixtureCase(
        id="gf.flag.policy.model_io_rules",
        matrix_rows=["F7", "G4"],
        description=(
            "Synthetic. model_io_rules holds an invalid rule (an unknown "
            "target) that would deny everything, then a valid notify rule. "
            "The invalid rule is skipped and the rest still apply: the "
            "request is served and the notify rule's hit and notice are "
            "handed to their writers."
        ),
        seed=SeedSpec(
            account_meta={
                "model_io_rules": [
                    {
                        "id": "broken-deny-all",
                        "target": "model.nowhere",
                        "conditions": [{"expression": "true", "action": "deny"}],
                    },
                    {
                        "id": "notify-project",
                        "target": "model.request",
                        "detector_timeout_ms": 30000,
                        "conditions": [
                            {
                                "expression": "request.text.contains('project-x')",
                                "action": "notify",
                            }
                        ],
                    },
                ]
            },
            observe=_POLICY_OBSERVE,
        ),
        request=_chat(_chat_body(content="Status of project-x, please.")),
        script=_CHAT_OK,
    ),
    FixtureCase(
        id="gf.flag.policy.sensitive_data",
        matrix_rows=["F7", "G4"],
        description=(
            "Synthetic. Only a sensitive_data block, no model_io_rules: its "
            "redact rule with redact_upstream compiles into a model I/O rule, "
            "and the upstream receives the email address redacted. The "
            "client's answer is unchanged."
        ),
        seed=SeedSpec(
            account_meta={
                "sensitive_data": {
                    "rules": [
                        {
                            "id": "redact-email",
                            "on": ["model.request"],
                            "types": ["email"],
                            "action": "redact",
                            "redact_upstream": True,
                        }
                    ]
                }
            },
            observe=_POLICY_OBSERVE,
        ),
        request=_chat(_chat_body(content="Write to alice@example.com about it.")),
        script=_CHAT_OK,
    ),
]

FLAG_CASES: list[FixtureCase] = [
    *_GATEWAY_CASES,
    *_RESPONSES_MODE_CASES,
    *_HOSTED_CASES,
    *_MODEL_ROW_CASES,
    *_GOVERNANCE_CASES,
    *_KEY_CASES,
    *_POLICY_CASES,
]
