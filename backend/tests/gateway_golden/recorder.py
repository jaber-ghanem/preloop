"""Drive one fixture case end to end and produce its recorded document.

Recording and replaying share this code path on purpose. ``record_case``
always produces a live ``Fixture``; the caller either writes it to disk
(``PRELOOP_RECORD_GATEWAY_GOLDEN=1``) or compares it against the stored one.
A fixture can therefore never describe an interaction the recorder is unable
to reproduce, which is the usual way a golden corpus rots.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Callable

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from . import effects
from .corpus import (
    REQUEST_HEADER_ALLOWLIST,
    Fixture,
    filter_headers,
)
from .normalize import Normalizer
from .runner import GoldenRunner, RunnerScript
from .sse import frames_to_json, parse_sse
from .upstream import GoldenUpstream, GoldenWsUpstream, UpstreamScript, WsScript

#: Opt-in switch. Absent, the suite replays and asserts.
RECORD_ENV_VAR = "PRELOOP_RECORD_GATEWAY_GOLDEN"

#: Stand-in written to the fixture in place of ``Bearer <token>``.
BEARER_PLACEHOLDER = "<bearer:api_key>"

#: Stand-in for the bare token, for headers such as Anthropic ``x-api-key``.
TOKEN_PLACEHOLDER = "<token:api_key>"

#: Stand-in for a signed ``X-Preloop-Execution`` marker.
MARKER_PLACEHOLDER = "<marker:execution>"

#: Stand-in for a trusted-upstream key's ``x-preloop-upstream-secret``.
UPSTREAM_SECRET_PLACEHOLDER = "<secret:upstream>"

#: Stand-in for the signed ``X-Preloop-Claude-Org`` connection header.
CLAUDE_ORG_PLACEHOLDER = "<header:claude_org>"

#: Stand-in, inside a request body, for the ``encrypted_content`` of a
#: DeepSeek reasoning item the gateway minted on an earlier turn.
REASONING_PLACEHOLDER = "<reasoning:deepseek>"


#: Stand-ins, in an API route's path or body, for the primary model's id and
#: the seeded runtime session's id.
MODEL_PLACEHOLDER = "<model:primary>"
RUNTIME_SESSION_PLACEHOLDER = "<runtime_session:pinned>"


def recording_enabled() -> bool:
    """Return whether fixtures should be (re)written this run."""
    return os.getenv(RECORD_ENV_VAR, "").strip().lower() in {"1", "true", "yes"}


@dataclass
class SeedSpec:
    """How to set the account up before the request.

    The first six attributes describe the primary model and key and are
    always written. Every attribute after them is optional, is written only
    when set, and is resolved by ``seeding.seed_case`` through
    ``preloop.models.crud``. A fixture's ``seed`` block is therefore complete
    data: a reader in another language rebuilds the same state from it
    without this module.

    Attributes:
        alias: Gateway alias the request resolves through. Empty means the
            model carries no ``model_alias`` and the gateway derives one.
        provider_name: Provider the model routes to.
        model_identifier: Upstream model name.
        gateway_meta: Extra ``meta_data.gateway`` keys, e.g. ``responses_api``.
        principal: ``runtime_principal`` block on the minted key.
        point_at_upstream: Whether to seed the loopback base URL as the
            model's ``api_endpoint``. False for cases that must not dispatch.
        extra_meta: Extra top-level ``meta_data`` keys on the primary model.
        credential: How the primary model's secret is stored: ``api_key``
            (default), ``claude_oauth`` (principal-bound subscription),
            ``claude_oauth_expired`` (the same, with an expired access token
            and a refresh token, so the first call refreshes it),
            ``codex_oauth`` (a ChatGPT subscription for ``openai-codex``
            models, principal-bound, with a ChatGPT account id),
            ``json_secret`` (``credential_json`` stored as the key, as an
            imported AWS credential is) or ``none`` (no stored secret, for
            ambient and Entra ID credentials).
        credential_json: The JSON object ``json_secret`` stores. A value
            written ``<secret:NAME>`` is a synthetic secret
            (``seeding.SYNTHETIC_SECRETS``): the fixture holds only the
            placeholder, and the value is masked wherever it is forwarded.
        model_parameters: The primary model's ``model_parameters`` column
            (saved OpenRouter routing policy, output caps, sampling).
        models: Further models, each a mapping with the primary model's keys
            (``alias``, ``provider_name``, ``model_identifier``,
            ``gateway_meta``, ``extra_meta``, ``credential``,
            ``point_at_upstream``).
        agents: Managed agents: ``name`` (seed-local handle),
            ``agent_kind``, ``lifecycle_state``, ``owned`` (owner is the
            test user), ``owner: "other_user"`` (owner is a second user, not
            the key's creator).
        bindings: ``{"agent": name, "alias": alias}`` model bindings.
        flow_execution: ``{"status": ..., "model": alias}`` for one flow and
            execution; ``model`` sets the flow's ``ai_model_id``.
        owner_flow_use: Aliases whose subscription the owner opts into flows.
        runtime_session: ``{"ended": bool}`` for one custom runtime session.
        key: State of the request's API key: ``scopes``, ``context``,
            ``agent`` (bind to a seeded agent), ``flow_principal`` (bind to
            the flow execution), ``runtime_session`` (pin to the session),
            ``restricted_runtime``, ``expired``, ``deactivated``,
            ``cross_account``, ``allowed_models`` (api-key governance scope),
            ``trusted_upstream`` (``{"secret": bool, "per_subject_budget":
            {...}, "scope": bool}``: scope ``model_gateway:trusted_upstream``
            unless ``scope`` is false, optionally a stored upstream secret
            substituted for ``<secret:upstream>``).
        bearer: Which credential the bearer placeholders carry:
            ``runtime_key`` (default), ``oauth_mcp``, ``paired_chat``,
            ``seat`` (a Claude subscription token, see ``claude_org``) or
            ``idp`` (a customer IdP JWT, see ``idp``).
        oauth_mcp: ``{"state": "valid" | "revoked" | "expired"}``.
        paired_chat: ``{"method": ..., "path": ...}`` route scope of a
            paired-chat user token.
        marker: ``valid`` or ``forged`` execution marker for the flow
            execution, substituted for ``<marker:execution>``.
        claude_org: A connected Claude organization,
            ``{"organization_uuid": ...}``, with its binding key. The signed
            connection header is substituted for ``<header:claude_org>``; the
            seat's profile is whatever the case scripts the loopback
            ``/api/oauth/profile`` endpoint to answer.
        idp: A customer identity provider bound to the request key:
            ``{"token": "valid" | "wrong_audience" | "foreign_key",
            "issuer_down": bool}``.
        anthropic_hosts: ``loopback`` points every fixed Anthropic URL (the
            subscription passthrough base, the Claude-family probe, the OAuth
            profile and token endpoints) at the upstream root.
        responses_absent: Remember, before the request, that the primary
            model's base URL has no ``/responses`` endpoint, as an earlier
            404/405/501 would have.
        deepseek_hosts: ``loopback`` adds the loopback host to the hosts the
            gateway treats as DeepSeek's own API (``reasoning_effort``
            forwarding, JSON-mode-only ``response_format``).
        deepseek_reasoning: ``{"item_id", "reasoning_content", "call_ids",
            "assistant_text"}``: an encrypted reasoning item minted for the
            primary model, as the gateway would have returned it on a
            previous turn. Its ``encrypted_content`` is substituted for
            ``<reasoning:deepseek>`` in the request body.
        azure_entra: ``ok`` replaces the Azure identity chain with one that
            issues a fixed Entra ID token; ``fail`` with one that cannot
            issue any.
        bedrock_ambient: ``bearer`` puts a Bedrock API key in the process
            environment (``AWS_BEARER_TOKEN_BEDROCK``), the ambient
            credential a pod would carry.
        qwen_hosts: ``loopback`` admits the loopback host as a DashScope /
            Model Studio endpoint, which ``qwen`` models must otherwise use.
        endpoint_cidrs: Replaces ``MODEL_ENDPOINT_ALLOWED_CIDRS`` after
            seeding, so a model stored under the test allowance is
            dispatched under this one.
        upstream_tls: ``custom_ca`` points the models at the upstream's
            HTTPS listener and trusts its CA through ``SSL_CERT_FILE``.
        opencode_zen: ``loopback`` makes the upstream base the OpenCode Zen
            endpoint the gateway forwards client identity headers to.
        runner: ``{"state": "online" | "deleted"}`` makes the primary model
            runner-bound (``endpoint_type: runner``, no credential), served
            through the fake NATS hop in ``gateway_golden.runner``. ``deleted``
            removes the runner afterwards, which clears the model's
            ``runner_id`` as deleting a runner does.
        notes: Pending operator notes, each ``{"note_id", "body", "author",
            "target": "agent:NAME" | "session"}``.
        codex_hosts: ``loopback`` points the ChatGPT Codex backend (HTTP
            Responses, the Responses WebSocket, the model catalog, the token
            endpoint) at the loopback upstreams.
        halt: ``{"scopes": [...], "reason": str}``: the account's active
            ``account_halt`` rows (matrix G1).
        halt_ancestry: Scopes a registered H6 ``HaltAncestry`` reports as
            halted for this account, with no halt row of its own.
        budget_policies: ``BudgetPolicy`` rows, each ``{"subject":
            "account" | "user" | "api_key" | "agent_owner:NAME", "period": ...,
            "hard_limit_usd":
            float, "spend_usd": float}``; ``spend_usd`` seeds the matching
            spend bucket.
        prior_usage: Usage rows already written for the flow execution
            (``status_code``, ``error_class``, ``total_tokens``,
            ``fingerprint``). They are inputs, so the side-effect projection
            leaves them out.
        subscription: ``{"status": "trialing"}``: the account's subscription.
        policy_unavailable: Make the content-policy rule load fail, as a
            database timeout does.
        hosted: Run as a hosted instance (``PRELOOP_HOSTED``) with no
            plugin registered.
        public_endpoint: Price the loopback upstream as a public provider
            endpoint. A private or loopback ``api_endpoint`` counts as local
            inference and is priced at $0, which would make every model
            "priced"; the gateway must keep that rule (matrix S2).
        price_override: One account ``model_price_overrides`` row for the
            primary model: ``input_price_per_1k``, ``output_price_per_1k``
            and optionally the cache prices (matrix S2).
        credential_rejected: ``auth`` marks the primary model's secret as
            already rejected by its upstream (the verdict a success clears).
        principal_sessions: Runtime sessions the key's principal already
            has, each ``{"source_id", "last_activity_at"}`` with a fixed ISO
            timestamp, so an idle generation's id is stable (matrix S3).
        fault: A failure injected where the wire cannot cause it:
            ``db_pool_timeout`` (the database pool is exhausted when the
            gateway authenticates), ``translation_error`` (LiteLLM's
            parameter mapping raises a local ``TypeError``) or
            ``response_policy_timeout`` (the request-side content-policy
            rules load; the response gate's load times out) or
            ``otlp_export_failure`` (mapping a usage row onto span
            attributes raises inside the OTLP exporter). The fixture
            states it so a replayer injects the same fault (matrix R14, P14).
        prompt_secrets: Names of ``seeding.SYNTHETIC_SECRETS`` sent inside
            the request body as ``<secret:NAME>``. The live value is masked
            back to the placeholder wherever it is recorded, so a fixture
            shows it in clear exactly where the gateway did not redact it.
        account_meta: Keys merged into ``Account.meta_data``, such as
            ``model_io_rules``.
        settings: ``preloop.config.settings`` overrides for the request.
        observe: Extra side-effect tables to project: ``ai_model``,
            ``model_binding``, ``gateway_subject``, ``audit_log``,
            ``model_secret``, ``usage_details`` (more usage ``meta_data``
            keys), ``upstream_user_agent`` (keep the forwarded
            ``user-agent`` header), ``recorded_payload`` (the response
            payload the gateway hands to usage recording, events and
            indexing), ``accounting_meta`` (the pricing, fingerprint and
            usage-warning ``meta_data`` keys), ``budget_spend`` (the spend
            buckets), ``quota_readings`` and ``credential_effects`` and
            ``unpriced_alert`` and ``session_events`` and ``gateway_alerts``
            (what the background writers are handed), ``gateway_audit`` (the
            gateway's audit rows in full), ``session_activity`` and
            ``execution_logs`` (activity and tool evidence),
            ``realtime_events`` (everything handed to the NATS publisher),
            ``index_documents`` and ``search_chunks`` (search indexing),
            ``session_summary`` (each session's summary outcome),
            ``otlp_spans`` (OTLP spans, exported to memory),
            ``plugin_calls`` (every call into the stub plugin, see
            ``plugin``), ``session_titles`` (each session's title and
            title admission count) and ``client_version_log`` (the
            ``/version`` check-in rows).
        plugin: A stub extension plugin, described in
            ``gateway_golden.plugins``: its services, account hooks,
            dependency override, middleware and lifecycle. ``role:
            gateway`` runs the case on a gateway-role app.
        governance: Subject-governance blocks at any scope, each
            ``{"scope": "key" | "agent:NAME" | "flow", "config": {...}}``
            with the per-subject keys (``allowed_models``,
            ``context_optimization``, ``tool_enabled_overrides``), stored
            through ``subject_governance.set_subject_governance`` after
            ``account_meta`` (matrix F6).
        role: ``gateway`` runs the case on a gateway-role app
            (``PRELOOP_SERVICE_ROLE=gateway``, lifespan started) with no
            plugin; a ``plugin`` with ``role: gateway`` does the same.
        probe: State only the probe routes read (matrix R12, R13):
            ``plugin_status`` (``{"token": str, "workers": [...]}``, the
            operator credential and the process records in the fleet status
            bucket, each written with a fresh ``updated_at``) and
            ``cli_releases`` (``[[version, default_channel], ...]``, the
            published CLI releases ``/version`` selects from) and ``env``
            (the deploy-time variables ``/version`` reads: ``PRELOOP_URL``
            and the native-app update contracts). ``warm_engines`` creates
            the request and auth database engines first, as a pod that has
            served a request has them, so the pool report is stable. The
            server's own version is written ``<server-version>``.
    """

    alias: str = "golden/openai-chat"
    provider_name: str = "openai"
    model_identifier: str = "gpt-4o-mini"
    gateway_meta: dict[str, Any] = field(default_factory=dict)
    principal: dict[str, Any] | None = None
    point_at_upstream: bool = True
    extra_meta: dict[str, Any] = field(default_factory=dict)
    credential: str = "api_key"
    credential_json: dict[str, Any] | None = None
    model_parameters: dict[str, Any] | None = None
    models: list[dict[str, Any]] = field(default_factory=list)
    agents: list[dict[str, Any]] = field(default_factory=list)
    bindings: list[dict[str, str]] = field(default_factory=list)
    flow_execution: dict[str, Any] | None = None
    owner_flow_use: list[str] = field(default_factory=list)
    runtime_session: dict[str, Any] | None = None
    key: dict[str, Any] = field(default_factory=dict)
    bearer: str = "runtime_key"
    oauth_mcp: dict[str, Any] | None = None
    paired_chat: dict[str, Any] | None = None
    marker: str | None = None
    claude_org: dict[str, Any] | None = None
    idp: dict[str, Any] | None = None
    anthropic_hosts: str | None = None
    responses_absent: bool = False
    deepseek_hosts: str | None = None
    deepseek_reasoning: dict[str, Any] | None = None
    azure_entra: str | None = None
    bedrock_ambient: str | None = None
    qwen_hosts: str | None = None
    endpoint_cidrs: str | None = None
    upstream_tls: str | None = None
    opencode_zen: str | None = None
    codex_hosts: str | None = None
    runner: dict[str, Any] | None = None
    notes: list[dict[str, Any]] = field(default_factory=list)
    halt: dict[str, Any] | None = None
    halt_ancestry: list[str] = field(default_factory=list)
    budget_policies: list[dict[str, Any]] = field(default_factory=list)
    prior_usage: list[dict[str, Any]] = field(default_factory=list)
    subscription: dict[str, Any] | None = None
    policy_unavailable: bool = False
    hosted: bool = False
    public_endpoint: bool = False
    price_override: dict[str, Any] | None = None
    credential_rejected: str | None = None
    principal_sessions: list[dict[str, Any]] = field(default_factory=list)
    fault: str | None = None
    prompt_secrets: list[str] = field(default_factory=list)
    account_meta: dict[str, Any] = field(default_factory=dict)
    settings: dict[str, Any] = field(default_factory=dict)
    observe: list[str] = field(default_factory=list)
    plugin: dict[str, Any] | None = None
    governance: list[dict[str, Any]] = field(default_factory=list)
    role: str | None = None
    probe: dict[str, Any] | None = None

    def to_json(self) -> dict[str, Any]:
        """Return the fixture-file representation of this seed.

        Optional attributes left at their defaults are omitted, so adding one
        never rewrites a fixture that does not use it.
        """
        document: dict[str, Any] = {
            "alias": self.alias,
            "provider_name": self.provider_name,
            "model_identifier": self.model_identifier,
            "gateway_meta": self.gateway_meta,
            "principal": self.principal,
            "point_at_upstream": self.point_at_upstream,
        }
        defaults = SeedSpec()
        for name in _OPTIONAL_SEED_FIELDS:
            value = getattr(self, name)
            if value != getattr(defaults, name):
                document[name] = value
        return document


#: ``SeedSpec`` attributes written only when they differ from the default.
_OPTIONAL_SEED_FIELDS = (
    "extra_meta",
    "credential",
    "credential_json",
    "model_parameters",
    "models",
    "agents",
    "bindings",
    "flow_execution",
    "owner_flow_use",
    "runtime_session",
    "key",
    "bearer",
    "oauth_mcp",
    "paired_chat",
    "marker",
    "claude_org",
    "idp",
    "anthropic_hosts",
    "responses_absent",
    "deepseek_hosts",
    "deepseek_reasoning",
    "azure_entra",
    "bedrock_ambient",
    "qwen_hosts",
    "endpoint_cidrs",
    "upstream_tls",
    "opencode_zen",
    "codex_hosts",
    "runner",
    "notes",
    "halt",
    "halt_ancestry",
    "budget_policies",
    "prior_usage",
    "subscription",
    "policy_unavailable",
    "hosted",
    "public_endpoint",
    "price_override",
    "credential_rejected",
    "principal_sessions",
    "fault",
    "prompt_secrets",
    "account_meta",
    "settings",
    "observe",
    "plugin",
    "governance",
    "role",
    "probe",
)


@dataclass
class RequestSpec:
    """The client request to issue.

    ``headers`` is written to the fixture verbatim, so it carries
    ``<bearer:api_key>`` rather than a live token; the recorder substitutes
    the real credential only when sending.

    ``disconnect_after_frames`` makes a streaming client hang up early: ``0``
    closes the connection as soon as the response headers arrive, ``N``
    after the Nth complete SSE frame. Written only when set.
    """

    method: str
    path: str
    headers: dict[str, str] = field(default_factory=dict)
    body: Any = None
    stream: bool = False
    disconnect_after_frames: int | None = None

    def to_json(self) -> dict[str, Any]:
        """Return the fixture-file representation of this request."""
        document: dict[str, Any] = {
            "method": self.method,
            "path": self.path,
            "headers": dict(sorted(self.headers.items())),
            "body": self.body,
            "stream": self.stream,
        }
        if self.disconnect_after_frames is not None:
            document["disconnect_after_frames"] = self.disconnect_after_frames
        return document


@dataclass
class FixtureCase:
    """A complete recordable case.

    Attributes:
        id: The reserved ``gf.*`` id.
        matrix_rows: Matrix rows this case proves.
        description: What the case covers.
        seed: Account/model setup.
        request: The client request.
        script: Callback that declares the upstream's scripted replies.
        prelude: Requests sent first, in order, with the same credentials. A
            retry, or a turn that depends on an earlier one, needs them.
        ws_script: Callback that declares the WebSocket upstream's
            handshake outcomes and per-frame events (the Codex socket).
        runner_script: Callback that declares the relay's replies to a
            runner-bound model's frames.
    """

    id: str
    matrix_rows: list[str]
    description: str
    seed: SeedSpec
    request: RequestSpec
    script: Callable[[UpstreamScript], None] = lambda _script: None
    prelude: list[RequestSpec] = field(default_factory=list)
    ws_script: Callable[[WsScript], None] = lambda _script: None
    runner_script: Callable[[RunnerScript], None] = lambda _script: None


def materialize_headers(
    headers: dict[str, str], substitutions: dict[str, str]
) -> dict[str, str]:
    """Replace placeholders with their live values for sending.

    Args:
        headers: Headers as written in the fixture.
        substitutions: Placeholder -> live value, from ``seeding.seed_case``.

    Returns:
        The headers to put on the wire.
    """
    materialized: dict[str, str] = {}
    for name, value in headers.items():
        for placeholder, live in substitutions.items():
            value = value.replace(placeholder, live)
        materialized[name] = value
    return materialized


def materialize_body(body: Any, substitutions: dict[str, str]) -> Any:
    """Replace placeholders inside a JSON request body for sending."""
    if isinstance(body, dict):
        return {k: materialize_body(v, substitutions) for k, v in body.items()}
    if isinstance(body, list):
        return [materialize_body(item, substitutions) for item in body]
    if isinstance(body, str):
        for placeholder, live in substitutions.items():
            body = body.replace(placeholder, live)
    return body


def record_case(
    case: FixtureCase,
    *,
    client: TestClient,
    db: Session,
    account_id: Any,
    substitutions: dict[str, str],
    upstream: GoldenUpstream,
    revision: str,
    asgi_spec_version: str,
    credentials: dict[str, str] | None = None,
    observe: dict[str, Any] | None = None,
    literals: dict[str, str] | None = None,
    ws_upstream: GoldenWsUpstream | None = None,
    runner: GoldenRunner | None = None,
) -> Fixture:
    """Issue the case's request and capture everything it touched.

    Args:
        case: The case to run.
        client: Test client bound to the real gateway app.
        db: Session owning the test transaction.
        account_id: Account the side-effect projection reads.
        substitutions: Placeholder -> live value for the request headers.
        upstream: The running loopback upstream, already scripted.
        revision: Source revision to stamp on the document.
        asgi_spec_version: Which streaming branch this client exercises.
        credentials: Secret value -> placeholder, applied to the headers
            the gateway forwarded upstream so no key material is written.
        observe: Extra side-effect projections, passed to
            ``effects.collect``.
        literals: Seed-minted value -> placeholder, for the normalizer.
        ws_upstream: The running loopback WebSocket upstream, if the case
            can reach one; its upgrades and frames are recorded when any
            happened.

    Returns:
        The recorded fixture, fully normalized.
    """
    normalizer = Normalizer(upstream_base_url=upstream.base_url, literals=literals)
    startup_error = getattr(client, "golden_startup_error", None)
    if startup_error is not None:
        return _record_refused_startup(
            case,
            startup_error,
            db=db,
            account_id=account_id,
            normalizer=normalizer,
            upstream=upstream,
            revision=revision,
            asgi_spec_version=asgi_spec_version,
            credentials=credentials or {},
            observe=observe,
        )
    prelude_requests: list[dict[str, Any]] = []
    for earlier in case.prelude:
        prelude_status, _headers, _body = _issue(
            client,
            earlier,
            materialize_body(earlier.path, substitutions),
            materialize_headers(earlier.headers, substitutions),
            materialize_body(earlier.body, substitutions),
        )
        prelude_requests.append(
            {"request": earlier.to_json(), "status": prelude_status}
        )
    sent_headers = materialize_headers(case.request.headers, substitutions)
    sent_body = materialize_body(case.request.body, substitutions)
    # The path too: Gemini clients may send the key as ``?key=``.
    sent_path = materialize_body(case.request.path, substitutions)
    status, headers, body_bytes = _issue(
        client, case.request, sent_path, sent_headers, sent_body
    )
    # A gateway-role app is stopped here, so the plugins' shutdown is part of
    # what the case records.
    close_lifespan = getattr(client, "golden_close_lifespan", None)
    if close_lifespan is not None:
        close_lifespan()

    gateway_response: dict[str, Any] = {
        "status": status,
        "headers": normalizer.normalize(filter_headers(headers)),
    }
    if _is_sse(headers):
        gateway_response["sse_frames"] = normalizer.normalize(
            frames_to_json(parse_sse(body_bytes))
        )
    else:
        gateway_response["body"] = normalizer.normalize(_decode(body_bytes))

    return Fixture(
        id=case.id,
        matrix_rows=list(case.matrix_rows),
        description=case.description,
        recorded_at_revision=revision,
        asgi_spec_version=asgi_spec_version,
        seed=case.seed.to_json(),
        client_request=case.request.to_json(),
        upstream_exchange=_capture_upstream(
            upstream,
            normalizer,
            credentials=credentials or {},
            keep_user_agent=bool((observe or {}).get("upstream_user_agent")),
            ws_upstream=ws_upstream,
            runner=runner,
        ),
        gateway_response=gateway_response,
        db_effects=normalizer.normalize(
            effects.collect(db, account_id, observe=observe)
        ),
        prelude_requests=prelude_requests,
    )


def _record_refused_startup(
    case: FixtureCase,
    error: BaseException,
    *,
    db: Session,
    account_id: Any,
    normalizer: Normalizer,
    upstream: GoldenUpstream,
    revision: str,
    asgi_spec_version: str,
    credentials: dict[str, str],
    observe: dict[str, Any] | None,
) -> Fixture:
    """Record a gateway whose plugin startup failed: nothing was served.

    The client request is written as the request a client would have sent,
    but it is never sent. ``gateway_response`` carries no status, only the
    exception the startup raised, which is what an ASGI server sees before it
    refuses to accept connections.
    """
    gateway_response = {
        "status": None,
        "headers": {},
        "body": None,
        "startup_error": {"type": type(error).__name__, "message": str(error)},
    }
    return Fixture(
        id=case.id,
        matrix_rows=list(case.matrix_rows),
        description=case.description,
        recorded_at_revision=revision,
        asgi_spec_version=asgi_spec_version,
        seed=case.seed.to_json(),
        client_request=case.request.to_json(),
        upstream_exchange=_capture_upstream(
            upstream, normalizer, credentials=credentials
        ),
        gateway_response=gateway_response,
        db_effects=normalizer.normalize(
            effects.collect(db, account_id, observe=observe)
        ),
    )


def _issue(
    client: TestClient,
    request: RequestSpec,
    path: str,
    headers: dict[str, str],
    body: Any,
) -> tuple[int, Any, bytes]:
    """Send the request, returning status, headers and the raw body."""
    if request.stream:
        with client.stream(
            request.method,
            path,
            headers=headers,
            json=body,
        ) as response:
            # Read raw bytes rather than ``.text`` so blank-line framing,
            # ``event:`` names and the terminal frame all survive.
            limit = request.disconnect_after_frames
            if limit is None:
                chunks = list(response.iter_bytes())
                return response.status_code, response.headers, b"".join(chunks)
            received = _read_frames(response, limit)
            # Leaving the ``with`` block closes an unfinished response, and
            # ``TestClient`` then cancels the app: the client has hung up.
            return response.status_code, response.headers, received
    response = client.request(request.method, path, headers=headers, json=body)
    return response.status_code, response.headers, response.content


def _read_frames(response: Any, limit: int) -> bytes:
    """Read whole SSE frames until ``limit`` of them have arrived.

    Bytes past the last counted frame are dropped, so the recorded body is
    exactly the frames the client saw before it disconnected.
    """
    if limit <= 0:
        return b""
    buffer = b""
    for chunk in response.iter_bytes():
        buffer += chunk.replace(b"\r\n", b"\n")
        if buffer.count(b"\n\n") >= limit:
            break
    frames = buffer.split(b"\n\n")
    return b"\n\n".join(frames[:limit]) + b"\n\n"


def _is_sse(headers: Any) -> bool:
    return "text/event-stream" in str(headers.get("content-type", "")).lower()


def _decode(body: bytes) -> Any:
    if not body:
        return None
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        return body.decode("utf-8", "replace")


def _capture_upstream(
    upstream: GoldenUpstream,
    normalizer: Normalizer,
    *,
    credentials: dict[str, str],
    keep_user_agent: bool = False,
    ws_upstream: GoldenWsUpstream | None = None,
    runner: GoldenRunner | None = None,
) -> dict[str, Any]:
    """Return the normalized record of what the gateway forwarded.

    Which credential the gateway chose is contract (matrix A9 records it as
    ``upstream_credential_type``), so the header is kept — but the material
    is swapped for a placeholder. A corpus file is a checked-in artifact and
    must never carry key-shaped text, synthetic or not.

    ``user-agent`` is kept only when a case asks (``keep_user_agent``): every
    upstream request carries Preloop's own, and only the client-identity
    relay makes it a per-case contract.

    ``websocket`` is written only when the gateway attempted an upgrade:
    each attempt in order, with its allowlisted handshake headers, the
    status the upstream answered (``101`` accepted) and the frames sent on
    it.

    ``runner`` is written only when the gateway reached a runner-bound
    model: every frame it put on the runner subject, in order, with whether
    it was a request (answered) or a publish (the cancel on close).
    """
    allowlist = REQUEST_HEADER_ALLOWLIST
    if keep_user_agent:
        allowlist = allowlist | {"user-agent"}
    forwarded = [
        {
            "method": captured.method,
            "path": captured.path,
            "headers": _mask_credentials(
                filter_headers(captured.headers, allowlist), credentials
            ),
            "body": captured.body,
        }
        for captured in upstream.requests
    ]
    exchange: dict[str, Any] = {"requests": normalizer.normalize(forwarded)}
    if ws_upstream is not None and ws_upstream.sockets:
        exchange["websocket"] = normalizer.normalize(
            [
                {
                    "path": captured.path,
                    "headers": _mask_credentials(
                        filter_headers(captured.headers, allowlist), credentials
                    ),
                    "status": captured.status,
                    "frames": list(captured.frames),
                }
                for captured in ws_upstream.sockets
            ]
        )
    if runner is not None and runner.frames:
        exchange["runner"] = normalizer.normalize(
            [
                {"subject": item.subject, "op": item.op, "frame": item.frame}
                for item in runner.frames
            ]
        )
    return exchange


def _mask_credentials(
    headers: dict[str, str], credentials: dict[str, str]
) -> dict[str, str]:
    # Longest first, so a secret that extends another (a refreshed token
    # minted from the old one's prefix) is masked whole.
    ordered = sorted(credentials.items(), key=lambda item: len(item[0]), reverse=True)
    masked: dict[str, str] = {}
    for name, value in headers.items():
        for secret, placeholder in ordered:
            if secret and secret in value:
                value = value.replace(secret, placeholder)
        masked[name] = value
    return masked
