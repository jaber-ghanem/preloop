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
)
from preloop.services.secret_service import ANTHROPIC_CLAUDE_CODE_OAUTH_CREDENTIAL_TYPE

from .recorder import BEARER_PLACEHOLDER, MARKER_PLACEHOLDER, TOKEN_PLACEHOLDER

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

#: Bearer value of the OAuth MCP access token cases. No ``.`` so JWT decoding
#: fails fast and resolution falls through to the OAuth token lookup.
OAUTH_MCP_TOKEN = "golden-oauth-mcp-token"

#: A managed agent id that names no row, for the missing-agent rejection.
MISSING_AGENT_ID = "00000000-0000-4000-8000-00000000dead"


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
) -> SeededCase:
    """Build the account state a fixture's ``seed`` block describes.

    Args:
        db: The session owning the test transaction.
        user: The fixture user; its account owns everything seeded.
        seed: The case's ``SeedSpec``.
        upstream_base_url: The loopback ``/v1`` base URL.
        monkeypatch: Used to apply ``seed.settings`` for this case only.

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

    primary = {
        "alias": seed.alias,
        "provider_name": seed.provider_name,
        "model_identifier": seed.model_identifier,
        "gateway_meta": seed.gateway_meta,
        "extra_meta": seed.extra_meta,
        "credential": seed.credential,
        "point_at_upstream": seed.point_at_upstream,
    }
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

    _api_key, runtime_token = _seed_key(
        db,
        user,
        seed,
        agents=agents,
        flow=flow,
        execution=execution,
        runtime_session=runtime_session,
    )

    bearer = runtime_token
    if seed.bearer == "oauth_mcp":
        bearer = _seed_oauth_mcp_token(db, user, seed.oauth_mcp or {})
    elif seed.bearer == "paired_chat":
        bearer = _paired_chat_token(user, seed.paired_chat or {})
    elif seed.bearer != "runtime_key":
        raise ValueError(f"unknown bearer kind {seed.bearer!r}")

    substitutions = {
        BEARER_PLACEHOLDER: f"Bearer {bearer}",
        TOKEN_PLACEHOLDER: bearer,
    }
    credentials = {
        MODEL_API_KEY: "<credential:model_api_key>",
        MODEL_OAUTH_ACCESS: "<credential:model_oauth_access>",
        bearer: "<credential:gateway_bearer>",
    }
    secrets = [bearer, runtime_token, MODEL_API_KEY, MODEL_OAUTH_ACCESS]
    if seed.marker is not None:
        assert flow is not None and execution is not None, "marker needs a flow"
        marker = _execution_marker(account_id, flow, execution, forged=seed.marker)
        substitutions[MARKER_PLACEHOLDER] = marker
        credentials[marker] = "<credential:execution_marker>"
        secrets.append(marker)

    observe: dict[str, Any] = {}
    if "ai_model" in seed.observe:
        observe["ai_model"] = True
    if "model_binding" in seed.observe:
        observe["agent_ids"] = [str(agent.id) for agent in agents.values()]
    db.flush()
    return SeededCase(
        substitutions=substitutions,
        credentials=credentials,
        literals=literals,
        observe=observe,
        secrets=secrets,
    )


def _seed_model(
    db: Session,
    account_id: Any,
    spec: dict[str, Any],
    upstream_base_url: str,
    upstream_root: str,
) -> Any:
    """Create one model from a seed mapping."""
    credential = spec.get("credential", "api_key")
    point = spec.get("point_at_upstream", True)
    alias = spec["alias"]
    gateway: dict[str, Any] = {"enabled": True, "provider_adapter": "preloop"}
    if alias:
        gateway["model_alias"] = alias
    gateway.update(spec.get("gateway_meta") or {})
    meta: dict[str, Any] = {"gateway": gateway, **(spec.get("extra_meta") or {})}
    if credential == "api_key":
        return seed_gateway_model(
            db,
            account_id,
            alias=alias,
            provider_name=spec.get("provider_name", "openai"),
            model_identifier=spec.get("model_identifier", "gpt-4o-mini"),
            api_endpoint=upstream_base_url if point else None,
            gateway_meta=spec.get("gateway_meta"),
            extra_meta=spec.get("extra_meta"),
            api_key=MODEL_API_KEY,
            omit_alias=not alias,
        )
    if credential == "claude_oauth":
        # The subscription passthrough appends ``/v1/messages`` itself, so it
        # is pointed at the upstream root rather than the ``/v1`` base.
        return crud_ai_model.create_with_account(
            db=db,
            obj_in={
                "name": f"Golden subscription model {alias}",
                "provider_name": spec.get("provider_name", "anthropic"),
                "model_identifier": spec["model_identifier"],
                "credential_type": ANTHROPIC_CLAUDE_CODE_OAUTH_CREDENTIAL_TYPE,
                "credential_payload": {
                    "access": MODEL_OAUTH_ACCESS,
                    "expires": _MODEL_OAUTH_EXPIRES_MS,
                },
                "api_endpoint": upstream_root if point else None,
                "meta_data": meta,
            },
            account_id=str(account_id),
        )
    raise ValueError(f"unknown model credential kind {credential!r}")


def _seed_agent(db: Session, user: Any, spec: dict[str, Any]) -> Any:
    """Create one managed agent from a seed mapping."""
    agent = crud_managed_agent.create_custom_agent(
        db,
        account_id=user.account_id,
        display_name=spec.get("display_name", f"Golden agent {spec['name']}"),
        owner_user_id=user.id if spec.get("owned") else None,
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
            agent_config={"host_exec_profile": "codex-review"},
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

    kwargs: dict[str, Any] = {
        "name": "Golden corpus runtime token",
        "scopes": spec.get("scopes"),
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
    allowed = spec.get("allowed_models")
    if allowed is not None:
        from preloop.services.subject_governance import (
            SUBJECT_TYPE_API_KEYS,
            set_subject_governance,
        )

        account = crud_account.get(db, id=user.account_id)
        assert account is not None
        crud_account.update(
            db,
            db_obj=account,
            obj_in={
                "meta_data": set_subject_governance(
                    account.meta_data or {},
                    subject_type=SUBJECT_TYPE_API_KEYS,
                    subject_id=str(api_key.id),
                    config={"allowed_models": list(allowed)},
                )
            },
        )
    return api_key, token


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
