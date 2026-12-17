"""The tenth recorded slice: the plugin extension boundary (matrix G8, G10, E1-E10).

Core ships without the proprietary package, but it calls into one at fixed
points: hosted metering on every upstream dispatch, an entitlement decision
before the hosted caps, account hooks H4-H7 inside authorization, budgets,
halts and subscription lookup, dependency overrides and request guards that
``create_app`` installs, and the gateway lifecycle. A Rust gateway keeps
these seams or drops the deployments that rely on them.

Each case installs a stub plugin built from the fixture's ``seed.plugin``
block (``gateway_golden.plugins``) and records, next to the wire, every call
the gateway made into it (``plugin_calls``). Cases without a role run on the
shared all-role test app, whose ``TESTING`` lifespan starts no plugins, so
the harness runs the gateway startup that registers the hooks. The seven
lifecycle, override and middleware cases run on a gateway-role app whose
own lifespan starts and stops the plugins.
"""

from __future__ import annotations

import json
from typing import Any

from ..recorder import (
    MODEL_PLACEHOLDER,
    RUNTIME_SESSION_PLACEHOLDER,
    FixtureCase,
    RequestSpec,
    SeedSpec,
)
from ..upstream import UpstreamReply, UpstreamScript
from ._shared import anthropic_reply, messages_body, script_messages
from .anthropic import (
    _API_ALIAS,
    _API_IDENTIFIER,
    _API_SEED,
    _SUB_IDENTIFIER,
    _SUB_SEED,
    _post,
)
from .models_auth import _CLAUDE_ALIAS
from .openai import _CHAT_BODY, _CHAT_REPLY, _JSON_HEADERS, _script_chat
from .responses import _body, _json, _native_stream, _request, _sse
from .responses import _script as _script_pairs
from .side_effects import _SUMMARY_REPLY

_CHAT_PATH = "/openai/v1/chat/completions"
_ALIAS = "golden/openai-chat"

_CALLS = ["plugin_calls"]

#: $1 per thousand tokens either way, priced as a public endpoint.
_PRICED: dict[str, Any] = {
    "extra_meta": {"pricing": {"input_price_per_1k": 1, "output_price_per_1k": 1}},
    "public_endpoint": True,
}

#: A deployment-provided hosted model, priced at $1 per thousand tokens.
_HOSTED_MODEL: dict[str, Any] = {
    "extra_meta": {
        "hosted": True,
        "pricing": {"input_price_per_1k": 1, "output_price_per_1k": 1},
    },
    "public_endpoint": True,
}

#: The hosted trial setup ``gf.gov.budget.hosted_trial`` records: a hosted
#: built-in model whose estimated cost passes the trial's $2 cap.
_TRIAL_OVER_CAP: dict[str, Any] = {
    "hosted": True,
    "subscription": {"status": "trialing"},
    "extra_meta": {"hosted": True, "pricing": {"price_per_1k": 100.0}},
}

#: A hosted trial request whose estimate sits between the free cap ($1) and
#: the trial cap ($2), so which subscription applies decides the outcome.
_TRIAL_BETWEEN_CAPS: dict[str, Any] = {
    "hosted": True,
    "subscription": {"status": "trialing"},
    "extra_meta": {"hosted": True, "pricing": {"price_per_1k": 12.0}},
}

_GATEWAY_ROLE = {"role": "gateway"}


def _chat(content: str = "Say hello.", **extra: Any) -> RequestSpec:
    body: dict[str, Any] = {
        "model": _ALIAS,
        "messages": [{"role": "user", "content": content}],
        **extra,
    }
    return RequestSpec(
        method="POST", path=_CHAT_PATH, headers=dict(_JSON_HEADERS), body=body
    )


def _replies(endpoint: str, *replies: UpstreamReply) -> Any:
    def script(upstream: UpstreamScript) -> None:
        upstream.push(endpoint, *replies)

    return script


def _ok_chat() -> Any:
    return _script_chat(_CHAT_REPLY)


def _no_upstream(_upstream: UpstreamScript) -> None:
    """The case must be refused before anything is dispatched."""


