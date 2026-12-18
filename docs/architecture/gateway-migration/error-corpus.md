# Upstream error corpus (T2.5, Python half)

Status: recorded 2026-12-18. The Rust port (`gateway-core::errors`) replays every group in `rust/crates/gateway-core/tests/error_corpus.rs`; it ports the whole corpus, so there is no not-ported list.
Companion to: [the golden wire corpus](corpus.md) and [the config corpus](config-corpus.md).

The wire corpus records what a client sees when an upstream fails (`gf.retry.*`, `gf.errors.*`). It cannot say *why*:
`backend/preloop/services/upstream_errors.py` decides from the shape of a live Python exception: class names anywhere in
its MRO, attributes such as `status_code` and `code`, the text those render to, a `Retry-After` header, and for
translation bugs the module of each base class and the frames on its traceback. This corpus freezes those facts as a
language-neutral **descriptor** and records what the real functions answer.

It is deliberately outside the `gf.*` coverage gate: it adds no matrix rows and does not change the 357 reserved ids.

## Where things live

| Path | Role |
|---|---|
| `backend/tests/fixtures/gateway_errors/*.json` | One document per group. |
| `backend/tests/gateway_errors/cases.py` | Descriptors and inputs only; never expectations. |
| `backend/tests/gateway_errors/harness.py` | Builds an exception from a descriptor; calls the real functions. |
| `backend/tests/gateway_errors/recorder.py` | Groups, the on-disk format, recording. |
| `backend/tests/gateway_errors/test_error_corpus.py` | Replay, orphan and marker-coverage checks. |

```bash
pytest backend/tests/gateway_errors/                                   # replay (CI)
PRELOOP_RECORD_GATEWAY_ERRORS=1 pytest backend/tests/gateway_errors/   # re-record, then review the diff
```

## Groups

| Group | Input | Recorded from |
|---|---|---|
| `exceptions` | an exception descriptor | `classify_upstream_error`, `is_retryable_upstream_failure`, `is_gateway_translation_error`, `is_retryable_passthrough_rejection` with no header, `x-should-retry` false (also padded), true |
| `translation` | a descriptor with base class, module, frames, cause or context | the same four, focused on the translation rule and litellm's connection wrapper |
| `recorded` | a status and a detail string | `classify_recorded_error`, `is_transient_recorded_error` |
| `budget_denial` | a detail string | `is_preloop_budget_denial_detail` |
| `terminal_classes` | an `error_class` | `is_terminal_error_class` |
| `retry_delay` | attempt, Retry-After hint, base, cap | `_upstream_retry_delay_seconds` at jitter 0 (`min`) and jitter `base` (`max`) |
| `retry_attempts` | the configured attempt count | `_upstream_retry_max_attempts` (never below 1) |

Marker cases are generated from the module's own tuples (`_QUOTA_MARKERS`, `_OVERLOAD_MARKERS`, `_NETWORK_MARKERS`,
`_PROTOCOL_MISMATCH_MARKERS`, `PROVIDER_POLICY_REFUSAL_MARKERS`, `_BILLING_MARKERS`, `_RETRYABLE_MARKERS`,
`_NON_RETRYABLE_MARKERS`, the budget, translation, tariff and disconnect markers) across the statuses that change the
answer. A marker added in Python therefore makes the stored fixture stale, and a port that never learned it fails the
same diff. `test_every_marker_is_exercised` additionally fails if a marker string is missing from the stored corpus.

## The descriptor

`mro` (derived class names, most derived first), `module`, `base` (`exception`, `type_error`, `value_error`,
`connection_error`, `timeout_error`, `url_error`, `httpx_transport`), `str` (what `str(exc)` renders), `attrs`
(`status_code`, `status`, `code`, `message`, `type`, `error_type`, `body`, `litellm_debug_info`, `error_class`,
`terminal`, `retry_after_seconds`), `retry_after` (the response header), `frames`, `cause`, `context`. The full
definition is the docstring of `harness.py`.

## Worth knowing for the port

- Recorded text is `type name + str + message/type/error_type/code/body/litellm_debug_info`, lower-cased. A `500` with an
  overload marker is `upstream_overloaded` (502); a bare `500` is `upstream_error` and is **not** retried unless a marker or
  class says so.
- Billing and credential refusals (401/402/403, or 402 in an embedded `code:` or a billing sentence on a non-4xx failure) are
  terminal even when wrapped in a mid-stream fallback.
- `is_retryable_passthrough_rejection` only ever retries 502/503/504/529, and an upstream `x-should-retry: false` vetoes it.
- A translation `ValueError` counts only with a parameter-mapping frame on its traceback; a `TypeError` counts unless a base
  class comes from `litellm`, `openai`, `httpx` or `json`. litellm's `APIConnectionError` is looked through once, `__cause__`
  before `__context__`.
- The retry delay is exponential backoff plus jitter, raised to the Retry-After hint capped at the configured ceiling.

## Not covered here

- The retry loops (which call sites retry, LiteLLM's own retries being disabled) remain covered by the wire corpus until the
  Rust provider adapters exist (T3.x). This corpus fixes the decision functions only.
- A new attribute read by the Python classifier needs a new descriptor field; the marker test cannot detect that.
