"""Shared setup for gateway tests: accounts, credentials and gateway models.

Roughly fourteen near-identical ``_create_gateway_model`` helpers exist across
``tests/endpoints`` and ``tests/services``, each spelling the same
``meta_data.gateway`` block slightly differently. The corpus needs one
definition, because a fixture's ``seed`` block has to be replayable byte for
byte, and a recorder that disagrees with the suite about what "a gateway
model" is would record contracts nobody else exercises.

Everything here goes through ``preloop.models.crud`` per ``AGENTS.md``.
"""

from __future__ import annotations

import copy
import json
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from preloop.models.crud import (
    crud_account,
    crud_ai_model,
    crud_api_key,
    crud_flow,
    crud_flow_execution,
    crud_managed_agent,
    crud_managed_agent_ai_model_binding,
    crud_runtime_session,
    crud_runtime_session_activity,
)
from preloop.services.secret_service import (
    ANTHROPIC_CLAUDE_CODE_OAUTH_CREDENTIAL_TYPE,
    OPENAI_CODEX_OAUTH_CREDENTIAL_TYPE,
)

from .recorder import (
    BEARER_PLACEHOLDER,
    CLAUDE_ORG_PLACEHOLDER,
    MARKER_PLACEHOLDER,
    MODEL_PLACEHOLDER,
    REASONING_PLACEHOLDER,
    RUNTIME_SESSION_PLACEHOLDER,
    TOKEN_PLACEHOLDER,
    UPSTREAM_SECRET_PLACEHOLDER,
)

#: Alias used by fixtures that do not care which alias they resolve through.
DEFAULT_ALIAS = "golden/openai-chat"


def seed_gateway_model(
    db: Session,
    account_id: UUID | str,
    *,
    alias: str = DEFAULT_ALIAS,
    provider_name: str = "openai",
    model_identifier: str = "gpt-4o-mini",
    api_endpoint: str | None = None,
    is_default: bool = False,
    gateway_meta: dict[str, Any] | None = None,
    extra_meta: dict[str, Any] | None = None,
    api_key: str | None = "golden-upstream-key",
    omit_alias: bool = False,
    model_parameters: dict[str, Any] | None = None,
) -> Any:
    """Create a gateway-enabled ``AIModel`` resolvable by ``alias``.

    Args:
        db: The session owning the test transaction.
        account_id: Account the model belongs to.
        alias: Value clients send as the request ``model`` field.
        provider_name: Provider the gateway routes to.
        model_identifier: Upstream model name.
        api_endpoint: Base URL, normally the loopback upstream's.
        is_default: Whether this is the account default model.
        gateway_meta: Extra keys merged into ``meta_data.gateway``, for
            example ``{"responses_api": "native"}``.
        extra_meta: Extra top-level ``meta_data`` keys.
        api_key: Stored credential. Present so the "credentials configured"
            guard passes; the loopback upstream ignores it.
        omit_alias: Leave ``model_alias`` unset so the gateway derives
            ``provider/model_identifier`` (matrix M9).
        model_parameters: The ``model_parameters`` column, if any.

    Returns:
        The created ``AIModel`` row.
    """
    meta: dict[str, Any] = {
        "gateway": {
            "enabled": True,
            "model_alias": alias,
            "provider_adapter": "preloop",
            **(gateway_meta or {}),
        }
    }
    if omit_alias:
        del meta["gateway"]["model_alias"]
    if extra_meta:
        meta.update(extra_meta)
    return crud_ai_model.create_with_account(
        db=db,
        obj_in={
            "name": f"Golden gateway model {alias}",
            "provider_name": provider_name,
            "model_identifier": model_identifier,
            "api_key": api_key,
            "api_endpoint": api_endpoint,
            "is_default": is_default,
            "meta_data": meta,
            **({"model_parameters": model_parameters} if model_parameters else {}),
        },
        account_id=str(account_id),
    )


def mint_runtime_token(
    db: Session,
    account_id: UUID | str,
    user_id: UUID | str,
    *,
    name: str = "Golden corpus runtime token",
    principal: dict[str, Any] | None = None,
    context_extra: dict[str, Any] | None = None,
) -> tuple[Any, str]:
    """Mint a real runtime API key so the production auth chain runs.

    Args:
        db: The session owning the test transaction.
        account_id: Account the key belongs to.
        user_id: Owning user.
        name: Key name.
        principal: ``context_data.runtime_principal`` block, if any.
        context_extra: Further ``context_data`` keys.

    Returns:
        A ``(api_key_row, bearer_token)`` pair.
    """
    context_data: dict[str, Any] = {}
    if principal is not None:
        context_data["runtime_principal"] = principal
    if context_extra:
        context_data.update(context_extra)
    return crud_api_key.create_runtime_key(
        db,
        name=name,
        account_id=str(account_id),
        user_id=str(user_id),
        context_data=context_data,
    )


# ---------------------------------------------------------------------------
# Declarative case seeding
# ---------------------------------------------------------------------------

#: Stored credential of every API-key model the corpus seeds.
MODEL_API_KEY = "golden-upstream-key"

#: Access token of every subscription-OAuth model the corpus seeds. The
#: expiry is far in the future so the refresh path never runs.
MODEL_OAUTH_ACCESS = "golden-oauth-access"
_MODEL_OAUTH_EXPIRES_MS = 4102444800000

#: The ChatGPT account id a ``codex_oauth`` credential names. The gateway
#: forwards it as ``chatgpt-account-id``; the fixture shows a placeholder.
CODEX_ACCOUNT_ID = "golden-chatgpt-account"

#: Bearer value of the OAuth MCP access token cases. No ``.`` so JWT decoding
#: fails fast and resolution falls through to the OAuth token lookup.
OAUTH_MCP_TOKEN = "golden-oauth-mcp-token"

#: A managed agent id that names no row, for the missing-agent rejection.
MISSING_AGENT_ID = "00000000-0000-4000-8000-00000000dead"

#: Refresh token of the ``claude_oauth_expired`` credential, and what the
#: loopback token endpoint rotates it to. Cases script the token endpoint
#: with these values; ``seed_case`` masks all three out of the fixture.
MODEL_OAUTH_REFRESH = "golden-oauth-refresh"
MODEL_OAUTH_REFRESHED_ACCESS = "golden-oauth-access-refreshed"
MODEL_OAUTH_ROTATED_REFRESH = "golden-oauth-refresh-rotated"

#: The trusted upstream's shared secret (``x-preloop-upstream-secret``).
UPSTREAM_SECRET = "golden-upstream-secret-0123456789"

#: A Claude subscription (seat) OAuth token, shaped like the real prefix so
#: the gateway treats it as a seat candidate.
SEAT_TOKEN = "sk-ant-oat01-golden-seat-token"

#: The Entra ID token the faked Azure identity chain issues.
AZURE_ENTRA_TOKEN = "golden-azure-entra-token"

#: The Bedrock API key a pod would carry in ``AWS_BEARER_TOKEN_BEDROCK``.
BEDROCK_AMBIENT_TOKEN = "golden-bedrock-ambient-token"

#: Synthetic secret values a seed's ``credential_json`` names as
#: ``<secret:NAME>``. The fixture carries only the placeholder; the live value
#: is stored in the model's credential and masked as ``<credential:NAME>``
#: wherever it is forwarded.
SYNTHETIC_SECRETS = {
    "bedrock_api_key": "golden-bedrock-secret-token",
    "aws_access_key_id": "golden-aws-access-key-id",
    "aws_secret_access_key": "golden-aws-secret-access-key",
    # GitHub-token shaped, so the gateway's credential redaction recognises
    # it inside prompt text (``seed.prompt_secrets``).
    "prompt_token": "ghp_GoldenExampleToken000000",
}

_SECRET_REF = re.compile(r"^<secret:([a-z_]+)>$")


def _resolve_credential_json(document: dict[str, Any]) -> dict[str, Any]:
    """Return ``document`` with every ``<secret:NAME>`` value made live."""
    resolved: dict[str, Any] = {}
    for key, value in document.items():
        match = _SECRET_REF.match(value) if isinstance(value, str) else None
        resolved[key] = SYNTHETIC_SECRETS[match.group(1)] if match else value
    return resolved


@dataclass
class SeededCase:
    """What ``seed_case`` built, in the form the recorder consumes.

    Attributes:
        substitutions: Header placeholder -> live value for sending.
        credentials: Live secret -> placeholder, masked out of forwarded
            upstream headers.
        literals: Random seed-minted value -> stable placeholder, for the
            normalizer.
        observe: Extra projections for ``effects.collect``.
        secrets: Every live credential value the case minted, so the suite
            can assert none of them reaches the client or the logs.
    """

    substitutions: dict[str, str]
    credentials: dict[str, str]
    literals: dict[str, str]
    observe: dict[str, Any]
    secrets: list[str] = field(default_factory=list)


