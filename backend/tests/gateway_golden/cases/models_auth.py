"""T0.3b slice 1: model resolution, authorization and credential edge cases.

These are the ids the T0.2 inventory routed to T4.1. Most of them never reach
the upstream: they pin what the gateway decides about a request before it
dispatches (which model an alias names, whether this credential may use it,
whether the credential is valid at all) and the exact envelope it answers
with. A Rust port has to reach the same decision *and* say it the same way,
including the cases where several distinct rejections deliberately collapse
into one indistinguishable 401.

Setups follow the existing suites each row cites in the matrix; behavior that
differs from the matrix prose is recorded as the code does it and called out
in the case description.
"""

from __future__ import annotations

from typing import Any

from ..recorder import (
    BEARER_PLACEHOLDER,
    MARKER_PLACEHOLDER,
    TOKEN_PLACEHOLDER,
    FixtureCase,
    RequestSpec,
    SeedSpec,
)
from ..upstream import UpstreamReply, UpstreamScript
from .openai import _CHAT_REPLY

_CHAT_PATH = "/openai/v1/chat/completions"
_MESSAGES_PATH = "/anthropic/v1/messages"

_JSON_HEADERS = {
    "authorization": BEARER_PLACEHOLDER,
    "content-type": "application/json",
}

_ANTHROPIC_HEADERS = {
    "x-api-key": TOKEN_PLACEHOLDER,
    "anthropic-version": "2023-06-01",
    "content-type": "application/json",
}

#: Subscription-OAuth Claude model, bound to agent ``a`` in the authz cases.
_CLAUDE_ALIAS = "anthropic/claude-fable-5"
_CLAUDE_MODEL: dict[str, Any] = {
    "alias": _CLAUDE_ALIAS,
    "provider_name": "anthropic",
    "model_identifier": "claude-fable-5",
    "credential": "claude_oauth",
}


def _chat(model: str) -> dict[str, Any]:
    return {"model": model, "messages": [{"role": "user", "content": "Say hello."}]}


def _messages(model: str) -> dict[str, Any]:
    return {
        "model": model,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "Say hello."}],
    }


def _anthropic_reply(model: str) -> dict[str, Any]:
    return {
        "id": "msg_golden_1",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": "Hello there."}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 11, "output_tokens": 9},
    }


def _script_chat() -> Any:
    def script(upstream: UpstreamScript) -> None:
        upstream.push("/chat/completions", UpstreamReply(status=200, body=_CHAT_REPLY))

    return script


def _script_messages(model: str) -> Any:
    def script(upstream: UpstreamScript) -> None:
        upstream.push(
            "/messages", UpstreamReply(status=200, body=_anthropic_reply(model))
        )

    return script


def _chat_case(
    fixture_id: str,
    rows: list[str],
    description: str,
    seed: SeedSpec,
    *,
    model: str = "golden/openai-chat",
    headers: dict[str, str] | None = None,
    dispatches: bool = False,
) -> FixtureCase:
    """A POST /openai/v1/chat/completions case."""
    return FixtureCase(
        id=fixture_id,
        matrix_rows=rows,
        description=description,
        seed=seed,
        request=RequestSpec(
            method="POST",
            path=_CHAT_PATH,
            headers=dict(headers if headers is not None else _JSON_HEADERS),
            body=_chat(model),
        ),
        script=_script_chat() if dispatches else (lambda _script: None),
    )


def _rejected_key(fixture_id: str, description: str, seed: SeedSpec) -> FixtureCase:
    """A key the auth chain refuses: always the one indistinguishable 401."""
    return _chat_case(
        fixture_id,
        ["A7", "A10"],
        "Synthetic. " + description + " Every key rejection collapses into "
        "the same OpenAI-shaped 401 'Invalid authentication credentials'; only "
        "the server log names the reason, so a port must not invent a more "
        "specific client message.",
        seed,
    )