def _seed(plugin: dict[str, Any] | None, **fields: Any) -> SeedSpec:
    observe = list(fields.pop("observe", []))
    if plugin is not None and "plugin_calls" not in observe:
        observe = [*observe, *_CALLS]
    return SeedSpec(plugin=plugin, observe=observe, **fields)


def _hosted_spend(**modes: Any) -> dict[str, Any]:
    return {"services": {"hosted_spend": dict(modes)}}


# ---------------------------------------------------------------------------
# G8 / E7: hosted metering
# ---------------------------------------------------------------------------

_HOSTED_CASES = [
    FixtureCase(
        id="gf.gov.hosted.no_plugin",
        matrix_rows=["G8"],
        description=(
            "Synthetic. A hosted instance and a deployment-provided hosted "
            "model, with no plugin registered: core has no meter to ask, so "
            "the call runs unmetered and is recorded as any other. The "
            "estimate stays under the free hosted cap, which core enforces "
            "on its own."
        ),
        seed=SeedSpec(hosted=True, **_HOSTED_MODEL),
        request=_chat(max_tokens=10),
        script=_ok_chat(),
    ),
    FixtureCase(
        id="gf.gov.hosted.reserve_litellm",
        matrix_rows=["G8"],
        description=(
            "Synthetic. An Anthropic-route request to a Claude model on an "
            "API key, which goes through LiteLLM. The meter refuses the call "
            "with the tariff error core builds for it "
            "(`hosted_tariff_unconfigured_error`, OpenAI-shaped by default), "
            "and the client gets it in the Anthropic envelope: a terminal "
            "503 that is not retried, and nothing is dispatched. Core asks "
            "the meter about every call; it does not decide itself which "
            "models are hosted."
        ),
        seed=_seed(
            _hosted_spend(prepare="refuse_tariff"), **_API_SEED, **_HOSTED_MODEL
        ),
        request=_post(messages_body(_API_ALIAS)),
        script=script_messages(_API_IDENTIFIER),
    ),
    FixtureCase(
        id="gf.gov.hosted.reserve_native",
        matrix_rows=["G8"],
        description=(
            "Synthetic. The meter refuses a native Responses call with a 402 "
            "credit error. The plugin's error reaches the client unchanged "
            "and is not retried; nothing is dispatched."
        ),
        seed=_seed(_hosted_spend(prepare_native="refuse_credit"), **_HOSTED_MODEL),
        request=_request(_body()),
        script=_script_pairs(("/responses", _json({"unused": True}))),
    ),
    FixtureCase(
        id="gf.gov.hosted.guard_unmetered_refusal",
        matrix_rows=["G8"],
        description=(
            "Synthetic. The Claude subscription passthrough has no metered "
            "adapter, so core asks the meter's `guard_unmetered` instead, "
            "and the guard refuses with the tariff error. Nothing is "
            "dispatched."
        ),
        seed=_seed(_hosted_spend(guard_unmetered="refuse_tariff"), **_SUB_SEED),
        request=_post(messages_body(_CLAUDE_ALIAS)),
        script=_no_upstream,
    ),
    FixtureCase(
        id="gf.plugin.hosted.prepare_litellm",
        matrix_rows=["E7"],
        description=(
            "Synthetic. A passing meter on a call the upstream fails once "
            "with a 502: `prepare` and `invoke` run once per attempt, with "
            "the account, the model's alias and the LiteLLM kwargs core "
            "hands over."
        ),
        seed=_seed(_hosted_spend(prepare="pass"), **_HOSTED_MODEL),
        request=_chat(max_tokens=10),
        script=_replies(
            "/chat/completions",
            UpstreamReply(status=502, body={"error": {"message": "bad gateway"}}),
            UpstreamReply(status=200, body=_CHAT_REPLY),
        ),
    ),
    FixtureCase(
        id="gf.plugin.hosted.prepare_native",
        matrix_rows=["E7"],
        description=(
            "Synthetic. A streamed native Responses call: `prepare_native` "
            "with the body and upstream URL, then `observe` on "
            "`response.created` and on the terminal event, then `finish`. "
            "The stream path never calls `invoke`."
        ),
        seed=_seed(_hosted_spend(prepare_native="pass"), **_HOSTED_MODEL),
        request=_request(_body(), stream=True),
        script=_script_pairs(("/responses", _sse(_native_stream("gpt-4o-mini")))),
    ),
    FixtureCase(
        id="gf.plugin.hosted.guard_unmetered",
        matrix_rows=["E7"],
        description=(
            "Synthetic. A passing guard on the Claude subscription "
            "passthrough, which the upstream overloads once (529). The guard "
            "is asked once, before the passthrough's retry loop; the retry "
            "succeeds."
        ),
        seed=_seed(_hosted_spend(guard_unmetered="pass"), **_SUB_SEED),
        request=_post(messages_body(_CLAUDE_ALIAS)),
        script=_replies(
            "/messages",
            UpstreamReply(
                status=529,
                body={
                    "type": "error",
                    "error": {"type": "overloaded_error", "message": "Overloaded"},
                },
            ),
            UpstreamReply(status=200, body=anthropic_reply(_SUB_IDENTIFIER)),
        ),
    ),
    FixtureCase(
        id="gf.plugin.hosted.selectable_api_only",
        matrix_rows=["E7"],
        description=(
            "Synthetic. The meter says the hosted model is not selectable. "
            "That answer only shapes the API's model pickers: the gateway's "
            "own model list neither asks nor hides the model."
        ),
        seed=_seed(_hosted_spend(selectable=False), hosted=True, **_HOSTED_MODEL),
        request=RequestSpec(
            method="GET", path="/openai/v1/models", headers=dict(_JSON_HEADERS)
        ),
    ),
]