def seed_case(
    db: Session,
    user: Any,
    seed: Any,
    *,
    upstream_base_url: str,
    monkeypatch: Any,
    upstream_tls_base_url: str = "",
    upstream_ca_path: str = "",
    request_specs: list[Any] | None = None,
    ws_upstream_url: str = "",
    runner: Any = None,
) -> SeededCase:
    """Build the account state a fixture's ``seed`` block describes.

    Args:
        db: The session owning the test transaction.
        user: The fixture user; its account owns everything seeded.
        seed: The case's ``SeedSpec``.
        upstream_base_url: The loopback ``/v1`` base URL.
        monkeypatch: Used to apply ``seed.settings`` for this case only.
        upstream_tls_base_url: The same upstream's HTTPS ``/v1`` base URL.
        upstream_ca_path: PEM of the CA that issued its certificate.
        request_specs: The case's requests, as fixture documents. A path or
            body naming ``<model:primary>`` or ``<runtime_session:pinned>``
            gets the seeded id.
        ws_upstream_url: The loopback WebSocket upstream's ``ws://`` root.
        runner: The fake NATS hop (``gateway_golden.runner.GoldenRunner``)
            a ``seed.runner`` case is served through.

    Returns:
        The values the recorder needs to send, mask and normalize.
    """
    from preloop.config import settings

    for name, value in seed.settings.items():
        assert hasattr(settings, name), f"unknown setting {name!r}"
        monkeypatch.setattr(settings, name, value)

    account_id = user.account_id
    upstream_root = upstream_base_url.rsplit("/v1", 1)[0]
    literals: dict[str, str] = {upstream_root: "<upstream-root>"}
    if seed.upstream_tls is not None:
        upstream_base_url = _point_at_tls_upstream(
            seed.upstream_tls, upstream_tls_base_url, upstream_ca_path, monkeypatch
        )
        upstream_root = upstream_base_url.rsplit("/v1", 1)[0]
        literals[upstream_base_url] = "<upstream-tls>"
        literals[upstream_root] = "<upstream-tls-root>"
    if seed.anthropic_hosts is not None:
        _point_anthropic_hosts(seed.anthropic_hosts, upstream_root, monkeypatch)
    if seed.deepseek_hosts is not None:
        _point_deepseek_hosts(seed.deepseek_hosts, upstream_root, monkeypatch)
    if seed.qwen_hosts is not None:
        _admit_qwen_hosts(seed.qwen_hosts, monkeypatch)
    if seed.opencode_zen is not None:
        _point_opencode_zen(seed.opencode_zen, upstream_base_url, monkeypatch)
    if seed.codex_hosts is not None:
        _point_codex_hosts(
            seed.codex_hosts, upstream_root, ws_upstream_url, monkeypatch
        )
        literals[ws_upstream_url] = "<ws-upstream>"

    primary = {
        "alias": seed.alias,
        "provider_name": seed.provider_name,
        "model_identifier": seed.model_identifier,
        "gateway_meta": seed.gateway_meta,
        "extra_meta": seed.extra_meta,
        "credential": seed.credential,
        "credential_json": seed.credential_json,
        "model_parameters": seed.model_parameters,
        "point_at_upstream": seed.point_at_upstream,
    }
    flow_runner = None
    if seed.runner is not None:
        flow_runner = _seed_runner(db, account_id, seed.runner, runner, monkeypatch)
        primary["credential"] = "runner"
        primary["runner_id"] = flow_runner.id
        literals[str(flow_runner.id)] = "<runner>"
    models: dict[str, Any] = {}
    # Inventory is ordered by (created_at, id). Rows created in one test
    # transaction share Postgres' transaction timestamp, which would leave the
    # order to random UUIDs; stagger them so declaration order is creation
    # order, as it is for rows an operator adds one at a time.
    first_created = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1)
    for index, spec in enumerate([primary, *seed.models]):
        row = _seed_model(db, account_id, spec, upstream_base_url, upstream_root)
        crud_ai_model.update(
            db,
            db_obj=row,
            obj_in={"created_at": first_created + timedelta(seconds=index)},
        )
        models[spec["alias"]] = row

    agents: dict[str, Any] = {}
    for spec in seed.agents:
        agent = _seed_agent(db, user, spec)
        agents[spec["name"]] = agent
        literals[agent.session_source_id] = f"<agent:{spec['name']}>"

    by_agent: dict[str, list[dict[str, Any]]] = {}
    for binding in seed.bindings:
        model = models[binding["alias"]]
        by_agent.setdefault(binding["agent"], []).append(
            {
                "config_key": binding.get("config_key", "primary"),
                "gateway_alias": binding["alias"],
                "ai_model_id": str(model.id),
            }
        )
    for name, bindings in by_agent.items():
        crud_managed_agent_ai_model_binding.replace_for_agent(
            db,
            account_id=str(account_id),
            agent_id=str(agents[name].id),
            bindings=bindings,
        )

    for alias in seed.owner_flow_use:
        crud_ai_model.set_owner_flow_use(db, db_obj=models[alias], user_id=user.id)

    flow = execution = None
    if seed.flow_execution is not None:
        flow, execution = _seed_flow_execution(db, user, seed.flow_execution, models)

    runtime_session = None
    if seed.runtime_session is not None:
        now = datetime.now(UTC).replace(tzinfo=None)
        runtime_session = crud_runtime_session.upsert_by_source(
            db,
            account_id=account_id,
            session_source_type="custom",
            session_source_id="golden-pinned-session",
            started_at=now,
            ended_at=now if seed.runtime_session.get("ended") else None,
        )
        if seed.runtime_session.get("opening_prompt"):
            # The harness's transcript: the opening prompt the session list
            # reads. Gateway traffic carries none of its own.
            from types import SimpleNamespace

            crud_runtime_session_activity.add_transcript_messages(
                db,
                account_id=account_id,
                runtime_session_id=runtime_session.id,
                source="golden",
                record=SimpleNamespace(
                    transcript=[
                        SimpleNamespace(
                            role="user",
                            text=seed.runtime_session["opening_prompt"],
                            timestamp=None,
                        )
                    ],
                    external_id="golden-transcript",
                    conversation_id=None,
                ),
                timestamp=now,
                summary_limit=1000,
            )
        if seed.runtime_session.get("summary"):
            # A last-good summary from an earlier refresh, which a failed
            # attempt must keep.
            crud_runtime_session.update(
                db,
                db_obj=runtime_session,
                obj_in={
                    "summary": seed.runtime_session["summary"],
                    "summary_updated_at": now,
                },
            )

    _api_key, runtime_token = _seed_key(
        db,
        user,
        seed,
        agents=agents,
        flow=flow,
        execution=execution,
        runtime_session=runtime_session,
    )
    for note in seed.notes:
        _seed_note(db, user, note, agents=agents, runtime_session=runtime_session)
    if flow_runner is not None and seed.runner.get("state") == "deleted":
        from preloop.models.crud.flow_runner import crud_flow_runner

        crud_flow_runner.delete_runner(
            db, runner_id=flow_runner.id, account_id=account_id, commit=False
        )
        db.flush()
        db.expire_all()

    seeded_usage_ids = _seed_governance(
        db,
        user,
        seed,
        agents=agents,
        api_key=_api_key,
        flow=flow,
        execution=execution,
        monkeypatch=monkeypatch,
    )
    _seed_accounting(db, user, seed, models[seed.alias])

    substitutions: dict[str, str] = {}
    secrets = [runtime_token, MODEL_API_KEY, MODEL_OAUTH_ACCESS]
    primary_model = models[seed.alias]
    if seed.responses_absent:
        _mark_responses_absent(primary_model)
    if seed.deepseek_reasoning is not None:
        # The plaintext is restored into the upstream request (and so into
        # litellm's DEBUG request dump, like any prompt); it is not a
        # credential, so the leak check does not hold it.
        substitutions[REASONING_PLACEHOLDER] = _mint_deepseek_reasoning(
            primary_model, account_id, seed.deepseek_reasoning
        )
    if seed.claude_org is not None:
        header, binding_token = _seed_claude_org(db, user, seed.claude_org)
        substitutions[CLAUDE_ORG_PLACEHOLDER] = header
        secrets += [header, binding_token]
    idp_token = None
    if seed.idp is not None:
        idp_token = _seed_idp(db, _api_key, seed.idp, monkeypatch)

    bearer = runtime_token
    if seed.bearer == "oauth_mcp":
        bearer = _seed_oauth_mcp_token(db, user, seed.oauth_mcp or {})
    elif seed.bearer == "paired_chat":
        bearer = _paired_chat_token(user, seed.paired_chat or {})
    elif seed.bearer == "seat":
        assert seed.claude_org is not None, "a seat bearer needs seed.claude_org"
        bearer = SEAT_TOKEN
    elif seed.bearer == "idp":
        assert idp_token is not None, "an IdP bearer needs seed.idp"
        bearer = idp_token
    elif seed.bearer != "runtime_key":
        raise ValueError(f"unknown bearer kind {seed.bearer!r}")

    substitutions.update(
        {
            BEARER_PLACEHOLDER: f"Bearer {bearer}",
            TOKEN_PLACEHOLDER: bearer,
        }
    )
    credentials = {
        MODEL_API_KEY: "<credential:model_api_key>",
        MODEL_OAUTH_ACCESS: "<credential:model_oauth_access>",
        bearer: "<credential:gateway_bearer>",
    }
    if seed.credential == "codex_oauth" or any(
        spec.get("credential") == "codex_oauth" for spec in seed.models
    ):
        # An identifier, not a secret, but per-subscription: written as a
        # placeholder wherever it is forwarded.
        credentials[CODEX_ACCOUNT_ID] = "<credential:codex_account_id>"
    secrets.append(bearer)
    if seed.credential == "claude_oauth_expired" or any(
        spec.get("credential") == "claude_oauth_expired" for spec in seed.models
    ):
        # The refresh exchange carries these in the upstream request and
        # response bodies, not only in headers, so they are literals.
        refreshed = {
            MODEL_OAUTH_REFRESH: "<credential:model_oauth_refresh>",
            MODEL_OAUTH_REFRESHED_ACCESS: "<credential:model_oauth_refreshed>",
            MODEL_OAUTH_ROTATED_REFRESH: "<credential:model_oauth_rotated>",
        }
        credentials.update(refreshed)
        literals.update(refreshed)
        secrets += list(refreshed)
    for spec in [primary, *seed.models]:
        for value in (spec.get("credential_json") or {}).values():
            match = _SECRET_REF.match(value) if isinstance(value, str) else None
            if match:
                live = SYNTHETIC_SECRETS[match.group(1)]
                credentials[live] = f"<credential:{match.group(1)}>"
                secrets.append(live)
    if seed.azure_entra is not None:
        _fake_azure_identity(seed.azure_entra, monkeypatch)
        credentials[AZURE_ENTRA_TOKEN] = "<credential:azure_entra_token>"
        secrets.append(AZURE_ENTRA_TOKEN)
    if seed.bedrock_ambient is not None:
        assert seed.bedrock_ambient == "bearer", seed.bedrock_ambient
        monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", BEDROCK_AMBIENT_TOKEN)
        credentials[BEDROCK_AMBIENT_TOKEN] = "<credential:bedrock_ambient>"
        secrets.append(BEDROCK_AMBIENT_TOKEN)
    if (seed.key.get("trusted_upstream") or {}).get("secret"):
        substitutions[UPSTREAM_SECRET_PLACEHOLDER] = UPSTREAM_SECRET
        secrets.append(UPSTREAM_SECRET)
    for name in seed.prompt_secrets:
        # Prompt text, not a credential the gateway holds: it is sent in the
        # body and written back as its placeholder wherever it is recorded,
        # so what the fixture shows in clear is what was *not* redacted.
        live = SYNTHETIC_SECRETS[name]
        substitutions[f"<secret:{name}>"] = live
        literals[live] = f"<secret:{name}>"
    # Ids an API route takes in its path or body. Written back as their
    # placeholder only when the case uses them, so the ids every other
    # fixture shows as ``<uuid:N>`` are unchanged.
    request_text = json.dumps(request_specs or [], default=str)
    by_placeholder = {MODEL_PLACEHOLDER: str(primary_model.id)}
    if runtime_session is not None:
        by_placeholder[RUNTIME_SESSION_PLACEHOLDER] = str(runtime_session.id)
    for placeholder, live in by_placeholder.items():
        if placeholder in request_text:
            substitutions[placeholder] = live
            literals[live] = placeholder
    if seed.marker is not None:
        assert flow is not None and execution is not None, "marker needs a flow"
        marker = _execution_marker(account_id, flow, execution, forged=seed.marker)
        substitutions[MARKER_PLACEHOLDER] = marker
        credentials[marker] = "<credential:execution_marker>"
        secrets.append(marker)

    if seed.probe is not None:
        _seed_probe(seed.probe, monkeypatch)
        from preloop.config import SERVER_VERSION

        # The package's own version: it changes with every release, and the
        # contract is that the route reports it, not which one it is.
        literals[SERVER_VERSION] = "<server-version>"

    observe: dict[str, Any] = {}
    # Rules make content policy write audit rows and notices from worker
    # threads. Capture them whether or not the case projects them, so nothing
    # runs for real.
    policy_capture = (
        _capture_policy_effects(monkeypatch)
        if seed.account_meta.get("model_io_rules")
        or seed.account_meta.get("sensitive_data")
        else None
    )
    if seeded_usage_ids:
        # Inputs, not effects: the projection reports what the request wrote.
        observe["skip_usage_ids"] = seeded_usage_ids
    if execution is not None:
        observe["execution_id"] = str(execution.id)
    for name in seed.observe:
        if name == "model_binding":
            observe["agent_ids"] = [str(agent.id) for agent in agents.values()]
        elif name in {
            "ai_model",
            "gateway_subject",
            "audit_log",
            "model_secret",
            "usage_details",
            "upstream_user_agent",
            "gateway_audit",
            "session_activity",
            "search_chunks",
            "session_summary",
            "runner_timings",
            "client_version_log",
        }:
            observe[name] = True
        elif name == "operator_notes":
            observe[name] = True
            observe["note_agent_ids"] = [str(a.id) for a in agents.values()]
        elif name == "recorded_payload":
            observe[name] = _capture_recorded_payloads(monkeypatch)
        elif name == "flow_execution":
            assert execution is not None, "observe flow_execution needs a flow"
            observe[name] = True
        elif name in {"governance_meta", "accounting_meta", "budget_spend"}:
            observe[name] = True
        elif name == "quota_readings":
            observe[name] = _capture_quota_readings(monkeypatch)
        elif name == "credential_effects":
            observe[name] = _capture_credential_effects(monkeypatch)
        elif name == "unpriced_alert":
            observe[name] = _capture_unpriced_alert(monkeypatch)
        elif name == "session_events":
            observe[name] = _capture_session_events(monkeypatch)
        elif name == "gateway_alerts":
            observe[name] = _capture_gateway_alerts(monkeypatch)
        elif name == "execution_logs":
            assert execution is not None, "observe execution_logs needs a flow"
            observe[name] = True
        elif name == "realtime_events":
            observe[name] = _capture_realtime_events(monkeypatch)
        elif name == "index_documents":
            observe[name] = _capture_index_documents(monkeypatch)
        elif name == "otlp_spans":
            observe[name] = _capture_otlp_spans()
        elif name == "plugin_calls":
            from . import plugins

            installation = plugins.active()
            assert installation is not None, "observe plugin_calls needs a plugin"
            observe[name] = installation.log
        elif name == "session_titles":
            _bind_session_factory(db, monkeypatch)
            observe[name] = True
        elif name == "policy_effects":
            observe[name] = (
                policy_capture
                if policy_capture is not None
                else _capture_policy_effects(monkeypatch)
            )
        else:
            raise ValueError(f"unknown observation {name!r}")
    if seed.endpoint_cidrs is not None:
        # After seeding: the model row was stored under the test allowance,
        # as one an operator saved before the allowlist was narrowed.
        from preloop.config import settings as live_settings

        monkeypatch.setattr(
            live_settings, "model_endpoint_allowed_cidrs", seed.endpoint_cidrs
        )
    db.flush()
    return SeededCase(
        substitutions=substitutions,
        credentials=credentials,
        literals=literals,
        observe=observe,
        secrets=secrets,
    )


