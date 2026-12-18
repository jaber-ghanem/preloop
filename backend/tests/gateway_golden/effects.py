"""Read back the rows a gateway request wrote, projected to contract fields.

Matrix section 7 is the half of the drop-in contract that is invisible on the
wire: a Rust gateway can return byte-identical SSE and still bill the wrong
account, lose the cache-token split, or forget to reopen a runtime session.
G4 is the gate for that, so every fixture carries a projection of the rows its
request produced.

Projection is allowlist-driven (see ``corpus.API_USAGE_FIELDS``). Reads go
through ``preloop.models.crud`` per ``AGENTS.md`` rather than through ad-hoc
``db.query(ApiUsage)`` calls, which is also what lets one definition replace
the ~35 private ``_latest_usage``/``_usage_rows`` helpers in the suite.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, cast
from uuid import UUID

from sqlalchemy.orm import Session

from preloop.models.crud import (
    crud_ai_model,
    crud_api_usage,
    crud_audit_log,
    crud_budget_spend,
    crud_flow_execution,
    crud_flow_execution_log,
    crud_gateway_subject,
    crud_managed_agent_ai_model_binding,
    crud_runtime_session,
    crud_runtime_session_activity,
    crud_secret_reference,
    crud_session_search_document,
)
from preloop.models.models.session_search_document import (
    SOURCE_KIND_GATEWAY_INTERACTION,
    SOURCE_KIND_SESSION_SUMMARY,
)

from .corpus import API_USAGE_FIELDS, API_USAGE_META_KEYS, RUNTIME_SESSION_FIELDS

#: Upper bound on rows read back per table. A single recorded request writes
#: a handful; anything beyond this means the fixture is not isolated.
_ROW_LIMIT = 50


def api_usage_rows(
    db: Session,
    account_id: UUID | None = None,
    *,
    endpoint: str | None = None,
) -> list[Any]:
    """Return gateway usage rows, oldest first.

    Args:
        db: The session owning the test transaction.
        account_id: Restrict to one account. Omit inside a rolled-back test
            transaction that only ever holds one account's rows.
        endpoint: Restrict to one gateway route.

    Returns:
        The matching rows, oldest first.
    """
    rows = crud_api_usage.get_multi(
        db,
        account_id=str(account_id) if account_id else None,
        limit=_ROW_LIMIT,
    )
    if endpoint is not None:
        rows = [row for row in rows if row.endpoint == endpoint]
    return sorted(rows, key=lambda row: row.timestamp)


def latest_api_usage(db: Session, account_id: UUID) -> Any | None:
    """Return the account's most recent gateway usage row, if any."""
    rows = api_usage_rows(db, account_id)
    return rows[-1] if rows else None


def runtime_session_rows(db: Session, account_id: UUID) -> list[Any]:
    """Return the account's runtime sessions, ordered by source id.

    Not by start time: a subagent's first turn creates its parent's row in
    the same request, and the two start within microseconds of each other in
    an order the contract does not promise. A parent's source id is a prefix
    of its child's, so it sorts first.
    """
    rows = crud_runtime_session.get_multi(
        db, account_id=str(account_id), limit=_ROW_LIMIT
    )
    return sorted(rows, key=lambda row: row.session_source_id)


#: ``ApiUsage.meta_data`` keys a fixture opts into with ``observe:
#: usage_details``. Every usage row carries ``usage_details`` (the merged
#: provider usage block), so making it contract for all fixtures would
#: rewrite every one of them; the provider-adapter fixtures that pin what
#: lands there (OpenRouter's reported cost, Model Studio's cache mode, the
#: serving provider) ask for it.
USAGE_DETAIL_META_KEYS = ("usage_details", "upstream_provider")

#: More ``ApiUsage.meta_data`` keys, for ``observe: governance_meta``: the
#: truncation evidence, the warnings a row carries, and the budget decision.
GOVERNANCE_META_KEYS = ("context_truncated_suspected", "usage_warnings", "budget")


