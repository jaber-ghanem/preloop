"""Replace run-varying values so two recordings of one request compare equal.

A golden corpus is only useful if replaying the same request twice produces
the same document. Three families of value break that: identifiers the gateway
or the upstream mints per call (``chatcmpl-``/``resp_``/``msg_`` ids, row
UUIDs), wall-clock values (``created``, ``created_at``, the upstream fixture
has the same problem at ``scripts/capacity/fake.py:107``), and measured
durations.

Normalization is deliberately *not* "drop the value". Identity relationships
are part of the contract — a response id echoed into the usage row, a runtime
session id that must match the ``X-Preloop-Runtime-Session-Id`` header — so
each distinct value gets a stable ordinal placeholder (``<uuid:1>``) assigned
in first-seen order. Two different ids never collapse into one placeholder,
and one id repeated across the response, the headers and the database always
reads as the same placeholder.

Replay normalizes the live result with a fresh normalizer and compares
documents. There is no denormalization step and no need for one.
"""

from __future__ import annotations

import re
from typing import Any

#: Keys whose value is a wall-clock instant, in any of the shapes the gateway
#: emits (epoch seconds, epoch millis, ISO-8601 text, ``datetime``).
TIMESTAMP_KEYS = frozenset(
    {
        "created",
        "created_at",
        "createdat",
        "timestamp",
        "updated_at",
        "started_at",
        "ended_at",
        "expires_at",
        "recorded_at",
        "summary_updated_at",
        "last_activity_at",
    }
)

#: Keys whose value is an elapsed measurement rather than an observation.
DURATION_KEYS = frozenset(
    {
        "duration",
        "duration_ms",
        "latency_ms",
        "elapsed_ms",
        "response_time_ms",
        "upstream_duration_ms",
        "dispatch_ms",
    }
)

#: Keys whose value is a connection-pool counter in the readiness probe's
#: ``db_pool`` report. The pools are process singletons: their size is
#: whatever configuration the first caller in the process built them with
#: and their use is whatever is in flight, neither of which the request
#: decides. Pool sizing is a configuration contract (``gf.deploy.db_pool``).
POOL_COUNTER_KEYS = frozenset({"checked_out", "ceiling", "overflow_in_use"})

#: ``Retry-After`` above this many seconds is a countdown to a budget period
#: boundary (computed from the wall clock), not a provider or back-off hint;
#: those are capped at a few seconds (matrix P13) and stay exact.
RETRY_AFTER_COUNTDOWN_SECONDS = 60

#: The gateway's fixed ``Retry-After`` for a refusal with no period to wait
#: out (an ``all_time`` budget, an execution ceiling, the hosted caps,
#: policy denials to trusted upstreams). It is contract, so it stays exact. A
#: real countdown equals it only in the one second an hourly period is
#: exactly an hour from its end; no fixture records an hourly policy.
FIXED_RETRY_AFTER = "3600"

#: Keys whose value is an opaque per-request identifier. These are matched by
#: key rather than by shape: the gateway writes them as dashless 32-hex text
#: (``error.request_id``), and a regex loose enough to catch that would also
#: swallow legitimate hex payloads.
OPAQUE_ID_KEYS = frozenset(
    {
        "request_id",
        "x-request-id",
        "gateway_request_id",
        "correlation_id",
        "response_id",
    }
)

_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}"
    r"-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_ISO_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
)
#: The day bucket of a gateway subject's fallback session,
#: ``<key>:gw:<subject>:<UTC date>`` (matrix A5). Only the date varies by
#: run; the shape, including that the bucket is a calendar day, is contract.
_SUBJECT_DAY_RE = re.compile(r"(:gw:[^:\s\"]+:)\d{4}-\d{2}-\d{2}\b")
#: An AWS SigV4 ``Authorization`` header (Bedrock with IAM keys). The
#: credential scope's region and service are contract; its date and the
#: signature over the request and the clock are not.
_SIGV4_DATE_RE = re.compile(r"(Credential=[^/\s]+/)\d{8}(/)")
_SIGV4_SIGNATURE_RE = re.compile(r"\bSignature=[0-9a-f]{64}\b")
#: Provider- and gateway-minted request ids. Each prefix is anchored so a
#: model identifier such as ``gpt-4o`` is never mistaken for one.
_GENERATED_ID_RE = re.compile(
    r"\b(?:chatcmpl[-_]|resp_|msg_|fc_|rs_|call_|ws_|req_|gw_)[A-Za-z0-9_-]+\b"
)