def _seed_governance(
    db: Session,
    user: Any,
    seed: Any,
    *,
    agents: dict[str, Any],
    api_key: Any,
    flow: Any,
    execution: Any,
    monkeypatch: Any,
) -> list[str]:
    """Seed the halts, budgets, prior usage and policy a governance case needs.

    Returns:
        The ids of usage rows seeded as inputs, which the side-effect
        projection must not report as the request's own writes.
    """
    account_id = user.account_id
    # Ceilings default from the environment when a flow sets none.
    for name in (
        "PRELOOP_DEFAULT_MAX_TOTAL_TOKENS",
        "PRELOOP_DEFAULT_MAX_TURNS",
        "PRELOOP_DEFAULT_MAX_USD",
    ):
        monkeypatch.delenv(name, raising=False)

    if seed.halt is not None:
        from preloop.models.crud.account_halt import crud_account_halt

        crud_account_halt.set_scopes(
            db,
            account_id=account_id,
            scopes=list(seed.halt["scopes"]),
            active=True,
            user_id=None,
            reason=seed.halt.get("reason"),
            commit=False,
        )
    if seed.halt_ancestry:
        _register_halt_ancestry(list(seed.halt_ancestry))

    if seed.account_meta:
        account = crud_account.get(db, id=account_id)
        assert account is not None
        crud_account.update(
            db,
            db_obj=account,
            obj_in={"meta_data": {**(account.meta_data or {}), **seed.account_meta}},
        )

    for block in seed.governance:
        _seed_scoped_governance(
            db, user, block, agents=agents, api_key=api_key, flow=flow
        )

    for policy in seed.budget_policies:
        _seed_budget_policy(db, user, api_key, agents, policy)

    if seed.subscription is not None:
        _seed_subscription(db, account_id, seed.subscription)
    if seed.hosted:
        _run_as_hosted(monkeypatch)
    if seed.policy_unavailable:
        _fail_policy_load(monkeypatch)
    if seed.fault == "note_store_failure":
        _fail_note_store(monkeypatch)
    elif seed.fault == "codex_binding_revoked":
        _revoke_bindings_during_catalog_fetch(db, user, agents, monkeypatch)
    elif seed.fault is not None:
        _inject_fault(monkeypatch, seed.fault)
    if seed.public_endpoint:
        from preloop.services import local_model_pricing

        monkeypatch.setattr(
            local_model_pricing, "uses_local_inference", lambda _m: False
        )

    return _seed_prior_usage(db, user, seed, flow=flow, execution=execution)


def _seed_accounting(db: Session, user: Any, seed: Any, model: Any) -> None:
    """Seed the pricing override, credential verdict and sessions a case needs."""
    from preloop.models.crud import crud_model_price_override, crud_secret_reference

    account_id = user.account_id
    if seed.price_override is not None:
        crud_model_price_override.create_for_account(
            db,
            account_id=account_id,
            obj_in={
                "ai_model_id": model.id,
                "provider_name": seed.provider_name,
                "model_alias": seed.alias,
                **seed.price_override,
            },
        )
    if seed.credential_rejected is not None:
        assert seed.credential_rejected == "auth", seed.credential_rejected
        outcome = crud_secret_reference.record_upstream_auth_rejection(
            db,
            ai_model_id=model.id,
            secret_id=model.credentials_secret_id,
            version=model.credentials_version,
            provider=seed.provider_name,
            status_code=401,
            message="Incorrect API key provided",
            now=datetime.now(UTC),
            commit=False,
        )
        # A secret or version mismatch writes nothing and says so only here;
        # without this the "cleared" fixture would record a vacuous success.
        assert outcome.written, "credential_rejected seed did not mark the secret"
    if seed.principal_sessions:
        assert seed.principal is not None, "principal_sessions needs seed.principal"
        principal = seed.principal
        for earlier in seed.principal_sessions:
            moment = datetime.fromisoformat(earlier["last_activity_at"])
            crud_runtime_session.upsert_by_source(
                db,
                account_id=account_id,
                session_source_type=principal["type"],
                session_source_id=earlier.get("source_id", principal["id"]),
                runtime_principal_type=principal["type"],
                runtime_principal_id=earlier.get("source_id", principal["id"]),
                runtime_principal_name=principal.get("name"),
                started_at=moment,
                last_activity_at=moment,
            )