#: More ``ApiUsage.meta_data`` keys, for ``observe: accounting_meta``: how the
#: row was priced, the retry fingerprint, and the token-consistency warnings.
ACCOUNTING_META_KEYS = (
    "purpose",
    "request_fingerprint",
    "retry_of_api_usage_id",
    "pricing_override_id",
    "pricing_snapshot",
    "billing_path",
    "subscription_use",
    "usage_warnings",
    "usage_details",
)


def project_client_version_log(db: Session, account_id: Any) -> list[dict[str, Any]]:
    """Project the ``/version`` check-in rows (matrix R13).

    Every check-in writes one row, attributed or not, so the projection reads
    every row the test transaction holds and reports whether each names the
    case's account rather than the id itself.
    """
    from preloop.models.crud.base import CRUDBase
    from preloop.models.models.client_version_log import ClientVersionLog

    rows = CRUDBase(ClientVersionLog).get_multi(db, limit=_ROW_LIMIT)
    return [
        {
            "client_version": row.client_version,
            "organization_identifier": row.organization_identifier,
            "project_identifier": row.project_identifier,
            "ip_address": row.ip_address,
            "attributed_to_account": (
                None
                if row.account_id is None
                else str(row.account_id) == str(account_id)
            ),
        }
        for row in sorted(rows, key=lambda r: r.id)
    ]


def project_budget_spend(row: Any) -> dict[str, Any]:
    """Project one spend bucket the usage write rolled the request into."""
    return {
        "subject_type": row.subject_type,
        "subject_id": str(row.subject_id) if row.subject_id else None,
        "model_alias": row.model_alias,
        "period": getattr(row.period, "value", row.period),
        "spend_usd": row.spend_usd,
    }


def project_api_usage(
    row: Any, extra_meta_keys: tuple[str, ...] = ()
) -> dict[str, Any]:
    """Project one ``ApiUsage`` row onto the accounting contract fields."""
    projected: dict[str, Any] = {
        name: getattr(row, name, None) for name in API_USAGE_FIELDS
    }
    meta = getattr(row, "meta_data", None) or {}
    projected["meta_data"] = {
        key: meta[key]
        for key in (*API_USAGE_META_KEYS, *extra_meta_keys)
        if key in meta
    }
    return projected


def project_runtime_session(row: Any) -> dict[str, Any]:
    """Project one ``RuntimeSession`` row onto the session-identity contract."""
    return {name: getattr(row, name, None) for name in RUNTIME_SESSION_FIELDS}


def project_flow_execution(db: Session, execution_id: str) -> dict[str, Any]:
    """Project a flow execution onto the governance contract.

    The ceilings, the failure breaker and the context checks all end an
    execution; the status, the category and the milestone log are how the
    operator finds out why.
    """
    from preloop.models.models import FlowExecutionLog

    execution = crud_flow_execution.get(db, id=execution_id)
    assert execution is not None
    receipt = getattr(execution, "startup_receipt", None) or {}
    milestones = (
        db.query(FlowExecutionLog)
        .filter(
            FlowExecutionLog.execution_id == execution.id,
            FlowExecutionLog.log_type == "milestone",
        )
        .all()
    )
    return {
        "status": execution.status,
        "failure_category": getattr(execution, "failure_category", None),
        "error_message": getattr(execution, "error_message", None),
        "context_truncated_suspected": receipt.get("context_truncated_suspected"),
        "milestones": sorted(
            (cast(dict[str, Any], m.metadata_) or {}).get("milestone") or m.message
            for m in milestones
        ),
    }


def project_ai_model(row: Any) -> dict[str, Any]:
    """Project one ``AIModel`` row onto the model-inventory contract.

    Autoregistration (matrix M7) is a write the client never sees: the proof
    that it happened is the sibling row, its alias, the secret it shares with
    the template, and the markers it carries.
    """
    meta = getattr(row, "meta_data", None) or {}
    gateway = meta.get("gateway") or {}
    return {
        "model_alias": gateway.get("model_alias"),
        "provider_name": row.provider_name,
        "model_identifier": row.model_identifier,
        "gateway_enabled": gateway.get("enabled"),
        "credentials_secret_id": (
            str(row.credentials_secret_id) if row.credentials_secret_id else None
        ),
        "managed_by": meta.get("managed_by"),
        "upstream_verification": meta.get("upstream_verification"),
    }