def _no_dispatch(**kwargs: Any) -> SeedSpec:
    return SeedSpec(point_at_upstream=False, **kwargs)


# ---------------------------------------------------------------------------
# M4: alias resolution
# ---------------------------------------------------------------------------

_ALIAS_CASES = [
    _chat_case(
        "gf.models.alias_exact",
        ["M4"],
        "Synthetic. 'openai-chat' is both an exact alias of one model and the "
        "suffix of another ('golden/openai-chat'); the exact match wins "
        "outright, the suffix candidate is never considered and no collision "
        "warning is raised. The forwarded body names the exact row's gpt-4o.",
        SeedSpec(
            models=[
                {
                    "alias": "openai-chat",
                    "provider_name": "openai",
                    "model_identifier": "gpt-4o",
                }
            ]
        ),
        model="openai-chat",
        dispatches=True,
    ),
    _chat_case(
        "gf.models.alias_suffix",
        ["M4"],
        "Synthetic. A bare tail ('openai-chat') resolves to the one alias that "
        "ends in '/openai-chat'; the usage row records the full alias.",
        SeedSpec(),
        model="openai-chat",
        dispatches=True,
    ),
    _chat_case(
        "gf.models.alias_collision",
        ["M4", "G2"],
        "Synthetic. 'shared-chat' suffix-matches two rows. The user-created "
        "row beats the onboarding import (managed_by), the request is served "
        "by it, and X-Preloop-Warning names both rows. The header exists only "
        "on /openai/v1.",
        SeedSpec(
            alias="vendor-a/shared-chat",
            models=[
                {
                    "alias": "vendor-b/shared-chat",
                    "provider_name": "openai",
                    "model_identifier": "gpt-4o",
                    "extra_meta": {"managed_by": "preloop agents onboard"},
                }
            ],
        ),
        model="shared-chat",
        dispatches=True,
    ),
    _chat_case(
        "gf.models.unknown",
        ["M4", "R14"],
        "Synthetic. An alias no row matches is a 404 'Requested model not "
        "found' with no error code. The matrix prose says model_not_authorized "
        "semantics; the code answers 404, and this records the code.",
        _no_dispatch(),
        model="nope-model",
    ),
]

# ---------------------------------------------------------------------------
# M6: subject allowlists (api-key scope)
# ---------------------------------------------------------------------------

_ALLOWLIST_CASES = [
    _chat_case(
        "gf.models.allowlist.permit",
        ["M6"],
        "Synthetic. The key's governance allowlist names the alias, so the "
        "request is served normally.",
        SeedSpec(key={"allowed_models": ["golden/openai-chat"]}),
        dispatches=True,
    ),
    _chat_case(
        "gf.models.allowlist.deny_403",
        ["M6", "A10"],
        "Synthetic. The key's allowlist does not name the alias: 403 "
        "permission_error / model_not_allowed from budget preflight, before "
        "dispatch, with a usage row recording the denial.",
        _no_dispatch(key={"allowed_models": ["Other Model"]}),
    ),
    FixtureCase(
        id="gf.models.allowlist.anthropic_400",
        matrix_rows=["M6", "A10"],
        description=(
            "Synthetic. The same allowlist denial on /anthropic/v1/messages is "
            "remapped to a 400 invalid_request_error in the Anthropic envelope "
            "(no code field), while the usage row still records 403."
        ),
        seed=_no_dispatch(key={"allowed_models": ["Other Model"]}),
        request=RequestSpec(
            method="POST",
            path=_MESSAGES_PATH,
            headers=dict(_ANTHROPIC_HEADERS),
            body=_messages("golden/openai-chat"),
        ),
    ),
]

# ---------------------------------------------------------------------------
# M1/M2: listings
# ---------------------------------------------------------------------------