def _capture_quota_readings(monkeypatch: Any) -> list[dict[str, Any]]:
    """Capture the quota reading handed to the background writer.

    A subscription response's quota windows are stored by a worker thread on
    an engine of its own, so a database projection cannot see them. What the
    writer is handed (the parsed windows and whose credential they belong to)
    is the contract.
    """
    from preloop.services import subscription_quota

    captured: list[dict[str, Any]] = []

    def submit(_bind: Any, reading: Any) -> None:
        observation = reading.observation
        profile = reading.profile
        captured.append(
            {
                "provider": observation.provider,
                "status": observation.status,
                "details": observation.details,
                "windows": observation.windows,
                "agent_name": reading.agent_name,
                "secret_bound": reading.secret_id is not None,
                "secret_version": reading.secret_version,
                "seat": (
                    {
                        "organization_uuid": profile.organization_uuid,
                        "account_uuid": profile.account_uuid,
                    }
                    if profile is not None
                    else None
                ),
            }
        )

    monkeypatch.setattr(subscription_quota, "submit", submit)
    return captured


def _capture_credential_effects(monkeypatch: Any) -> list[dict[str, Any]]:
    """Capture the notice a first credential rejection hands to its writer."""
    from preloop.services import model_credential_alerts

    captured: list[dict[str, Any]] = []

    def notice(*, account_id: Any, data: dict[str, Any]) -> None:
        captured.append({"kind": "rejection_notice", "data": dict(data)})

    monkeypatch.setattr(
        model_credential_alerts, "enqueue_credential_rejection_notice", notice
    )
    return captured


def _capture_unpriced_alert(monkeypatch: Any) -> list[dict[str, Any]]:
    """Capture the price lookup and the admin alert an unpriced row triggers.

    The lookup runs on a thread pool and the alert reaches every admin, so
    neither is a row the test can read. The lookup is refused, as it is under
    ``TESTING``, which sends the alert down the synchronous path.
    """
    from preloop.services import openai_gateway, unpriced_model_alert

    captured: list[dict[str, Any]] = []

    def schedule(**kwargs: Any) -> bool:
        captured.append(
            {
                "kind": "price_lookup",
                "notify_after_lookup": kwargs.get("notify_after_lookup"),
                "usage_row": kwargs.get("api_usage_id") is not None,
            }
        )
        return False

    def notify_admins(subject: str, message: str) -> None:
        captured.append({"kind": "admin_alert", "subject": subject, "message": message})

    monkeypatch.setattr(openai_gateway, "schedule_price_lookup", schedule)
    monkeypatch.setattr(unpriced_model_alert, "notify_admins", notify_admins)
    return captured


def _capture_gateway_alerts(monkeypatch: Any) -> list[dict[str, Any]]:
    """Capture the admin alerts a gateway 5xx enqueues.

    The quiet-window reservation stays real, so a repeat inside the window
    shows up as no second entry. Delivery is replaced: it would reach every
    admin on a worker thread.

    The incident key is a SHA-256 over seeded ids, so the hash itself would
    change on every run. What a second gateway must reproduce to share the
    throttle is the derivation, so the alert records which key function
    produced it and the arguments it was given.
    """
    from preloop.services import gateway_error_alerts, openai_gateway

    captured: list[dict[str, Any]] = []
    derivations: dict[str, dict[str, Any]] = {}

    def recorded(name: str, real: Any) -> Any:
        def derive(*args: Any, **kwargs: Any) -> Any:
            key = real(*args, **kwargs)
            if key is not None:
                derivations[key] = {
                    "derived_by": name,
                    "args": list(args),
                    "kwargs": dict(sorted(kwargs.items())),
                }
            return key

        return derive

    monkeypatch.setattr(
        openai_gateway,
        "gateway_alert_key",
        recorded("gateway_alert_key", gateway_error_alerts.gateway_alert_key),
    )
    monkeypatch.setattr(
        openai_gateway,
        "gateway_outage_key",
        recorded("gateway_outage_key", gateway_error_alerts.gateway_outage_key),
    )

    def enqueue(*, subject: str, message: str, incident_key: Any = None) -> None:
        captured.append(
            {
                "subject": subject,
                "message": message,
                "incident_key": derivations.get(incident_key, incident_key),
            }
        )

    monkeypatch.setattr(openai_gateway, "enqueue_gateway_5xx_alert", enqueue)
    return captured


def _inject_fault(monkeypatch: Any, fault: str) -> None:
    """Inject a failure the loopback upstream cannot cause."""
    if fault == "db_pool_timeout":
        from sqlalchemy.exc import TimeoutError as SQLAlchemyPoolTimeout

        from preloop.api import gateway_auth_dependency

        async def exhausted(*_args: Any, **_kwargs: Any) -> Any:
            # The message a QueuePool checkout raises when it gives up.
            raise SQLAlchemyPoolTimeout(
                "QueuePool limit of size 5 overflow 10 reached, connection "
                "timed out, timeout 30.00"
            )

        monkeypatch.setattr(gateway_auth_dependency, "authenticate_request", exhausted)
        return
    if fault == "translation_error":
        import litellm

        def broken(*_args: Any, **_kwargs: Any) -> Any:
            # The class of bug this path exists for: a param-mapping crash
            # on an unhashable value, before any network I/O.
            raise TypeError("unhashable type: 'dict'")

        monkeypatch.setattr(litellm.utils, "get_optional_params", broken)
        monkeypatch.setattr(litellm.main, "get_optional_params", broken)
        return
    if fault == "response_policy_timeout":
        from sqlalchemy.exc import TimeoutError as SQLTimeoutError

        from preloop.services import model_content_policy

        real_load = model_content_policy.load_gateway_policy_blocks
        loads = {"count": 0}

        def request_side_only(*args: Any, **kwargs: Any) -> Any:
            # The request side loads first; every later load is the
            # response gate, and that one times out.
            loads["count"] += 1
            if loads["count"] == 1:
                return real_load(*args, **kwargs)
            raise SQLTimeoutError("golden response policy load timeout")

        monkeypatch.setattr(
            model_content_policy, "load_gateway_policy_blocks", request_side_only
        )
        return
    if fault == "otlp_export_failure":
        from preloop.services import otel_export

        def unmappable(_usage: Any) -> dict[str, Any]:
            raise RuntimeError("golden OTLP attribute mapping failure")

        monkeypatch.setattr(otel_export, "attributes_from_usage", unmappable)
        return
    raise ValueError(f"unknown fault {fault!r}")


def _capture_realtime_events(monkeypatch: Any) -> list[dict[str, Any]]:
    """Capture every realtime event the gateway publishes (matrix S6).

    All of them, account and execution subjects alike, pass through
    ``RealtimePublisher.submit``. With no NATS connection it drops them, so
    capturing at the submit records what a broker would have received.
    """
    from preloop.sync.services.realtime_publisher import realtime_publisher

    captured: list[dict[str, Any]] = []

    def submit(subject: str, payload: bytes) -> bool:
        captured.append({"subject": subject, "event": json.loads(payload)})
        return True

    monkeypatch.setattr(realtime_publisher, "submit", submit)
    return captured


def _capture_index_documents(monkeypatch: Any) -> list[dict[str, Any]]:
    """Capture the gateway search documents handed to the index queue (S8).

    The queue's worker never runs under ``TESTING`` and its drain writes
    through the global engine, outside the test transaction, so the document
    is recorded where the gateway submits it.
    """
    import dataclasses

    from preloop.services import openai_gateway

    captured: list[dict[str, Any]] = []

    class _Queue:
        def submit(self, document: Any) -> bool:
            captured.append(dataclasses.asdict(document))
            return True

    queue = _Queue()
    monkeypatch.setattr(openai_gateway, "get_gateway_usage_index_queue", lambda: queue)
    return captured


def _capture_otlp_spans() -> Any:
    """Export the gateway's OTLP spans to memory for this case (S10).

    ``configure_for_tests`` installs a private synchronous provider; the
    suite's reset calls ``shutdown_otel`` on either side of every case.
    """
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
        InMemorySpanExporter,
    )

    from preloop.services import otel_export

    exporter = InMemorySpanExporter()
    otel_export.configure_for_tests(exporter)
    return exporter


def _capture_session_events(monkeypatch: Any) -> list[dict[str, Any]]:
    """Capture the ``session.ended`` events the idle closer emits."""
    from preloop.services.event_webhooks import emitters

    captured: list[dict[str, Any]] = []

    def ended(_db: Any, session: Any, *, reason: str) -> None:
        captured.append(
            {
                "event": "session.ended",
                "reason": reason,
                "session_source_id": session.session_source_id,
                "ended_at": session.ended_at.isoformat() if session.ended_at else None,
            }
        )

    monkeypatch.setattr(emitters, "emit_session_ended", ended)
    return captured


def _register_halt_ancestry(scopes: list[str]) -> None:
    """Report ``scopes`` as halted by an ancestor (the H6 extension point)."""
    from preloop.plugins import account_hooks

    class _Ancestry(account_hooks.HaltAncestry):
        def extra_halted_scopes(self, db: Any, account_id: Any) -> list[str]:
            return scopes

    account_hooks.register_halt_ancestry(_Ancestry())