def project_model_binding(row: Any) -> dict[str, Any]:
    """Project one managed-agent model binding onto the authorization contract."""
    return {
        "managed_agent_id": str(row.managed_agent_id),
        "ai_model_id": str(row.ai_model_id),
        "config_key": row.config_key,
        "gateway_alias": row.gateway_alias,
        "binding_type": row.binding_type,
        "is_primary": row.is_primary,
        "status": row.status,
    }


def project_gateway_subject(row: Any) -> dict[str, Any]:
    """Project one ``GatewaySubject`` onto the identity contract (matrix A3-A5).

    Trusted upstreams, Claude seats and IdP tokens all resolve a subject
    instead of a Preloop user; which key it hangs off and whether it linked
    to an existing member is the whole of what the gateway decided.
    """
    return {
        "external_subject": row.external_subject,
        "email": row.email,
        "api_key_id": str(row.api_key_id),
        "linked_user": row.linked_user_id is not None,
    }


def project_audit_entry(row: Any) -> dict[str, Any]:
    """Project one audit row onto what an auth refusal must leave behind."""
    details = getattr(row, "details", None) or {}
    return {
        "action": row.action,
        "status": row.status,
        "error_type": details.get("error_type"),
    }


def project_gateway_audit(row: Any) -> dict[str, Any]:
    """Project one ``model_gateway_request`` audit row in full (matrix S5).

    ``audit_log`` keeps its narrow projection for the auth fixtures; this one
    is the gateway's own audit contract, so ``details`` is kept whole.
    """
    return {
        "action": row.action,
        "resource_type": row.resource_type,
        "resource_id": row.resource_id,
        "status": row.status,
        "details": row.details,
    }


def project_activity(row: Any) -> dict[str, Any]:
    """Project one ``RuntimeSessionActivity`` row (matrix S7)."""
    return {
        "activity_type": row.activity_type,
        "status": row.status,
        "summary": row.summary,
        "flow_execution_id": row.flow_execution_id,
        "api_key_bound": row.api_key_id is not None,
        "metadata": row.metadata_,
    }


def project_execution_log(row: Any) -> dict[str, Any]:
    """Project one gateway-written ``FlowExecutionLog`` row (matrix S7).

    Tool evidence is stored as canonical JSON cut into text chunks with its
    SHA-256. The projection joins and parses the chunks, so keys inside the
    evidence stay keys rather than text the normalizer rewrites, and states
    whether the stored hash is the hash of that text: the hash itself covers
    the run's ``api_usage_id`` and changes every run.
    """
    metadata = dict(row.metadata_ or {})
    if row.log_type == "execution_tool_evidence" and "chunks" in metadata:
        chunks = metadata.pop("chunks")
        canonical = "".join(chunks)
        digest = metadata.pop("sha256", None)
        metadata["chunk_count"] = len(chunks)
        metadata["evidence"] = json.loads(canonical)
        metadata["sha256_matches_chunks"] = (
            digest == hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        )
    return {"log_type": row.log_type, "message": row.message, "metadata": metadata}


def project_search_chunk(row: Any) -> dict[str, Any]:
    """Project one ``SessionSearchDocument`` chunk (matrix S4, S8).

    Ids, timestamps, the content hash and the search vector are derived or
    minted per run; ``content`` and ``meta_data`` are what search serves.
    """
    return {
        "source_kind": row.source_kind,
        "chunk_index": row.chunk_index,
        "role": row.role,
        "content": row.content,
        "redaction_state": row.redaction_state,
        "embedding_state": row.embedding_state,
        "model_alias": row.model_alias,
        "provider_name": row.provider_name,
        "status": row.status,
        "meta_data": row.meta_data,
    }