#: Fernet tokens (``preloop.utils.encryption``): a random IV and a timestamp
#: make every encryption distinct, so ciphertext such as a DeepSeek reasoning
#: item's ``encrypted_content`` can only be pinned by its presence.
_FERNET_RE = re.compile(r"\bgAAAAA[A-Za-z0-9_-]+=*")


class Normalizer:
    """Assigns stable ordinal placeholders to run-varying values.

    One instance normalizes one document. Reusing an instance across documents
    would leak ordinals between them and make fixtures order-dependent.
    """

    def __init__(
        self,
        *,
        upstream_base_url: str | None = None,
        literals: dict[str, str] | None = None,
    ) -> None:
        """Initialize the placeholder tables.

        Args:
            upstream_base_url: The loopback upstream's base URL. Its port is
                assigned by the OS per run, so it is replaced wholesale with
                ``<upstream>`` before any other rule applies.
            literals: Seed-minted values that are random per run but carry
                no recognizable shape (a managed agent's ``custom_<token>``
                source id, the upstream root URL), mapped to the stable
                placeholder each is written as. Applied right after the
                upstream base URL, longest first.
        """
        self._upstream_base_url = (upstream_base_url or "").rstrip("/")
        self._tables: dict[str, dict[str, str]] = {}
        self._literals = sorted(
            ((v, p) for v, p in (literals or {}).items() if v),
            key=lambda item: len(item[0]),
            reverse=True,
        )

    def placeholder(self, kind: str, value: str) -> str:
        """Return the stable placeholder for ``value`` within ``kind``."""
        table = self._tables.setdefault(kind, {})
        if value not in table:
            table[value] = f"<{kind}:{len(table) + 1}>"
        return table[value]

    def normalize(self, value: Any, *, key: str | None = None) -> Any:
        """Return ``value`` with every run-varying component replaced.

        Args:
            value: Any JSON-compatible value, or a ``datetime``/``UUID``.
            key: The mapping key ``value`` was found under, if any. Timestamp
                and duration detection is key-driven so that token counts and
                other meaningful integers survive untouched.

        Returns:
            The normalized value.
        """
        lowered = key.lower() if key else None
        if lowered in DURATION_KEYS and isinstance(value, (int, float)):
            return "<ms>"
        if lowered in TIMESTAMP_KEYS and value is not None:
            return "<ts>"
        if lowered in POOL_COUNTER_KEYS and isinstance(value, int):
            return "<pool-count>"
        if (
            lowered == "retry-after"
            and isinstance(value, str)
            and value.isdigit()
            and int(value) > RETRY_AFTER_COUNTDOWN_SECONDS
            and value != FIXED_RETRY_AFTER
        ):
            return "<seconds-until-period-reset>"
        if lowered in OPAQUE_ID_KEYS and isinstance(value, str) and value:
            return self.placeholder("request", value)
        if isinstance(value, dict):
            return {k: self.normalize(v, key=k) for k, v in value.items()}
        if isinstance(value, list):
            return [self.normalize(item) for item in value]
        if isinstance(value, str):
            return self._normalize_text(value)
        if hasattr(value, "hex") and hasattr(value, "version"):  # uuid.UUID
            return self.placeholder("uuid", str(value))
        if hasattr(value, "isoformat"):  # date/datetime
            return "<ts>"
        return value

    def _normalize_text(self, text: str) -> str:
        if self._upstream_base_url and self._upstream_base_url in text:
            text = text.replace(self._upstream_base_url, "<upstream>")
        for literal, placeholder in self._literals:
            if literal in text:
                text = text.replace(literal, placeholder)
        text = _FERNET_RE.sub(lambda m: self.placeholder("fernet", m.group(0)), text)
        text = _SUBJECT_DAY_RE.sub(r"\1<utc-date>", text)
        text = _SIGV4_DATE_RE.sub(r"\1<utc-date>\2", text)
        text = _SIGV4_SIGNATURE_RE.sub("Signature=<sigv4>", text)
        text = _ISO_RE.sub("<ts>", text)
        text = _UUID_RE.sub(lambda m: self.placeholder("uuid", m.group(0)), text)
        text = _GENERATED_ID_RE.sub(lambda m: self.placeholder("id", m.group(0)), text)
        return text