def _seed_budget_policy(
    db: Session,
    user: Any,
    api_key: Any,
    agents: dict[str, Any],
    spec: dict[str, Any],
) -> None:
    """Create one ``BudgetPolicy`` and, when asked, the spend already booked.

    ``subject`` is ``account``, ``user`` (the key's creator), ``api_key``, or
    ``agent_owner:NAME``: a ``user`` policy on that seeded agent's owner.
    """
    from preloop.models import models as db_models
    from preloop.models.crud.budget import (
        crud_budget_policy,
        crud_budget_spend,
        get_period_start,
    )

    subject = spec["subject"]
    if subject.startswith("agent_owner:"):
        owner_id = agents[subject.split(":", 1)[1]].owner_user_id
        assert owner_id is not None, f"{subject} names an agent with no owner"
        subject, subject_id = "user", owner_id
    else:
        subject_id = {"account": None, "user": user.id, "api_key": api_key.id}[subject]
    period = db_models.BudgetPeriod(spec.get("period", "all_time"))
    crud_budget_policy.create(
        db,
        obj_in={
            "account_id": user.account_id,
            "subject_type": subject,
            "subject_id": subject_id,
            "period": period,
            "hard_limit_usd": spec["hard_limit_usd"],
            "model_alias": spec.get("model_alias"),
        },
    )
    if spec.get("spend_usd"):
        crud_budget_spend.upsert_spend(
            db,
            account_id=user.account_id,
            subject_type=subject,
            subject_id=subject_id,
            model_alias=spec.get("model_alias"),
            period=period,
            period_start=get_period_start(datetime.now(UTC), period),
            spend_increment_usd=spec["spend_usd"],
        )


def _seed_subscription(db: Session, account_id: Any, spec: dict[str, Any]) -> None:
    """Give the account a subscription in the state the case describes."""
    from preloop.models.crud.plan import plan as crud_plan
    from preloop.models.crud.plan import subscription as crud_subscription

    now = datetime.now(UTC)
    crud_plan.create(
        db,
        obj_in={
            "id": "teams",
            "name": "Teams",
            "price_monthly": 0.0,
            "price_annually": 0.0,
            "is_active": True,
            "features": {},
            "is_custom": False,
        },
    )
    crud_subscription.create(
        db,
        obj_in={
            "account_id": account_id,
            "plan_id": "teams",
            "status": spec["status"],
            "current_period_start": now - timedelta(days=1),
            "current_period_end": now + timedelta(days=13),
        },
    )


def _run_as_hosted(monkeypatch: Any) -> None:
    """Behave as a hosted instance, with only the case's stub plugin if any.

    Entitlement enforcement and hosted metering ask the plugin manager. With
    no stub the manager is empty and the core caps apply (matrix G3); a case
    that declares ``plugin`` has already installed its own manager, which is
    kept.
    """
    from . import plugins

    monkeypatch.setenv("PRELOOP_HOSTED", "true")
    if plugins.active() is None:
        from preloop.plugins import PluginManager

        monkeypatch.setattr("preloop.plugins.base._plugin_manager", PluginManager())


def _bind_session_factory(db: Session, monkeypatch: Any) -> None:
    """Open the sessions ``get_session_factory`` hands out on the test connection.

    Session-title admission opens its own session and commits, outside the
    request's. Bound to the test connection with a savepoint per session,
    its write stays inside the test transaction, where the projection reads
    it and the teardown rolls it back.
    """
    connection = db.connection()

    def factory() -> Session:
        return Session(bind=connection, join_transaction_mode="create_savepoint")

    monkeypatch.setattr(
        "preloop.models.db.session.get_session_factory", lambda: factory
    )


def _fail_policy_load(monkeypatch: Any) -> None:
    """Make loading the account's content-policy rules time out."""
    from sqlalchemy.exc import TimeoutError as SQLTimeoutError

    from preloop.services import model_content_policy

    def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise SQLTimeoutError("golden policy load timeout")

    monkeypatch.setattr(model_content_policy, "load_gateway_policy_blocks", fail)


def _seed_prior_usage(
    db: Session, user: Any, seed: Any, *, flow: Any, execution: Any
) -> list[str]:
    """Write the usage rows the flow execution already has."""
    from preloop.models.crud import crud_api_usage

    if not seed.prior_usage:
        return []
    assert execution is not None, "prior_usage needs seed.flow_execution"
    ids = []
    for row in seed.prior_usage:
        fingerprint = row.get("fingerprint")
        written = crud_api_usage.log_gateway_request(
            db,
            endpoint="/openai/v1/chat/completions",
            method="POST",
            status_code=row.get("status_code", 200),
            duration=0.1,
            user_id=str(user.id),
            account_id=str(user.account_id),
            flow_id=str(flow.id),
            flow_execution_id=str(execution.id),
            model_alias=seed.alias,
            provider_name=seed.provider_name,
            prompt_tokens=row.get("total_tokens", 0),
            completion_tokens=0,
            total_tokens=row.get("total_tokens", 0),
            error_class=row.get("error_class"),
            meta_data=(
                {"request_fingerprint": fingerprint, "error_class": row["error_class"]}
                if fingerprint
                else None
            ),
        )
        ids.append(str(written.id))
    return ids


def _capture_policy_effects(monkeypatch: Any) -> list[dict[str, Any]]:
    """Capture what content policy hands to its background writers.

    Audit rows, policy hits and notices are written on worker threads with
    sessions of their own (and notices then reach email, push and webhooks),
    so a database projection cannot see them. What each writer is *handed* is
    the contract the Rust gateway must meet, and nothing runs for real.
    """
    from preloop.services import model_content_policy

    captured: list[dict[str, Any]] = []

    def audit(**fields: Any) -> None:
        extra = {
            k: v
            for k, v in (fields.get("extra_details") or {}).items()
            if k != "audit_event_id"
        }
        captured.append(
            {
                "kind": "audit",
                "tool_name": fields.get("tool_name"),
                "action": fields.get("action"),
                "rule_description": fields.get("rule_description"),
                "condition_matched": fields.get("condition_matched"),
                "extra_details": extra,
            }
        )

    def hit(notice: Any) -> None:
        captured.append(
            {
                "kind": "policy_hit",
                "target": notice.target,
                "rule_id": notice.rule_id,
                "action": notice.action,
                "text_sha256": notice.text_sha256,
                "excerpt": notice.excerpt,
                "model_alias": notice.model_alias,
            }
        )

    def notice(notice_: Any) -> None:
        captured.append(
            {
                "kind": "notice",
                "target": notice_.target,
                "rule_id": notice_.rule_id,
                "action": notice_.action,
                "text_sha256": notice_.text_sha256,
                "excerpt": notice_.excerpt,
            }
        )

    monkeypatch.setattr(model_content_policy, "_log_policy_decision_async", audit)
    monkeypatch.setattr(model_content_policy, "schedule_policy_match_hit", hit)
    monkeypatch.setattr(model_content_policy, "schedule_policy_notice", notice)
    return captured


def _capture_recorded_payloads(
    monkeypatch: Any,
) -> list[dict[str, Any] | None]:
    """Collect the ``response_payload`` each usage recording is handed.

    It is what events and indexing receive (for embeddings, the summary that
    replaces the vectors), and it is not stored on the ``ApiUsage`` row. The
    Python seam is ``OpenAIGatewayService._record_gateway_request``; the Rust
    gateway has to expose the same payload to its recording pipeline.
    """
    from preloop.services.openai_gateway import OpenAIGatewayService

    captured: list[dict[str, Any] | None] = []
    original = OpenAIGatewayService._record_gateway_request

    def record(self: Any, *args: Any, **kwargs: Any) -> Any:
        captured.append(copy.deepcopy(kwargs.get("response_payload")))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(OpenAIGatewayService, "_record_gateway_request", record)
    return captured


def _seed_model(
    db: Session,
    account_id: Any,
    spec: dict[str, Any],
    upstream_base_url: str,
    upstream_root: str,
) -> Any:
    """Create one model from a seed mapping.

    Anthropic models are pointed at the upstream root rather than the
    ``/v1`` base: the subscription passthrough appends ``/v1/messages`` to
    the endpoint, and litellm's Anthropic route does the same unless the base
    already ends in it.
    """
    credential = spec.get("credential", "api_key")
    point = spec.get("point_at_upstream", True)
    alias = spec["alias"]
    provider = spec.get("provider_name", "openai")
    endpoint = upstream_root if provider == "anthropic" else upstream_base_url
    gateway: dict[str, Any] = {"enabled": True, "provider_adapter": "preloop"}
    if alias:
        gateway["model_alias"] = alias
    gateway.update(spec.get("gateway_meta") or {})
    meta: dict[str, Any] = {"gateway": gateway, **(spec.get("extra_meta") or {})}
    if credential in {"api_key", "json_secret", "none"}:
        api_key: str | None = MODEL_API_KEY
        if credential == "json_secret":
            api_key = json.dumps(
                _resolve_credential_json(spec["credential_json"]), sort_keys=True
            )
        elif credential == "none":
            api_key = None
        return seed_gateway_model(
            db,
            account_id,
            alias=alias,
            provider_name=provider,
            model_identifier=spec.get("model_identifier", "gpt-4o-mini"),
            api_endpoint=endpoint if point else None,
            gateway_meta=spec.get("gateway_meta"),
            extra_meta=spec.get("extra_meta"),
            api_key=api_key,
            omit_alias=not alias,
            model_parameters=spec.get("model_parameters"),
        )
    if credential in {"claude_oauth", "claude_oauth_expired"}:
        payload: dict[str, Any] = {
            "access": MODEL_OAUTH_ACCESS,
            "expires": _MODEL_OAUTH_EXPIRES_MS,
        }
        if credential == "claude_oauth_expired":
            # ``refresh_owner: gateway`` makes the gateway refresh it; a login
            # copied from a workstation is renewed there instead (503 wait).
            payload = {
                "access": MODEL_OAUTH_ACCESS,
                "refresh": MODEL_OAUTH_REFRESH,
                "expires": int(time.time() * 1000) - 60_000,
                "refresh_owner": "gateway",
            }
        return crud_ai_model.create_with_account(
            db=db,
            obj_in={
                "name": f"Golden subscription model {alias}",
                "provider_name": spec.get("provider_name", "anthropic"),
                "model_identifier": spec["model_identifier"],
                "credential_type": ANTHROPIC_CLAUDE_CODE_OAUTH_CREDENTIAL_TYPE,
                "credential_payload": payload,
                "api_endpoint": upstream_root if point else None,
                "meta_data": meta,
            },
            account_id=str(account_id),
        )
    if credential == "runner":
        # A local model behind a runner: no credential, and the endpoint is
        # the runner's view of it. It is the loopback upstream's, so a
        # request the gateway sent there itself would show up as captured.
        return crud_ai_model.create_with_account(
            db=db,
            obj_in={
                "name": f"Golden runner model {alias}",
                "provider_name": "openai",
                "model_identifier": spec.get("model_identifier", "gpt-4o-mini"),
                "endpoint_type": "runner",
                "runner_id": spec["runner_id"],
                "api_endpoint": upstream_base_url,
                "meta_data": meta,
            },
            account_id=str(account_id),
        )
    if credential == "codex_oauth":
        return crud_ai_model.create_with_account(
            db=db,
            obj_in={
                "name": f"Golden Codex subscription model {alias}",
                "provider_name": spec.get("provider_name", "openai-codex"),
                "model_identifier": spec["model_identifier"],
                "credential_type": OPENAI_CODEX_OAUTH_CREDENTIAL_TYPE,
                "credential_payload": {
                    "access": MODEL_OAUTH_ACCESS,
                    "account_id": CODEX_ACCOUNT_ID,
                    "expires": _MODEL_OAUTH_EXPIRES_MS,
                },
                "meta_data": meta,
            },
            account_id=str(account_id),
        )
    raise ValueError(f"unknown model credential kind {credential!r}")