def project_operator_notes(
    db: Session, account_id: UUID, sessions: list[Any], agent_ids: list[str]
) -> dict[str, Any]:
    """Project every operator note and what delivering one wrote (matrix G6).

    The note rows (state, channel, the turn they rode, whether a session was
    bound), the session timeline's ``agent_control_message`` rows, the
    ``agent.note*`` audit rows and each note's search chunks. Delivery
    writes all of them in the request's own transaction.
    """
    from preloop.models.crud import crud_agent_control_command
    from preloop.models.models.session_search_document import (
        SOURCE_KIND_OPERATOR_NOTE,
    )

    notes = [
        note
        for agent_id in agent_ids
        for note in crud_agent_control_command.list_notes(
            db, account_id=account_id, managed_agent_id=agent_id, limit=_ROW_LIMIT
        )
    ]
    notes.sort(key=lambda n: n.command_id)
    entries = crud_audit_log.get_by_account(db, account_id=account_id, limit=_ROW_LIMIT)
    return {
        "notes": [
            {
                "note_id": note.command_id,
                "status": note.status,
                "delivery_channel": note.delivery_channel,
                "delivered_turn_index": note.delivered_turn_index,
                "delivered": note.delivered_at is not None,
                "session_bound": note.runtime_session_id is not None,
            }
            for note in notes
        ],
        "timeline": [
            project_activity(row)
            for session in sessions
            for row in sorted(
                crud_runtime_session_activity.list_for_runtime_session(
                    db,
                    account_id=str(account_id),
                    runtime_session_id=str(session.id),
                    limit=_ROW_LIMIT,
                ),
                key=lambda r: (r.timestamp, r.activity_type),
            )
            if row.activity_type == "agent_control_message"
        ],
        "audit": [
            project_gateway_audit(r)
            for r in sorted(entries, key=lambda r: (r.timestamp, r.id))
            if r.action.startswith("agent.note")
        ],
        "search_chunks": [
            project_search_chunk(chunk)
            for note in notes
            for chunk in crud_session_search_document.list_for_source(
                db, source_kind=SOURCE_KIND_OPERATOR_NOTE, source_id=str(note.id)
            )
        ],
    }


def project_span(span: Any) -> dict[str, Any]:
    """Project one finished OTLP span (matrix S10).

    Start and end times and the trace and span ids are per run; the name,
    kind, status and attributes are what a collector receives.
    """
    attributes = {
        key: list(value) if isinstance(value, tuple) else value
        for key, value in sorted((span.attributes or {}).items())
    }
    return {
        "name": span.name,
        "kind": span.kind.name,
        "status": span.status.status_code.name,
        "attributes": attributes,
        "links": len(span.links or ()),
    }


def _drain_request_started_emits() -> None:
    """Wait for the gateway's request-started emits to run.

    They go to a single-worker executor (``openai_gateway``'s
    ``_GATEWAY_STARTED_EMIT_EXECUTOR``), so a no-op submitted behind them
    finishes only after every earlier emit has.
    """
    from preloop.services import openai_gateway

    openai_gateway._GATEWAY_STARTED_EMIT_EXECUTOR.submit(lambda: None).result(
        timeout=10
    )


def project_model_secret(row: Any) -> dict[str, Any]:
    """Project a model's ``SecretReference`` without its material.

    A credential refresh is invisible on the wire except for the new bearer;
    the version bump and rotation stamp are the durable proof.
    """
    meta = getattr(row, "meta_data", None) or {}
    return {
        "secret_kind": row.secret_kind,
        "status": row.status,
        "version": row.version,
        "rotated": row.rotated_at is not None,
        "credential_type": meta.get("credential_type"),
    }


def project_credential_verdict(row: Any) -> dict[str, Any]:
    """Project a model secret's standing provider verdict, without its text.

    A rejection is set by a 401 (or 402) and cleared by the next success;
    its timestamps and the provider's wording are not contract.
    """
    rejection = row.upstream_credential_rejection
    return {
        "rejected": rejection is not None,
        "status_code": (rejection or {}).get("status_code"),
    }