# ---------------------------------------------------------------------------
# E6: entitlement_enforcement
# ---------------------------------------------------------------------------


def _entitlement(mode: str) -> dict[str, Any]:
    return {"services": {"entitlement_enforcement": mode}}


_ENTITLEMENT_CASES = [
    FixtureCase(
        id="gf.plugin.entitlement.enabled",
        matrix_rows=["E6"],
        description=(
            "Synthetic. The `gf.gov.budget.hosted_trial` setup with an "
            "entitlement service that enforces for this account: the trial's "
            "hosted cap applies, a 429."
        ),
        seed=_seed(_entitlement("enforce"), **_TRIAL_OVER_CAP),
        request=_chat(max_tokens=100),
        script=_ok_chat(),
    ),
    FixtureCase(
        id="gf.plugin.entitlement.disabled",
        matrix_rows=["E6"],
        description=(
            "Synthetic. The same request, with the service waiving "
            "enforcement for the account: core skips the hosted caps and the "
            "call runs."
        ),
        seed=_seed(_entitlement("waive"), **_TRIAL_OVER_CAP),
        request=_chat(max_tokens=100),
        script=_ok_chat(),
    ),
    FixtureCase(
        id="gf.plugin.entitlement.service_error_fallback",
        matrix_rows=["E6"],
        description=(
            "Synthetic. The service raises. Core falls back to the "
            "deployment's own switch (`BILLING_ENFORCE_ENTITLEMENTS`, on), "
            "so the cap applies as if the service had said yes."
        ),
        seed=_seed(_entitlement("raise"), **_TRIAL_OVER_CAP),
        request=_chat(max_tokens=100),
        script=_ok_chat(),
    ),
]

# ---------------------------------------------------------------------------
# E2-E5: account hooks H4-H7
# ---------------------------------------------------------------------------