def _seed_agent(db: Session, user: Any, spec: dict[str, Any]) -> Any:
    """Create one managed agent from a seed mapping."""
    owner_id = user.id if spec.get("owned") else None
    if spec.get("owner") == "other_user":
        owner_id = _seed_other_user(db, user).id
    elif spec.get("owner") is not None:
        raise ValueError(f"unknown agent owner {spec['owner']!r}")
    agent = crud_managed_agent.create_custom_agent(
        db,
        account_id=user.account_id,
        display_name=spec.get("display_name", f"Golden agent {spec['name']}"),
        owner_user_id=owner_id,
        agent_kind=spec.get("agent_kind"),
    )
    state = spec.get("lifecycle_state")
    if state and state != "active":
        crud_managed_agent.update_operator_state(
            db,
            account_id=str(user.account_id),
            agent_id=str(agent.id),
            lifecycle_state=state,
        )
    return agent


def _seed_other_user(db: Session, user: Any) -> Any:
    """A second user in the fixture user's account (not the key's creator)."""
    from preloop.models.crud import crud_user

    return crud_user.create(
        db,
        obj_in={
            "account_id": user.account_id,
            "email": "golden-owner@example.com",
            "username": "golden-owner",
            "full_name": "Golden agent owner",
            "is_active": True,
            "email_verified": True,
            "hashed_password": "unused",
            "user_source": "local",
        },
    )


def _flow_agent_config(spec: dict[str, Any]) -> dict[str, Any]:
    """The flow's ``agent_config``, with any execution ``limits`` merged in."""
    config: dict[str, Any] = {"host_exec_profile": "codex-review"}
    if spec.get("limits"):
        config["limits"] = dict(spec["limits"])
    return config


def _seed_flow_execution(
    db: Session, user: Any, spec: dict[str, Any], models: dict[str, Any]
) -> tuple[Any, Any]:
    """Create one flow and one execution of it."""
    from preloop.models.schemas.flow import FlowCreate
    from preloop.models.schemas.flow_execution import FlowExecutionCreate

    model_alias = spec.get("model")
    flow = crud_flow.create(
        db=db,
        flow_in=FlowCreate(
            name="Golden flow",
            prompt_template="Review",
            trigger_event_source="github",
            trigger_event_types=["pull_request_opened"],
            agent_type="codex",
            agent_config=_flow_agent_config(spec),
            allowed_mcp_servers=[],
            allowed_mcp_tools=[],
            account_id=user.account_id,
            ai_model_id=models[model_alias].id if model_alias else None,
        ),
        account_id=user.account_id,
        created_by_user_id=user.id,
    )
    execution = crud_flow_execution.create(
        db,
        FlowExecutionCreate.model_validate(
            {"flow_id": flow.id, "status": spec.get("status", "RUNNING")}
        ),
    )
    db.flush()
    return flow, execution


def _seed_key(
    db: Session,
    user: Any,
    seed: Any,
    *,
    agents: dict[str, Any],
    flow: Any,
    execution: Any,
    runtime_session: Any,
) -> tuple[Any, str]:
    """Mint the request's runtime key in the state ``seed.key`` describes."""
    spec = seed.key
    context: dict[str, Any] = dict(spec.get("context") or {})
    if seed.principal is not None:
        context["runtime_principal"] = seed.principal
    agent_name = spec.get("agent")
    if agent_name:
        agent = agents[agent_name]
        context["managed_agent_id"] = str(agent.id)
        context["runtime_principal"] = {
            "type": agent.session_source_type,
            "id": agent.session_source_id,
            "name": agent.display_name,
        }
    if spec.get("missing_agent"):
        context["managed_agent_id"] = MISSING_AGENT_ID
    if spec.get("flow_principal"):
        assert execution is not None, "flow_principal needs seed.flow_execution"
        context.update(
            {
                "flow_execution_id": str(execution.id),
                "flow_id": str(flow.id),
                "runtime_principal": {
                    "type": "flow_execution",
                    "id": str(execution.id),
                    "name": flow.name,
                    "user_id": str(user.id),
                },
            }
        )
    if spec.get("runtime_session"):
        assert runtime_session is not None, "key pin needs seed.runtime_session"
        context["runtime_session_id"] = str(runtime_session.id)

    scopes = spec.get("scopes")
    trusted = spec.get("trusted_upstream")
    if trusted is not None:
        from preloop.services.gateway_upstream_identity import (
            TRUSTED_UPSTREAM_SCOPE,
            hash_upstream_secret,
        )

        if trusted.get("scope", True):
            scopes = [*(scopes or []), TRUSTED_UPSTREAM_SCOPE]
        if trusted.get("secret"):
            context["trusted_upstream_secret_hash"] = hash_upstream_secret(
                UPSTREAM_SECRET
            )
        if trusted.get("per_subject_budget"):
            context["per_subject_budget"] = dict(trusted["per_subject_budget"])

    kwargs: dict[str, Any] = {
        "name": "Golden corpus runtime token",
        "scopes": scopes,
        "context_data": context,
        "restricted_runtime": bool(spec.get("restricted_runtime")),
    }
    if spec.get("expired"):
        kwargs["expires_at"] = datetime.now(UTC).replace(tzinfo=None) - timedelta(
            minutes=1
        )
    if spec.get("cross_account"):
        from tests.cross_account_keys import legacy_cross_account_runtime_key

        other = crud_account.create(
            db, obj_in={"organization_name": "Golden other", "is_active": True}
        )
        api_key, token = legacy_cross_account_runtime_key(
            db, account_id=other.id, user_id=user.id, **kwargs
        )
    else:
        api_key, token = crud_api_key.create_runtime_key(
            db, account_id=str(user.account_id), user_id=str(user.id), **kwargs
        )
    if spec.get("deactivated"):
        crud_api_key.deactivate(db, key_id=api_key.id)
    from preloop.services.subject_governance import (
        SUBJECT_TYPE_API_KEYS,
        SUBJECT_TYPE_FLOWS,
    )

    key_config: dict[str, Any] = {}
    if spec.get("allowed_models") is not None:
        key_config["allowed_models"] = list(spec["allowed_models"])
    if spec.get("context_optimization") is not None:
        key_config["context_optimization"] = dict(spec["context_optimization"])
    if spec.get("tool_enabled_overrides") is not None:
        key_config["tool_enabled_overrides"] = dict(spec["tool_enabled_overrides"])
    if key_config:
        _set_governance(db, user, SUBJECT_TYPE_API_KEYS, str(api_key.id), key_config)
    if spec.get("flow_allowed_models") is not None:
        assert flow is not None, "flow_allowed_models needs seed.flow_execution"
        _set_governance(
            db,
            user,
            SUBJECT_TYPE_FLOWS,
            str(flow.id),
            {"allowed_models": list(spec["flow_allowed_models"])},
        )
    return api_key, token


def _seed_scoped_governance(
    db: Session,
    user: Any,
    block: dict[str, Any],
    *,
    agents: dict[str, Any],
    api_key: Any,
    flow: Any,
) -> None:
    """Store one ``seed.governance`` block at the scope it names."""
    from preloop.services.subject_governance import (
        SUBJECT_TYPE_API_KEYS,
        SUBJECT_TYPE_FLOWS,
        SUBJECT_TYPE_MANAGED_AGENTS,
    )

    scope = block["scope"]
    if scope == "key":
        subject_type, subject_id = SUBJECT_TYPE_API_KEYS, str(api_key.id)
    elif scope == "flow":
        assert flow is not None, "flow governance needs seed.flow_execution"
        subject_type, subject_id = SUBJECT_TYPE_FLOWS, str(flow.id)
    elif scope.startswith("agent:"):
        agent = agents[scope.split(":", 1)[1]]
        subject_type, subject_id = SUBJECT_TYPE_MANAGED_AGENTS, str(agent.id)
    else:
        raise ValueError(f"unknown governance scope {scope!r}")
    _set_governance(db, user, subject_type, subject_id, dict(block["config"]))