_LISTING_CASES = [
    FixtureCase(
        id="gf.models.openai.list",
        matrix_rows=["M1", "R1"],
        description=(
            "Synthetic. A plain runtime key lists only gateway-enabled models "
            "it may invoke: the disabled row and the subscription-OAuth row "
            "are both filtered out. No usage row."
        ),
        seed=SeedSpec(
            models=[
                {
                    "alias": "golden/disabled",
                    "model_identifier": "gpt-4o",
                    "gateway_meta": {"enabled": False},
                },
                dict(_CLAUDE_MODEL),
            ]
        ),
        request=RequestSpec(
            method="GET",
            path="/openai/v1/models",
            headers={"authorization": BEARER_PLACEHOLDER},
        ),
    ),
    FixtureCase(
        id="gf.models.anthropic.list",
        matrix_rows=["M2", "R7"],
        description=(
            "Synthetic. /anthropic/v1/models returns the same authorized set "
            "in Anthropic's paginated shape (type/id/display_name/created_at, "
            "has_more, first_id, last_id)."
        ),
        seed=SeedSpec(
            models=[
                {
                    "alias": "golden/claude-api",
                    "provider_name": "anthropic",
                    "model_identifier": "claude-fable-5",
                }
            ]
        ),
        request=RequestSpec(
            method="GET",
            path="/anthropic/v1/models",
            headers={
                "x-api-key": TOKEN_PLACEHOLDER,
                "anthropic-version": "2023-06-01",
            },
        ),
    ),
]

# ---------------------------------------------------------------------------
# M5: principal authorization and bindings
# ---------------------------------------------------------------------------

_AUTHZ_CASES = [
    FixtureCase(
        id="gf.models.authz.bound_visible",
        matrix_rows=["M5", "R1"],
        description=(
            "Synthetic. A managed agent's key sees the subscription-OAuth "
            "model bound to it in the OpenAI listing."
        ),
        seed=SeedSpec(
            **_CLAUDE_MODEL,
            point_at_upstream=False,
            agents=[{"name": "a", "agent_kind": "claude_code"}],
            bindings=[{"agent": "a", "alias": _CLAUDE_ALIAS}],
            key={"agent": "a"},
        ),
        request=RequestSpec(
            method="GET",
            path="/openai/v1/models",
            headers={"authorization": BEARER_PLACEHOLDER},
        ),
    ),
    _chat_case(
        "gf.models.authz.configured_only",
        ["M5"],
        "Synthetic. An agent with configured bindings and no allowlist may "
        "only use what is bound to it: the account's BYOK alias is refused "
        "with 400 model_not_authorized naming the models it can use.",
        _no_dispatch(
            models=[dict(_CLAUDE_MODEL)],
            agents=[{"name": "a", "agent_kind": "claude_code"}],
            bindings=[{"agent": "a", "alias": _CLAUDE_ALIAS}],
            key={"agent": "a"},
        ),
    ),
    _chat_case(
        "gf.models.authz.denied",
        ["M5"],
        "Synthetic. Agent b asks for the subscription model bound to agent a: "
        "400 model_not_authorized, 'bound to another agent's subscription "
        "credentials'.",
        _no_dispatch(
            models=[dict(_CLAUDE_MODEL)],
            agents=[
                {"name": "a", "agent_kind": "claude_code"},
                {"name": "b", "agent_kind": "claude_code"},
            ],
            bindings=[{"agent": "a", "alias": _CLAUDE_ALIAS}],
            key={"agent": "b"},
        ),
        model=_CLAUDE_ALIAS,
    ),
    FixtureCase(
        id="gf.models.authz.flow_opt_in",
        matrix_rows=["M5"],
        description=(
            "Synthetic. A flow-execution credential sees its owner's bound "
            "subscription model only because the owner opted that model into "
            "flows ('Use from my flows')."
        ),
        seed=SeedSpec(
            **_CLAUDE_MODEL,
            point_at_upstream=False,
            agents=[{"name": "a", "agent_kind": "claude_code", "owned": True}],
            bindings=[{"agent": "a", "alias": _CLAUDE_ALIAS}],
            owner_flow_use=[_CLAUDE_ALIAS],
            flow_execution={"status": "RUNNING", "model": _CLAUDE_ALIAS},
            key={"flow_principal": True},
        ),
        request=RequestSpec(
            method="GET",
            path="/openai/v1/models",
            headers={"authorization": BEARER_PLACEHOLDER},
        ),
    ),
]