_HOOK_CASES = [
    FixtureCase(
        id="gf.plugin.h4.allow_default",
        matrix_rows=["E2"],
        description=(
            "Synthetic. A registered authorizer that allows everything: it is "
            "asked `model:invoke` about the model, and the call runs as it "
            "would without one."
        ),
        seed=_seed({"hooks": {"authorizer": {"deny": []}}}),
        request=_chat(),
        script=_ok_chat(),
    ),
    FixtureCase(
        id="gf.plugin.h4.deny_model",
        matrix_rows=["E2"],
        description=(
            "Synthetic. The authorizer denies the requested model. The "
            "gateway treats it as not configured for the caller: nothing is "
            "dispatched and no usage row is written."
        ),
        seed=_seed({"hooks": {"authorizer": {"deny": [_ALIAS]}}}),
        request=_chat(),
        script=_ok_chat(),
    ),
    FixtureCase(
        id="gf.plugin.h5.extra_policy_deny",
        matrix_rows=["E3"],
        description=(
            "Synthetic. The H5 budget extension adds a $0.001 monthly policy "
            "on the request's own account, which has no policy of its own. "
            "The estimate passes it, so the gateway refuses with its budget "
            "429 and writes no usage row."
        ),
        seed=_seed(
            {
                "hooks": {
                    "budget_extension": {
                        "extra_policy": {"period": "monthly", "hard_limit_usd": 0.001}
                    }
                }
            },
            **_PRICED,
        ),
        request=_chat(max_tokens=10),
        script=_ok_chat(),
    ),
    FixtureCase(
        id="gf.plugin.h5.budget_enforcer_override",
        matrix_rows=["E3"],
        description=(
            "Synthetic. The plugin overrides `get_budget_enforcer` with one "
            'that raises the legacy 403 "budget exceeded". Core renders '
            "every budget denial as its 429 contract, whoever raised it."
        ),
        seed=_seed({"dependencies": {"get_budget_enforcer": "deny_budget"}}),
        request=_chat(),
        script=_ok_chat(),
    ),
    FixtureCase(
        id="gf.plugin.h6.ancestor_halt",
        matrix_rows=["E4"],
        description=(
            "Synthetic. The plugin's H6 halt ancestry reports `gateway` "
            "halted on an ancestor account. The account has no halt row of "
            "its own, and the gateway refuses as for its own halt."
        ),
        seed=_seed({"hooks": {"halt_ancestry": ["gateway"]}}),
        request=_chat(),
        script=_ok_chat(),
    ),
    FixtureCase(
        id="gf.plugin.h6.no_hook",
        matrix_rows=["E4"],
        description=(
            "Synthetic. A plugin that registers no halt ancestry: core reads "
            "only the account's own halts, so the call runs."
        ),
        seed=_seed({}),
        request=_chat(),
        script=_ok_chat(),
    ),
    FixtureCase(
        id="gf.plugin.h7.billing_account",
        matrix_rows=["E5"],
        description=(
            "Synthetic. A trialing hosted account whose H7 resolver bills it "
            "to an account with no subscription. Core reads that account's "
            "subscription, finds none and applies the free hosted cap ($1) "
            "instead of the trial's ($2), which this estimate passes."
        ),
        seed=_seed({"hooks": {"billing_account": "unknown"}}, **_TRIAL_BETWEEN_CAPS),
        request=_chat(max_tokens=100),
        script=_ok_chat(),
    ),
    FixtureCase(
        id="gf.plugin.h7.no_hook",
        matrix_rows=["E5"],
        description=(
            "Synthetic. The same account and request with no resolver: the "
            "account's own trial applies, its cap holds the estimate, and "
            "the call runs."
        ),
        seed=_seed({}, **_TRIAL_BETWEEN_CAPS),
        request=_chat(max_tokens=100),
        script=_ok_chat(),
    ),
]

# ---------------------------------------------------------------------------
# E8 / E9: services the API calls about gateway sessions
# ---------------------------------------------------------------------------

#: The session's opening request, sent through the gateway first.
_OPENING = RequestSpec(
    method="POST",
    path=_CHAT_PATH,
    headers=dict(_JSON_HEADERS),
    body=dict(_CHAT_BODY),
)

#: A pinned session whose harness reported its opening prompt: gateway
#: traffic alone carries none, so core would offer no session for a title.
_SESSION_SEED: dict[str, Any] = {
    "runtime_session": {
        "ended": False,
        "opening_prompt": "Fix the flaky login test in the example app.",
    },
    "key": {"runtime_session": True},
}

_LIST_SESSIONS = RequestSpec(
    method="GET", path="/api/v1/runtime-sessions", headers=dict(_JSON_HEADERS)
)

#: The analysis call's reply: one suggestion, as the JSON core parses.
_ANALYSIS_REPLY: dict[str, Any] = json.loads(json.dumps(_SUMMARY_REPLY))
_ANALYSIS_REPLY["choices"][0]["message"]["content"] = json.dumps(
    {
        "suggestions": [
            {
                "id": "trim-greeting",
                "title": "Skip the greeting turn",
                "description": "The opening turn only greets; start with the task.",
                "expected_savings_tokens": 20,
                "confidence": "low",
            }
        ]
    }
)