#: Environment the ``/version`` route reads at request time: the public URL
#: its download link is built on, and the native-app update contracts.
_PROBE_ENV = (
    "PRELOOP_URL",
    "IOS_LATEST_VERSION",
    "IOS_MIN_VERSION",
    "IOS_APP_STORE_URL",
    "ANDROID_LATEST_VERSION",
    "ANDROID_MIN_VERSION",
    "ANDROID_PLAY_STORE_URL",
)


def _seed_probe(spec: dict[str, Any], monkeypatch: Any) -> None:
    """Fake the stores only the probe routes read (matrix R12, R13).

    ``plugin_status`` replaces the JetStream connection the fleet status
    reader opens with an in-memory bucket holding the given process records,
    each stamped fresh so none is dropped as stale. ``cli_releases``
    replaces the GitHub releases lookup ``/version`` selects the latest CLI
    from, and forgets any cached catalog. ``env`` sets the deploy-time
    variables ``/version`` reads (``_PROBE_ENV``) and clears the rest.
    ``warm_engines`` creates the request and auth engines first, so the
    readiness probe's pool report does not depend on earlier cases.
    """
    from contextlib import asynccontextmanager

    from preloop.config import settings

    status = spec.get("plugin_status")
    if status is not None:
        from pydantic import SecretStr

        from preloop.sync import plugin_status

        monkeypatch.setattr(
            settings, "plugin_status_operator_token", SecretStr(status["token"])
        )
        records = {
            f"process.{worker['worker_id']}": json.dumps(
                {**worker, "updated_at": time.time()}
            ).encode()
            for worker in status.get("workers", [])
        }

        class _Entry:
            def __init__(self, value: bytes) -> None:
                self.value = value

        class _Bucket:
            async def keys(self) -> list[str]:
                return sorted(records)

            async def get(self, key: str) -> _Entry:
                return _Entry(records[key])

        class _JetStream:
            async def key_value(self, bucket: str) -> _Bucket:
                assert bucket == plugin_status.PROCESS_BUCKET, bucket
                return _Bucket()

        @asynccontextmanager
        async def _connection() -> Any:
            yield _JetStream()

        monkeypatch.setattr(plugin_status, "_connection", _connection)
    if spec.get("warm_engines"):
        # The pool report lists only engines this process has created, and
        # which earlier case created which is an accident of test order. A
        # gateway pod that has served a request has the request engine and
        # the credential (auth) engine, so the case starts from that state.
        from preloop.models.db.session import get_auth_session_factory, get_engine

        get_engine()
        get_auth_session_factory()
    if "env" in spec:
        # Deploy-time variables the version route reads per call; a developer
        # shell may carry any of them, so the case sees only its own.
        for name in _PROBE_ENV:
            monkeypatch.delenv(name, raising=False)
        for name, value in spec["env"].items():
            assert name in _PROBE_ENV, f"unknown probe env {name!r}"
            monkeypatch.setenv(name, value)
    releases = spec.get("cli_releases")
    if releases is not None:
        from preloop.services import cli_releases

        catalog = tuple((str(v), bool(default)) for v, default in releases)

        async def _published_releases() -> tuple[tuple[str, bool], ...]:
            return catalog

        monkeypatch.setattr(cli_releases, "_published_releases", _published_releases)
        monkeypatch.setattr(cli_releases, "_expires_at", 0.0)


def _set_governance(
    db: Session, user: Any, subject_type: str, subject_id: str, config: dict[str, Any]
) -> None:
    """Store one subject's governance block in the account's metadata."""
    from preloop.services.subject_governance import set_subject_governance

    account = crud_account.get(db, id=user.account_id)
    assert account is not None
    crud_account.update(
        db,
        db_obj=account,
        obj_in={
            "meta_data": set_subject_governance(
                account.meta_data or {},
                subject_type=subject_type,
                subject_id=subject_id,
                config=config,
            )
        },
    )


def _mark_responses_absent(model: Any) -> None:
    """Remember that the model's upstream has no ``/responses`` endpoint."""
    from preloop.services.openai_responses_passthrough import (
        capability_cache_key,
        mark_responses_api_absent,
    )

    mark_responses_api_absent(capability_cache_key(model))


def _mint_deepseek_reasoning(model: Any, account_id: Any, spec: dict[str, Any]) -> str:
    """Encrypt a reasoning item as the gateway returned it on an earlier turn.

    The envelope is bound to the account, the model row and its endpoint, so
    it can only be minted once the model exists. Returns the item's
    ``encrypted_content``.
    """
    from preloop.services.deepseek_responses_reasoning import (
        DeepSeekResponsesReasoning,
    )

    bridge = DeepSeekResponsesReasoning.for_model(model, account_id)
    assert bridge is not None, "deepseek_reasoning needs a DeepSeek primary model"
    item = bridge.output_item(
        spec["reasoning_content"],
        call_ids=list(spec.get("call_ids", [])),
        assistant_text=spec.get("assistant_text", ""),
        item_id=spec["item_id"],
    )
    return str(item["encrypted_content"])


def _point_deepseek_hosts(mode: str, upstream_root: str, monkeypatch: Any) -> None:
    """Treat the loopback host as DeepSeek's own API.

    ``reasoning_effort`` is forwarded, and ``json_schema`` downgraded to JSON
    mode, only for hosts in two module constants read at call time.
    """
    if mode != "loopback":
        raise ValueError(f"unknown deepseek_hosts mode {mode!r}")
    from urllib.parse import urlsplit

    from preloop.services import openai_gateway

    host = urlsplit(upstream_root).hostname or ""
    for name in ("_DEEPSEEK_EFFORT_HOSTS", "_JSON_OBJECT_ONLY_HOSTS"):
        monkeypatch.setattr(
            openai_gateway, name, getattr(openai_gateway, name) | {host}
        )


def _point_at_tls_upstream(
    mode: str, tls_base_url: str, ca_path: str, monkeypatch: Any
) -> str:
    """Trust the upstream's CA and return its HTTPS base URL.

    ``SSL_CERT_FILE`` is the operator's way to mount a private CA
    (``preloop.services.tls_verify``); the gateway applies it only to custom
    upstreams.
    """
    assert mode == "custom_ca", f"unknown upstream_tls mode {mode!r}"
    assert tls_base_url and ca_path, "upstream_tls needs the HTTPS listener"
    monkeypatch.setenv("SSL_CERT_FILE", ca_path)
    return tls_base_url


def _admit_qwen_hosts(mode: str, monkeypatch: Any) -> None:
    """Accept the loopback host where only ``*.aliyuncs.com`` is allowed.

    ``validate_qwen_endpoint`` guards ``qwen`` model rows on create and
    update; the gateway itself does not re-check the host per request, so
    this matters only while seeding. Like the DeepSeek hosts, the Rust
    gateway must take this host set from configuration.
    """
    assert mode == "loopback", f"unknown qwen_hosts mode {mode!r}"
    from preloop.services import ai_model_provider

    allowed = ai_model_provider._is_qwen_allowed_host
    monkeypatch.setattr(
        ai_model_provider,
        "_is_qwen_allowed_host",
        lambda host: host == "127.0.0.1" or allowed(host),
    )


def _point_opencode_zen(mode: str, upstream_base_url: str, monkeypatch: Any) -> None:
    """Make the loopback base the OpenCode Zen endpoint.

    The gateway relays the caller's identity headers only to that exact
    endpoint (``https://opencode.ai/zen/v1``), a module constant.
    """
    assert mode == "loopback", f"unknown opencode_zen mode {mode!r}"
    from preloop.services import model_api_protocol, openai_gateway

    monkeypatch.setattr(openai_gateway, "OPENCODE_ZEN_ENDPOINT", upstream_base_url)
    monkeypatch.setattr(model_api_protocol, "OPENCODE_ZEN_ENDPOINT", upstream_base_url)


def _fake_azure_identity(mode: str, monkeypatch: Any) -> None:
    """Replace the Azure identity chain the Entra ID token comes from.

    Production builds a ``DefaultAzureCredential``; a pod's workload
    identity is not something a loopback can stand in for, so the chain is
    swapped at the module's own seam (``azure_entra.credential_factory``).
    """
    from types import SimpleNamespace

    from preloop.services import azure_entra

    class _Identity:
        def get_token(self, *_scopes: str) -> Any:
            if mode == "fail":
                raise RuntimeError("no managed identity endpoint")
            return SimpleNamespace(
                token=AZURE_ENTRA_TOKEN, expires_on=int(time.time()) + 3600
            )

    assert mode in {"ok", "fail"}, f"unknown azure_entra mode {mode!r}"
    azure_entra.reset_token_cache()
    monkeypatch.setattr(
        azure_entra, "credential_factory", lambda _client_id: _Identity()
    )


def _point_anthropic_hosts(mode: str, upstream_root: str, monkeypatch: Any) -> None:
    """Point every fixed Anthropic URL the gateway calls at the loopback.

    They are module constants rather than settings, read at call time: the
    subscription passthrough base (which the Claude-family probe and seat
    traffic build on), the Claude Code token endpoint and the OAuth profile
    endpoint.
    """
    if mode != "loopback":
        raise ValueError(f"unknown anthropic_hosts mode {mode!r}")
    from preloop.services import claude_profile, openai_gateway, secret_service

    monkeypatch.setattr(
        openai_gateway, "ANTHROPIC_OAUTH_PASSTHROUGH_BASE_URL", upstream_root
    )
    monkeypatch.setattr(
        secret_service,
        "ANTHROPIC_CLAUDE_CODE_TOKEN_URL",
        f"{upstream_root}/v1/oauth/token",
    )
    monkeypatch.setattr(
        claude_profile, "PROFILE_URL", f"{upstream_root}/api/oauth/profile"
    )