# ---------------------------------------------------------------------------
# M7: Claude family autoregistration and the [1m] variant marker
# ---------------------------------------------------------------------------

_AUTOREG_SEED: dict[str, Any] = {
    **_CLAUDE_MODEL,
    "agents": [{"name": "a", "agent_kind": "claude_code"}],
    "bindings": [{"agent": "a", "alias": _CLAUDE_ALIAS}],
    "key": {"agent": "a"},
    # The verification probe is hard-coded to api.anthropic.com; with it off
    # the sibling is created without an upstream_verification marker.
    "settings": {"model_gateway_claude_family_autoregister_verify_upstream": False},
    "observe": ["ai_model", "model_binding"],
}

_AUTOREG_CASES = [
    FixtureCase(
        id="gf.models.claude_autoreg.new",
        matrix_rows=["M7", "R5"],
        description=(
            "Synthetic. An agent with a Claude subscription asks for an "
            "unknown claude-* model: the gateway creates a sibling AIModel "
            "(alias anthropic/<id>, same secret, managed_by marker) plus an "
            "autoregister binding, then serves the request through the "
            "subscription passthrough."
        ),
        seed=SeedSpec(**_AUTOREG_SEED),
        request=RequestSpec(
            method="POST",
            path=_MESSAGES_PATH,
            headers=dict(_ANTHROPIC_HEADERS),
            body=_messages("anthropic/claude-sonnet-4-9"),
        ),
        script=_script_messages("claude-sonnet-4-9"),
    ),
    FixtureCase(
        id="gf.models.claude_variant_marker",
        matrix_rows=["M7", "R5"],
        description=(
            "Synthetic. The [1m] context selector resolves to the base row "
            "for authorization and pricing (no sibling is created) while the "
            "upstream body keeps the marker verbatim."
        ),
        seed=SeedSpec(**_AUTOREG_SEED),
        request=RequestSpec(
            method="POST",
            path=_MESSAGES_PATH,
            headers=dict(_ANTHROPIC_HEADERS),
            body=_messages(_CLAUDE_ALIAS + "[1m]"),
        ),
        script=_script_messages("claude-fable-5"),
    ),
]

# ---------------------------------------------------------------------------
# M9: runtime model settings
# ---------------------------------------------------------------------------

_RUNTIME_CASES = [
    _chat_case(
        "gf.models.runtime.gateway_alias",
        ["M9"],
        "Synthetic. A gateway model with no model_alias is addressed as "
        "provider/model_identifier ('openai/gpt-4o-mini').",
        SeedSpec(alias=""),
        model="openai/gpt-4o-mini",
        dispatches=True,
    ),
    _chat_case(
        "gf.models.runtime.provider_adapter",
        ["M9", "S11"],
        "Synthetic. meta_data.gateway.provider_adapter is carried to the usage "
        "row as meta_data.gateway_provider; every other fixture records the "
        "'preloop' default.",
        SeedSpec(gateway_meta={"provider_adapter": "golden-adapter"}),
        dispatches=True,
    ),
]

# ---------------------------------------------------------------------------
# A1/A7/A8: credential validation
# ---------------------------------------------------------------------------