def _session_replies(*after: dict[str, Any]) -> Any:
    """The opening call, the session summary it triggers, then ``after``."""
    return _replies(
        "/chat/completions",
        UpstreamReply(status=200, body=_CHAT_REPLY),
        UpstreamReply(status=200, body=_SUMMARY_REPLY),
        *(UpstreamReply(status=200, body=body) for body in after),
    )


def _optimize() -> RequestSpec:
    return RequestSpec(
        method="POST",
        path=(
            "/api/v1/billing/cost/runtime-sessions/"
            f"{RUNTIME_SESSION_PLACEHOLDER}/optimizations"
        ),
        headers=dict(_JSON_HEADERS),
        body={"model_id": MODEL_PLACEHOLDER, "regenerate": True},
    )


_SESSION_CASES = [
    FixtureCase(
        id="gf.plugin.title_scheduler.absent",
        matrix_rows=["E8"],
        description=(
            "Synthetic. A plugin without a `session_title_scheduler`. "
            "Listing sessions after the opening request reserves no title "
            "generation: the session keeps the opening-prompt title core "
            "derives."
        ),
        seed=_seed({}, observe=["session_titles"], **_SESSION_SEED),
        prelude=[_OPENING],
        request=_LIST_SESSIONS,
        script=_session_replies(),
    ),
    FixtureCase(
        id="gf.plugin.title_scheduler.admit",
        matrix_rows=["E8"],
        description=(
            "Synthetic. The same, with a scheduler: listing reserves one "
            "title generation for the untitled session "
            "(`title_request_count` 0) and hands the plugin the account and "
            "the session id. Generating the title is the plugin's work."
        ),
        seed=_seed(
            {"services": {"session_title_scheduler": "record"}},
            observe=["session_titles"],
            **_SESSION_SEED,
        ),
        prelude=[_OPENING],
        request=_LIST_SESSIONS,
        script=_session_replies(),
    ),
    FixtureCase(
        id="gf.side.summary.oss_core",
        matrix_rows=["E8", "E10"],
        description=(
            "Synthetic. No plugin at all. The session list shows the summary "
            "core wrote after the opening request and the title core falls "
            "back to, and no title generation is reserved."
        ),
        seed=SeedSpec(observe=["session_titles"], **_SESSION_SEED),
        prelude=[_OPENING],
        request=_LIST_SESSIONS,
        script=_session_replies(),
    ),
    FixtureCase(
        id="gf.plugin.analysis_authorizer.allow",
        matrix_rows=["E9"],
        description=(
            "Synthetic. Session optimization on the account's model, with an "
            "authorizer that allows it: it is asked once with the feature "
            "`session_optimization`, and the analysis call goes upstream."
        ),
        seed=_seed(
            {"services": {"analysis_model_authorizer": "allow"}}, **_SESSION_SEED
        ),
        prelude=[_OPENING],
        request=_optimize(),
        script=_session_replies(_ANALYSIS_REPLY),
    ),
    FixtureCase(
        id="gf.plugin.analysis_authorizer.deny",
        matrix_rows=["E9"],
        description=(
            "Synthetic. The authorizer refuses with a 402. Its error is the "
            "response, and no analysis call goes upstream."
        ),
        seed=_seed(
            {"services": {"analysis_model_authorizer": "deny"}}, **_SESSION_SEED
        ),
        prelude=[_OPENING],
        request=_optimize(),
        script=_session_replies(_ANALYSIS_REPLY),
    ),
]

# ---------------------------------------------------------------------------
# E10: parity without a plugin
# ---------------------------------------------------------------------------

#: The fixture this one must equal, except for its seed.
CORE_PARITY_BASELINE = "gf.openai.chat.nonstream.text"

