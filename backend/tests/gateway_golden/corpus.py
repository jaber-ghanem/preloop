"""The golden wire corpus: on-disk format, field allowlists, load and dump.

One JSON document per reserved ``gf.*`` fixture id from the T0.2 matrix
(``docs/architecture/gateway-migration/matrix.md``). Each document records a
complete gateway interaction: what the client sent, what the gateway forwarded
upstream, what the upstream answered, what the client got back, and what the
database held afterwards.

Capture is allowlist-driven rather than "everything we can see". A corpus that
snapshots every response header and every column churns on changes that are
not contract — a new column, a server date header — and the churn trains
reviewers to approve fixture diffs without reading them. The allowlists below
are the drop-in contract from §4 of the migration plan, written out.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CORPUS_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "gateway_golden"

#: Response headers that carry gateway contract. Everything else (``date``,
#: ``server``, ``content-length``) is transport noise. Sourced from matrix G2:
#: warning ordering and the 256-char cap, usage id only on non-streaming
#: ``/openai/v1`` when a row was written, runtime session id on all three
#: prefixes including streaming, and the error-classification headers from
#: ``ModelGatewayAPIError.response_headers``.
HEADER_ALLOWLIST = frozenset(
    {
        "content-type",
        "x-preloop-warning",
        "x-preloop-usage-id",
        "x-preloop-runtime-session-id",
        "x-preloop-error-class",
        "x-preloop-retry-terminal",
        "x-codex-turn-state",
        "x-should-retry",
        "retry-after",
        "www-authenticate",
        # The CORS family (matrix R14). Only a request with an ``Origin``
        # gets any of these, so other fixtures carry none.
        "access-control-*",
        # Anthropic's unified rate-limit telemetry, relayed to Anthropic
        # clients on success and error (matrix R5, G9). A family, not a list:
        # the gateway relays every header with this prefix.
        "anthropic-ratelimit-unified-*",
    }
)

#: Request headers worth recording. Authorization is recorded as a
#: placeholder by the recorder and never as a live token.
REQUEST_HEADER_ALLOWLIST = frozenset(
    {
        "authorization",
        "content-type",
        # Every ``anthropic-*`` header: version and beta, the passthrough's
        # ``anthropic-client-platform``, and the extra client headers the
        # gateway forwards verbatim (matrix A2, P10).
        "anthropic-*",
        "x-api-key",
        # Azure OpenAI's key header (dated api-versions; ``v1`` uses bearer).
        "api-key",
        "x-goog-api-key",
        # OpenRouter app attribution (matrix P5).
        "http-referer",
        "x-title",
        # OpenCode Zen client identity, forwarded only to that host (P2).
        "x-opencode-*",
        "x-preloop-session-id",
        "x-parent-session-id",
        "x-preloop-execution",
        "x-preloop-claude-org",
        "x-preloop-upstream-secret",
        "session-id",
        "thread-id",
        "x-session-id",
        "x-client-request-id",
        # The ChatGPT Codex backend (matrix P8, P9): the subscription's
        # account, the beta and originator the gateway names itself with,
        # and the Codex routing headers it relays from the client.
        "chatgpt-account-id",
        "openai-beta",
        "originator",
        "x-codex-*",
        "x-openai-subagent",
    }
)

#: ``ApiUsage`` columns that form the accounting contract (matrix S1/S2/S11).
API_USAGE_FIELDS = (
    "endpoint",
    "method",
    "status_code",
    "duration",
    "action_type",
    "auth_subject_type",
    "model_alias",
    "provider_name",
    "upstream_request_id",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
    "reasoning_tokens",
    "estimated_cost",
    "currency",
    "cost_source",
    "cost_basis",
    "usage_source",
    "is_retry",
    "error_class",
    "runtime_principal_type",
    "runtime_principal_id",
    "runtime_principal_name",
    "message_count",
    "tool_call_count",
    "ai_model_id",
    "api_key_id",
    "runtime_session_id",
    "flow_id",
    "flow_execution_id",
)

#: ``ApiUsage.meta_data`` sub-keys that are contract. The column also carries
#: diagnostic material that is free to change, so it is never recorded whole.
API_USAGE_META_KEYS = (
    "upstream_credential_type",
    "api_equivalent_cost",
    "usage_estimated",
    "context_optimization",
    "tools_meta",
    "rate_limit",
    "transport",
    "ws_mode",
    "ws_override_source",
    "upstream_retries",
    "gateway_attempt",
    "pricing_available",
    "gateway_provider",
    # Anthropic-route attribution (matrix A2-A5): who the request came from
    # and through which credential path. Only that route writes them.
    "gateway_source",
    "client",
    "client_request_id",
    "auth_method",
    "gateway_subject_id",
    "gateway_subject_email",
    "idp_provider_id",
    "claude_org_connection_id",
)

#: ``RuntimeSession`` columns that form the session-identity contract (S3).
RUNTIME_SESSION_FIELDS = (
    "session_source_type",
    "session_source_id",
    "session_reference",
    "parent_session_id",
    "root_session_id",
    "runtime_principal_type",
    "runtime_principal_id",
    "runtime_principal_name",
    "alias",
    "subagent_role",
    "ended_at",
)


@dataclass
class Fixture:
    """One recorded gateway interaction.

    Attributes:
        id: The reserved ``gf.*`` identifier from the T0.2 matrix.
        matrix_rows: Matrix row ids (``R2``, ``B2``, …) this fixture proves.
        description: Human note on what the case covers and its provenance.
        recorded_at_revision: Source revision the recording was taken at.
        asgi_spec_version: Which ``GatewayStreamingResponse`` branch ran; see
            ``backend/preloop/services/gateway_streaming.py:92``.
        seed: Account, model and credential setup the recorder builds first.
        client_request: Method, path, allowlisted headers and body.
        upstream_exchange: What the gateway forwarded and what it was told.
        gateway_response: Status, allowlisted headers, body or SSE frames.
        db_effects: Allowlisted projections of the rows the request wrote.
        prelude_requests: Requests sent before ``client_request``, each as
            ``{"request": ..., "status": N}``. Written only when a case has
            any: a retry or a second turn is meaningless without the first.
    """

    id: str
    matrix_rows: list[str]
    description: str
    recorded_at_revision: str
    asgi_spec_version: str
    seed: dict[str, Any]
    client_request: dict[str, Any]
    upstream_exchange: dict[str, Any]
    gateway_response: dict[str, Any]
    db_effects: dict[str, Any] = field(default_factory=dict)
    prelude_requests: list[dict[str, Any]] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        """Return the on-disk document, with keys in a stable order."""
        document: dict[str, Any] = {
            "id": self.id,
            "matrix_rows": self.matrix_rows,
            "description": self.description,
            "recorded_at_revision": self.recorded_at_revision,
            "asgi_spec_version": self.asgi_spec_version,
            "seed": self.seed,
            "client_request": self.client_request,
            "upstream_exchange": self.upstream_exchange,
            "gateway_response": self.gateway_response,
            "db_effects": self.db_effects,
        }
        if self.prelude_requests:
            document["prelude_requests"] = self.prelude_requests
        return document

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> Fixture:
        """Rebuild a fixture from its on-disk document."""
        return cls(
            id=payload["id"],
            matrix_rows=list(payload.get("matrix_rows", [])),
            description=payload.get("description", ""),
            recorded_at_revision=payload.get("recorded_at_revision", ""),
            asgi_spec_version=payload.get("asgi_spec_version", ""),
            seed=payload.get("seed", {}),
            client_request=payload["client_request"],
            upstream_exchange=payload.get("upstream_exchange", {}),
            gateway_response=payload["gateway_response"],
            db_effects=payload.get("db_effects", {}),
            prelude_requests=list(payload.get("prelude_requests", [])),
        )

    @property
    def comparable(self) -> dict[str, Any]:
        """Return only the parts replay asserts on.

        Provenance (``recorded_at_revision``) and prose (``description``)
        describe the recording, not the contract, so a fixture re-recorded at
        a later revision must not read as a behavior change. The seed and the
        client request are compared: a non-Python replayer drives from the
        fixture, so the fixture must state exactly what Python sent.
        """
        comparable: dict[str, Any] = {
            "seed": self.seed,
            "client_request": self.client_request,
            "upstream_exchange": self.upstream_exchange,
            "gateway_response": self.gateway_response,
            "db_effects": self.db_effects,
        }
        if self.prelude_requests:
            comparable["prelude_requests"] = self.prelude_requests
        return comparable


def fixture_path(fixture_id: str, *, corpus_dir: Path | None = None) -> Path:
    """Return the on-disk path for ``fixture_id``."""
    return (corpus_dir or CORPUS_DIR) / f"{fixture_id}.json"


def dump_fixture(fixture: Fixture, *, corpus_dir: Path | None = None) -> Path:
    """Write ``fixture`` to disk and return its path.

    Written with sorted-stable key order, two-space indent and a trailing
    newline so a re-recording produces a byte-identical file and ``git diff``
    on a fixture shows only real changes.
    """
    path = fixture_path(fixture.id, corpus_dir=corpus_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(fixture.to_json(), indent=2, ensure_ascii=False)
    path.write_text(f"{text}\n", encoding="utf-8")
    return path


def load_fixture(path: Path) -> Fixture:
    """Read one fixture document."""
    return Fixture.from_json(json.loads(path.read_text(encoding="utf-8")))


def load_corpus(*, corpus_dir: Path | None = None) -> list[Fixture]:
    """Read every fixture document, ordered by id."""
    directory = corpus_dir or CORPUS_DIR
    if not directory.is_dir():
        return []
    return [load_fixture(path) for path in sorted(directory.glob("*.json"))]


def filter_headers(
    headers: Any, allowlist: frozenset[str] = HEADER_ALLOWLIST
) -> dict[str, str]:
    """Return the allowlisted headers, lowercased and sorted.

    Args:
        headers: Any mapping of header name to value.
        allowlist: Which header names to keep. An entry ending in ``*``
            keeps every header with that prefix.

    Returns:
        The retained headers.
    """
    items = headers.items() if hasattr(headers, "items") else headers
    kept = {
        str(name).lower(): str(value)
        for name, value in items
        if _allowed(str(name).lower(), allowlist)
    }
    return dict(sorted(kept.items()))


def _allowed(name: str, allowlist: frozenset[str]) -> bool:
    if name in allowlist:
        return True
    return any(
        entry.endswith("*") and name.startswith(entry[:-1]) for entry in allowlist
    )