_KEY_CASES = [
    _rejected_key(
        "gf.auth.api_key.revoked",
        "A deactivated runtime key.",
        _no_dispatch(key={"deactivated": True}),
    ),
    _rejected_key(
        "gf.auth.key_rejected.single_purpose",
        "A single-purpose discovery key (scope report_discovery) is not a "
        "gateway credential.",
        _no_dispatch(key={"scopes": ["report_discovery"]}),
    ),
    _rejected_key(
        "gf.auth.key_rejected.unattended_enrollment",
        "An unattended-enrollment key.",
        _no_dispatch(
            key={
                "scopes": ["mcp:read", "mcp:write"],
                "context": {"unattended_enrollment": {}},
            }
        ),
    ),
    _rejected_key(
        "gf.auth.key_rejected.machine_auth",
        "A restricted-runtime key that requires machine authorization is "
        "invisible to bearer lookup.",
        _no_dispatch(key={"restricted_runtime": True}),
    ),
    _rejected_key(
        "gf.auth.key_rejected.expired",
        "A key past its expires_at.",
        _no_dispatch(key={"expired": True}),
    ),
    _rejected_key(
        "gf.auth.key_rejected.account_mismatch",
        "A key whose row was rebound to another account than its owner's.",
        _no_dispatch(key={"cross_account": True}),
    ),
    _rejected_key(
        "gf.auth.key_rejected.managed_agent_missing",
        "A key naming a managed agent that does not exist.",
        _no_dispatch(key={"missing_agent": True}),
    ),
    _rejected_key(
        "gf.auth.key_rejected.managed_agent_inactive",
        "A key bound to a suspended managed agent.",
        _no_dispatch(
            agents=[{"name": "a", "lifecycle_state": "suspended"}],
            key={"agent": "a"},
        ),
    ),
    _rejected_key(
        "gf.auth.key_rejected.flow_execution_ended",
        "A flow-execution key whose execution already finished.",
        _no_dispatch(
            flow_execution={"status": "SUCCEEDED"}, key={"flow_principal": True}
        ),
    ),
    _rejected_key(
        "gf.auth.session_pinned_ended",
        "A key pinned to a runtime session that has ended.",
        _no_dispatch(runtime_session={"ended": True}, key={"runtime_session": True}),
    ),
    _chat_case(
        "gf.auth.oauth_mcp.valid",
        ["A8", "A1"],
        "Synthetic. An OAuth MCP access token is a valid gateway bearer for "
        "an API-key model; usage attributes it as oauth_mcp_token.",
        SeedSpec(bearer="oauth_mcp", oauth_mcp={"state": "valid"}),
        dispatches=True,
    ),
    _rejected_key(
        "gf.auth.oauth_mcp.revoked",
        "A revoked OAuth MCP access token.",
        _no_dispatch(bearer="oauth_mcp", oauth_mcp={"state": "revoked"}),
    ),
    _rejected_key(
        "gf.auth.oauth_mcp.expired",
        "An expired OAuth MCP access token.",
        _no_dispatch(bearer="oauth_mcp", oauth_mcp={"state": "expired"}),
    ),
    FixtureCase(
        id="gf.auth.session.root_scope",
        matrix_rows=["A1"],
        description=(
            "Synthetic. A paired-chat user token is scoped to the one route "
            "it was minted for (POST /openai/v1/chat/completions); presented "
            "on /openai/v1/responses it is rejected with the shared 401."
        ),
        seed=_no_dispatch(
            bearer="paired_chat",
            paired_chat={"method": "POST", "path": _CHAT_PATH},
        ),
        request=RequestSpec(
            method="POST",
            path="/openai/v1/responses",
            headers=dict(_JSON_HEADERS),
            body={"model": "golden/openai-chat", "input": "Say hello."},
        ),
    ),
]

# ---------------------------------------------------------------------------
# A6: host execution marker
# ---------------------------------------------------------------------------

_MARKER_HEADERS = {**_JSON_HEADERS, "x-preloop-execution": MARKER_PLACEHOLDER}