_PARITY_CASES = [
    FixtureCase(
        id="gf.plugin.absent.core_parity",
        matrix_rows=["E10"],
        description=(
            "Synthetic. A plugin that registers nothing, sent the request of "
            f"`{CORE_PARITY_BASELINE}`. The response, the upstream request "
            "and the usage row must equal that fixture's; the coverage test "
            "asserts it."
        ),
        seed=SeedSpec(plugin={}),
        request=RequestSpec(
            method="POST",
            path=_CHAT_PATH,
            headers=dict(_JSON_HEADERS),
            body=dict(_CHAT_BODY),
        ),
        script=_ok_chat(),
    ),
]

# ---------------------------------------------------------------------------
# E1 / G10: a gateway-role process
# ---------------------------------------------------------------------------

_GATEWAY_CASES = [
    FixtureCase(
        id="gf.plugin.dependency_override",
        matrix_rows=["E1"],
        description=(
            "Synthetic. A gateway-role process installs the plugin's "
            "`get_budget_enforcer` override, and the gateway's budget check "
            "asks it before dispatching. It delegates to the core enforcer "
            "and the call runs."
        ),
        seed=_seed(
            {**_GATEWAY_ROLE, "dependencies": {"get_budget_enforcer": "record"}}
        ),
        request=_chat(),
        script=_ok_chat(),
    ),
    FixtureCase(
        id="gf.gov.plugin_dependency_override",
        matrix_rows=["G10"],
        description=(
            "Synthetic. The installed override denies with the legacy 403 "
            "budget error: the client gets the core 429 budget contract, and "
            "nothing is dispatched."
        ),
        seed=_seed(
            {**_GATEWAY_ROLE, "dependencies": {"get_budget_enforcer": "deny_budget"}}
        ),
        request=_chat(),
        script=_ok_chat(),
    ),
    FixtureCase(
        id="gf.plugin.middleware_install",
        matrix_rows=["E1"],
        description=(
            "Synthetic. A gateway-role process installs the plugin's request "
            "guard: it sees the request on its way in and the status on its "
            "way out."
        ),
        seed=_seed({**_GATEWAY_ROLE, "middleware": "record"}),
        request=_chat(),
        script=_ok_chat(),
    ),
    FixtureCase(
        id="gf.gov.plugin_middleware",
        matrix_rows=["G10"],
        description=(
            "Synthetic. The guard answers 403 itself, before any route runs: "
            "no authentication, no usage row, nothing dispatched."
        ),
        seed=_seed({**_GATEWAY_ROLE, "middleware": "deny"}),
        request=_chat(),
        script=_ok_chat(),
    ),
    FixtureCase(
        id="gf.plugin.lifecycle.start_stop",
        matrix_rows=["E1"],
        description=(
            "Synthetic. Two plugins in a gateway-role process: started in "
            "registration order before the first request is served, stopped "
            "in reverse after the last."
        ),
        seed=_seed({**_GATEWAY_ROLE, "plugins": ["golden-second"]}),
        request=_chat(),
        script=_ok_chat(),
    ),
    FixtureCase(
        id="gf.plugin.lifecycle.startup_failure",
        matrix_rows=["E1"],
        description=(
            "Synthetic. The second of three plugins fails to start. The "
            "failure is the startup's own exception, the third plugin is "
            "never started, and every plugin that was started, including "
            "the one that failed, is stopped in reverse. No request is "
            "served."
        ),
        seed=_seed(
            {
                **_GATEWAY_ROLE,
                "plugins": ["golden-second", "golden-third"],
                "fail_startup": "golden-second",
            }
        ),
        request=_chat(),
        script=_no_upstream,
    ),
    FixtureCase(
        id="gf.gov.plugin_startup_failure",
        matrix_rows=["G10"],
        description=(
            "Synthetic. The only plugin cannot initialize the governance it "
            "provides. The gateway refuses to start rather than serve "
            "ungoverned traffic."
        ),
        seed=_seed({**_GATEWAY_ROLE, "fail_startup": "golden-stub"}),
        request=_chat(),
        script=_no_upstream,
    ),
]


PLUGIN_CASES: list[FixtureCase] = [
    *_HOSTED_CASES,
    *_ENTITLEMENT_CASES,
    *_HOOK_CASES,
    *_SESSION_CASES,
    *_PARITY_CASES,
    *_GATEWAY_CASES,
]