def collect(
    db: Session, account_id: UUID, *, observe: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Return every recorded side effect for ``account_id``.

    Args:
        db: The session owning the test transaction.
        account_id: Account whose rows to project.
        observe: Opt-in extra projections. ``ai_model: True`` adds the
            account's model rows; ``agent_ids`` adds those agents' bindings;
            ``gateway_subject``, ``audit_log`` and ``model_secret`` add those
            projections; ``usage_details`` adds ``USAGE_DETAIL_META_KEYS`` to
            each usage row's ``meta_data``; ``accounting_meta`` adds
            ``ACCOUNTING_META_KEYS``; ``budget_spend`` adds the spend
            buckets; ``quota_readings``, ``credential_effects``,
            ``unpriced_alert``, ``session_events`` and ``gateway_alerts``
            (lists the seeding
            fills) add what the background writers were handed;
            ``recorded_payload`` (a list the seeding fills) adds the
            payloads usage recording was handed; ``plugin_calls`` (the stub
            plugin's call log) every call into the stub; ``session_titles``
            each session's title and title admission count. Each
            is keyed separately so fixtures that do not ask for it are
            unchanged.

    Returns:
        A mapping with ``api_usage`` and ``runtime_session`` lists, each
        projected onto its allowlisted fields and ordered deterministically,
        plus any requested extra projection.
    """
    db.flush()
    observe = observe or {}
    extra_meta_keys = USAGE_DETAIL_META_KEYS if observe.get("usage_details") else ()
    if observe.get("governance_meta"):
        extra_meta_keys = (*extra_meta_keys, *GOVERNANCE_META_KEYS)
    if observe.get("accounting_meta"):
        extra_meta_keys = (*extra_meta_keys, *ACCOUNTING_META_KEYS)
    seeded = set(observe.get("skip_usage_ids") or [])
    effects: dict[str, Any] = {
        "api_usage": [
            project_api_usage(r, extra_meta_keys)
            for r in api_usage_rows(db, account_id)
            if str(r.id) not in seeded
        ],
        "runtime_session": [
            project_runtime_session(r) for r in runtime_session_rows(db, account_id)
        ],
    }
    if observe.get("flow_execution"):
        effects["flow_execution"] = project_flow_execution(db, observe["execution_id"])
    if "policy_effects" in observe:
        effects["policy_effects"] = list(observe["policy_effects"])
    for captured in (
        "quota_readings",
        "credential_effects",
        "unpriced_alert",
        "session_events",
        "gateway_alerts",
    ):
        if captured in observe:
            effects[captured] = list(observe[captured])
    if observe.get("budget_spend"):
        spend = crud_budget_spend.get_multi(
            db, account_id=str(account_id), limit=_ROW_LIMIT
        )
        effects["budget_spend"] = sorted(
            (project_budget_spend(r) for r in spend),
            key=lambda b: (b["subject_type"], b["model_alias"] or "", b["period"]),
        )
    if "recorded_payload" in observe:
        effects["recorded_payload"] = list(observe["recorded_payload"])
    if observe.get("ai_model"):
        rows = crud_ai_model.get_by_account(db, account_id=account_id)
        effects["ai_model"] = sorted(
            (project_ai_model(r) for r in rows),
            key=lambda m: (m["model_alias"] or "", m["model_identifier"]),
        )
    agent_ids = [str(a) for a in observe.get("agent_ids") or []]
    if agent_ids:
        by_agent = crud_managed_agent_ai_model_binding.list_for_agents(
            db,
            account_id=str(account_id),
            agent_ids=agent_ids,
            include_inactive=True,
        )
        effects["model_binding"] = [
            project_model_binding(row)
            for agent_id in agent_ids
            for row in sorted(
                by_agent.get(agent_id, []),
                key=lambda b: (b.config_key or "", b.gateway_alias or ""),
            )
        ]
    if observe.get("gateway_subject"):
        subjects = crud_gateway_subject.list_for_account(db, account_id=account_id)
        effects["gateway_subject"] = sorted(
            (project_gateway_subject(r) for r in subjects),
            key=lambda s: s["external_subject"],
        )
    if observe.get("audit_log"):
        entries = crud_audit_log.get_by_account(
            db, account_id=account_id, limit=_ROW_LIMIT
        )
        effects["audit_log"] = [
            project_audit_entry(r)
            for r in sorted(entries, key=lambda r: (r.timestamp, r.action))
        ]
    if "credential_effects" in observe:
        verdicts = []
        for model in crud_ai_model.get_by_account(db, account_id=account_id):
            if model.credentials_secret_id is None:
                continue
            secret = crud_secret_reference.get_for_account(
                db,
                secret_id=str(model.credentials_secret_id),
                account_id=str(account_id),
            )
            if secret is not None:
                verdicts.append(project_credential_verdict(secret))
        effects["credential_verdict"] = verdicts
    if observe.get("model_secret"):
        secrets = []
        for model in crud_ai_model.get_by_account(db, account_id=account_id):
            if model.credentials_secret_id is None:
                continue
            secret = crud_secret_reference.get_for_account(
                db,
                secret_id=str(model.credentials_secret_id),
                account_id=str(account_id),
            )
            if secret is not None:
                secrets.append(project_model_secret(secret))
        effects["model_secret"] = secrets
    usage_rows = [r for r in api_usage_rows(db, account_id) if str(r.id) not in seeded]
    sessions = runtime_session_rows(db, account_id)
    if observe.get("gateway_audit"):
        entries = crud_audit_log.get_by_account(
            db, account_id=account_id, limit=_ROW_LIMIT
        )
        effects["gateway_audit"] = [
            project_gateway_audit(r)
            for r in sorted(entries, key=lambda r: (r.timestamp, r.id))
            if r.action == "model_gateway_request"
        ]
    if observe.get("session_activity"):
        effects["session_activity"] = [
            project_activity(row)
            for session in sessions
            for row in sorted(
                crud_runtime_session_activity.list_for_runtime_session(
                    db,
                    account_id=str(account_id),
                    runtime_session_id=str(session.id),
                    limit=_ROW_LIMIT,
                ),
                key=lambda r: (r.timestamp, r.activity_type),
            )
            if row.activity_type == "model_gateway_call"
        ]
    if observe.get("execution_logs"):
        effects["execution_logs"] = [
            project_execution_log(row)
            for log_type in ("model_gateway_call", "execution_tool_evidence")
            for row in crud_flow_execution_log.list_by_type(
                db, execution_id=UUID(observe["execution_id"]), log_type=log_type
            )
        ]
    if observe.get("search_chunks"):
        effects["search_chunks"] = [
            project_search_chunk(chunk)
            for row in usage_rows
            for chunk in crud_session_search_document.list_for_source(
                db, source_kind=SOURCE_KIND_GATEWAY_INTERACTION, source_id=str(row.id)
            )
        ]
    if observe.get("session_summary"):
        effects["session_summary"] = [
            {
                "summary": session.summary,
                "summary_failure_reason": session.summary_failure_reason,
                "summary_updated": session.summary_updated_at is not None,
                "chunks": [
                    project_search_chunk(chunk)
                    for chunk in crud_session_search_document.list_for_source(
                        db,
                        source_kind=SOURCE_KIND_SESSION_SUMMARY,
                        source_id=str(session.id),
                    )
                ],
            }
            for session in sessions
        ]
    if "realtime_events" in observe:
        _drain_request_started_emits()
        effects["realtime_events"] = sorted(
            observe["realtime_events"],
            key=lambda e: (
                e["subject"].split(".", 1)[0],
                str(e["event"].get("topic")),
                str(e["event"].get("type")),
            ),
        )
    if observe.get("session_titles"):
        # Title admission commits through its own session; reread the rows.
        db.expire_all()
        effects["session_titles"] = [
            {
                "session_source_id": session.session_source_id,
                "title": session.title,
                "title_request_count": session.title_request_count,
            }
            for session in runtime_session_rows(db, account_id)
        ]
    if observe.get("operator_notes"):
        effects["operator_notes"] = project_operator_notes(
            db, account_id, sessions, observe.get("note_agent_ids") or []
        )
    if observe.get("runner_timings"):
        effects["runner_timings"] = [
            sorted(((r.meta_data or {}).get("runner_timings") or {}).keys())
            for r in usage_rows
        ]
    if observe.get("client_version_log"):
        effects["client_version_log"] = project_client_version_log(db, account_id)
    if "plugin_calls" in observe:
        effects["plugin_calls"] = list(observe["plugin_calls"])
    if "index_documents" in observe:
        effects["index_documents"] = list(observe["index_documents"])
    if "otlp_spans" in observe:
        effects["otlp_spans"] = sorted(
            (project_span(s) for s in observe["otlp_spans"].get_finished_spans()),
            key=lambda s: (s["name"], s["kind"]),
        )
    return effects