_MARKER_CASES = [
    _chat_case(
        "gf.auth.execution_marker_valid",
        ["A6", "S1"],
        "Synthetic. A signed marker naming a running execution folds "
        "flow_id/flow_execution_id into the credential context; the usage "
        "row is attributed to the flow.",
        SeedSpec(flow_execution={"status": "RUNNING"}, marker="valid"),
        headers=_MARKER_HEADERS,
        dispatches=True,
    ),
    _chat_case(
        "gf.auth.execution_marker_forged",
        ["A6", "A10"],
        "Synthetic. A marker signed with the wrong secret: 403 "
        "execution_marker_invalid, X-Preloop-Retry-Terminal, no origin field.",
        _no_dispatch(flow_execution={"status": "RUNNING"}, marker="forged"),
        headers=_MARKER_HEADERS,
    ),
    _chat_case(
        "gf.auth.execution_marker_finished",
        ["A6"],
        "Synthetic. A valid marker for an execution that already finished is "
        "refused with 403 'this flow execution has finished'.",
        _no_dispatch(flow_execution={"status": "SUCCEEDED"}, marker="valid"),
        headers=_MARKER_HEADERS,
    ),
]

# ---------------------------------------------------------------------------
# A9/A10/R1: credentials and error contract
# ---------------------------------------------------------------------------

_ERROR_CASES = [
    _chat_case(
        "gf.auth.credentials.api_key",
        ["A9"],
        "Synthetic. A model with a stored API key: the gateway resolves it "
        "through the secret service, sends it upstream as a bearer (masked "
        "here) and records upstream_credential_type=api_key.",
        SeedSpec(),
        dispatches=True,
    ),
    _chat_case(
        "gf.auth.model_not_authorized",
        ["R1", "M5", "A10"],
        "Synthetic. A plain runtime key asks for a subscription-OAuth model "
        "bound to an agent: 400 invalid_request_error / model_not_authorized "
        "listing what this credential may use. The same filter keeps the "
        "model out of this key's listing.",
        _no_dispatch(
            models=[dict(_CLAUDE_MODEL)],
            agents=[{"name": "a", "agent_kind": "claude_code"}],
            bindings=[{"agent": "a", "alias": _CLAUDE_ALIAS}],
        ),
        model=_CLAUDE_ALIAS,
    ),
    FixtureCase(
        id="gf.auth.errors.401",
        matrix_rows=["A10", "A2"],
        description=(
            "Synthetic. No credential on /anthropic/v1/messages: the 401 is "
            "provider-shaped (Anthropic envelope), not the OpenAI one."
        ),
        seed=_no_dispatch(),
        request=RequestSpec(
            method="POST",
            path=_MESSAGES_PATH,
            headers={
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            body=_messages("golden/openai-chat"),
        ),
    ),
    _chat_case(
        "gf.auth.errors.403",
        ["A10", "A6"],
        "Synthetic. A distinct 403: an execution marker presented with an "
        "OAuth MCP token, which is not an agent API key.",
        _no_dispatch(
            bearer="oauth_mcp",
            oauth_mcp={"state": "valid"},
            flow_execution={"status": "RUNNING"},
            marker="valid",
        ),
        headers=_MARKER_HEADERS,
    ),
    FixtureCase(
        id="gf.auth.errors.no_secret_leak",
        matrix_rows=["A10"],
        description=(
            "Synthetic. A real but deactivated key sent as x-api-key on the "
            "Anthropic route. The replay suite asserts on every case that no "
            "minted credential appears in the response or the logs; this "
            "fixture is the rejection path that is most tempting to make "
            "'helpful' by echoing the key."
        ),
        seed=_no_dispatch(key={"deactivated": True}),
        request=RequestSpec(
            method="POST",
            path=_MESSAGES_PATH,
            headers=dict(_ANTHROPIC_HEADERS),
            body=_messages("golden/openai-chat"),
        ),
    ),
]

MODELS_AUTH_CASES: list[FixtureCase] = [
    *_ALIAS_CASES,
    *_ALLOWLIST_CASES,
    *_LISTING_CASES,
    *_AUTHZ_CASES,
    *_AUTOREG_CASES,
    *_RUNTIME_CASES,
    *_KEY_CASES,
    *_MARKER_CASES,
    *_ERROR_CASES,
]