def _seed_runner(
    db: Session, account_id: Any, spec: dict[str, Any], runner: Any, monkeypatch: Any
) -> Any:
    """Register a runner and route the runner proxy's NATS hop to the fake."""
    from preloop.models.crud.flow_runner import crud_flow_runner
    from preloop.services import runner_model_proxy

    state = spec.get("state", "online")
    if state not in {"online", "deleted"}:
        raise ValueError(f"unknown runner state {state!r}")
    assert runner is not None, "seed.runner needs the golden runner fixture"
    monkeypatch.setattr(runner_model_proxy, "nats", runner.module())
    return crud_flow_runner.create(
        db,
        obj_in={
            "name": "Golden runner",
            "account_id": account_id,
            "token_hash": "golden-runner-token-hash",
        },
    )


#: When every seeded note was written: fixed, so the delivered block and the
#: hash of the request carrying it are the same every run.
_NOTE_CREATED_AT = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def _seed_note(
    db: Session,
    user: Any,
    spec: dict[str, Any],
    *,
    agents: dict[str, Any],
    runtime_session: Any,
) -> Any:
    """Queue one pending operator note, as the notes API does."""
    from preloop.models.crud import crud_agent_control_command
    from preloop.services import operator_notes

    target = spec.get("target", "agent:a")
    agent = None
    session = None
    if target.startswith("agent:"):
        agent = agents[target.split(":", 1)[1]]
    elif target == "session":
        assert runtime_session is not None, "a session note needs a session"
        session = runtime_session
    else:
        raise ValueError(f"unknown note target {target!r}")
    note_id = spec["note_id"]
    body = spec["body"]
    author = spec.get("author", "Jane Doe")
    note = crud_agent_control_command.create_note(
        db,
        account_id=user.account_id,
        managed_agent_id=agent.id if agent is not None else None,
        runtime_session_id=session.id if session is not None else None,
        note_id=note_id,
        body=body,
        envelope=operator_notes.build_note_envelope(
            note_id=note_id,
            body=body,
            runtime_session_id=str(session.id) if session is not None else None,
            managed_agent_id=str(agent.id) if agent is not None else None,
            author_user_id=None,
            author_display=author,
            author_auth_method="jwt",
            created_at=_NOTE_CREATED_AT,
            expires_at=None,
        ),
        author_display=author,
        author_auth_method="jwt",
        created_by_user_id=None,
        expires_at=None,
        commit=False,
    )
    # The rendered block carries the note's creation time, and the request
    # fingerprint hashes the block: a per-run time would change the hash.
    return crud_agent_control_command.update(
        db, db_obj=note, obj_in={"created_at": _NOTE_CREATED_AT}
    )


def _fail_note_store(monkeypatch: Any) -> None:
    """Make the note store unreachable when the gateway looks for notes."""
    from sqlalchemy.exc import OperationalError

    from preloop.services import operator_notes

    def unreachable(*_args: Any, **_kwargs: Any) -> Any:
        raise OperationalError(
            "SELECT agent_control_command", {}, Exception("golden store down")
        )

    monkeypatch.setattr(
        operator_notes.crud_agent_control_command,
        "list_deliverable_notes",
        unreachable,
    )


def _point_codex_hosts(
    mode: str, upstream_root: str, ws_root: str, monkeypatch: Any
) -> None:
    """Point every fixed ChatGPT Codex URL the gateway calls at the loopback.

    Module constants read at call time: the Responses backend (HTTP), its
    WebSocket, the model catalog and the subscription's token endpoint. A
    refresh is never expected (the seeded token does not expire); pointing
    it here makes one an unscripted loopback request instead of a call to
    the real host.
    """
    if mode != "loopback":
        raise ValueError(f"unknown codex_hosts mode {mode!r}")
    from preloop.services import (
        codex_discovery,
        codex_upstream_ws,
        openai_gateway,
        secret_service,
    )

    assert ws_root, "codex_hosts needs the WebSocket upstream"
    path = "/backend-api/codex"
    monkeypatch.setattr(
        openai_gateway, "CODEX_RESPONSES_URL", f"{upstream_root}{path}/responses"
    )
    monkeypatch.setattr(codex_upstream_ws, "CODEX_WS_URL", f"{ws_root}{path}/responses")
    monkeypatch.setattr(
        codex_discovery, "_CODEX_MODELS_URL", f"{upstream_root}{path}/models"
    )
    monkeypatch.setattr(
        secret_service, "OPENAI_CODEX_TOKEN_URL", f"{upstream_root}/oauth/token"
    )


def _revoke_bindings_during_catalog_fetch(
    db: Session, user: Any, agents: dict[str, Any], monkeypatch: Any
) -> None:
    """Revoke every agent's model bindings while the Codex catalog loads.

    The gateway reads the subscription binding, releases the database for
    the catalog fetch and reads it again afterwards; an operator's change
    in between is what ``codex_catalog_binding_changed`` guards. The fetch
    runs for real against the loopback, then the bindings go, before the
    gateway's second read.
    """
    from preloop.services import codex_discovery

    real_fetch = codex_discovery.fetch_codex_catalog

    def fetch_then_revoke(*args: Any, **kwargs: Any) -> Any:
        entries = real_fetch(*args, **kwargs)
        for agent in agents.values():
            crud_managed_agent_ai_model_binding.replace_for_agent(
                db,
                account_id=str(user.account_id),
                agent_id=str(agent.id),
                bindings=[],
                commit=False,
            )
        db.flush()
        return entries

    monkeypatch.setattr(codex_discovery, "fetch_codex_catalog", fetch_then_revoke)


def _seed_claude_org(db: Session, user: Any, spec: dict[str, Any]) -> tuple[str, str]:
    """Connect a Claude organization the way the admin API does.

    Mirrors ``api/endpoints/claude_org_connections.py``: a binding key owned
    by the account, carrying the organization UUID, and the connection row.
    Profile lookups are cached per process, so the cache is cleared too.

    Returns:
        The signed connection header and the binding key's token.
    """
    from preloop.models.crud import crud_claude_org_connection
    from preloop.services import gateway_claude_seat_auth as seat

    organization = spec["organization_uuid"]
    binding, binding_token = crud_api_key.create_runtime_key(
        db,
        name="Claude organization: Golden",
        account_id=str(user.account_id),
        user_id=str(user.id),
        scopes=[],
        context_data={"claude_organization_uuid": organization},
    )
    connection = crud_claude_org_connection.create_for_account(
        db,
        account_id=user.account_id,
        api_key_id=binding.id,
        fields={"name": "Golden", "claude_organization_uuid": organization},
        commit=False,
    )
    seat.default_profile_cache.clear()
    return seat.connection_header_value(connection.id), binding_token


def _seed_idp(db: Session, api_key: Any, spec: dict[str, Any], monkeypatch: Any) -> str:
    """Register a customer IdP bound to ``api_key`` and mint its JWT.

    Discovery and JWKS come from the suite's in-process stub
    (``tests/services/idp_test_keys.py``), installed as the verifier's
    cache, so no network or TLS is involved and the signing key never
    reaches a fixture: the token is a credential and is masked like one.
    """
    from preloop.models.crud import crud_gateway_identity_provider
    from preloop.services import gateway_idp_auth
    from preloop.services.gateway_idp_auth import JwksCache
    from tests.services.idp_test_keys import (
        AUDIENCE,
        ISSUER,
        OTHER_RSA_KEY,
        StubIdp,
        claims,
        sign,
    )

    crud_gateway_identity_provider.create_for_account(
        db,
        account_id=api_key.account_id,
        audiences=[AUDIENCE],
        fields={"name": "Golden IdP", "issuer": ISSUER, "api_key_id": api_key.id},
        commit=False,
    )
    monkeypatch.setattr(
        gateway_idp_auth,
        "default_jwks_cache",
        JwksCache(fetcher=StubIdp(fail=bool(spec.get("issuer_down")))),
    )
    kind = spec.get("token", "valid")
    if kind == "valid":
        return sign(claims())
    if kind == "wrong_audience":
        return sign(claims(aud="some-other-client"))
    if kind == "foreign_key":
        return sign(claims(), key=OTHER_RSA_KEY)
    raise ValueError(f"unknown IdP token kind {kind!r}")


def _seed_oauth_mcp_token(db: Session, user: Any, spec: dict[str, Any]) -> str:
    """Create the OAuth MCP access token the bearer carries."""
    from preloop.models.crud.oauth_mcp_token import crud_oauth_mcp_access_token

    state = spec.get("state", "valid")
    row = crud_oauth_mcp_access_token.create(
        db,
        token=OAUTH_MCP_TOKEN,
        client_id="golden-client",
        user_id=user.id,
        account_id=user.account_id,
        scopes=["mcp:read"],
        expires_at=int(time.time()) - 60 if state == "expired" else None,
    )
    if state == "revoked":
        crud_oauth_mcp_access_token.revoke(db, obj=row)
    return OAUTH_MCP_TOKEN


def _paired_chat_token(user: Any, spec: dict[str, Any]) -> str:
    """Mint a paired-chat user token scoped to one gateway route."""
    from preloop.api.auth.jwt import create_access_token

    return create_access_token(
        {
            "sub": str(user.id),
            "purpose": "channel_action",
            "channel_method": spec.get("method", "POST"),
            "channel_path": spec.get("path", "/openai/v1/chat/completions"),
        },
        auth_generation=user.auth_generation,
        auth_context={"amr": ["chat"]},
    )


def _execution_marker(
    account_id: Any, flow: Any, execution: Any, *, forged: str
) -> str:
    """Sign an execution marker, or forge one with the wrong secret."""
    from preloop.services.host_exec_gateway import mint_execution_marker

    marker = mint_execution_marker(
        account_id=account_id, flow_id=flow.id, execution_id=execution.id
    )
    if forged == "valid":
        return marker
    if forged != "forged":
        raise ValueError(f"unknown marker kind {forged!r}")
    import jwt

    claims = jwt.decode(marker, options={"verify_signature": False})
    return jwt.encode(claims, "not-the-server-secret", algorithm="HS256")
