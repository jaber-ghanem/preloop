# Gateway HTTP corpus (T2.3, Python half)

Status: recorded 2026-12-18. The Rust port replays every group: `gateway-core` (`errors::{detail, envelope}`, `scrub`) in `tests/http_corpus.rs`, and `gateway-http` (`headers`, `cors`) in its own `tests/http_corpus.rs`. There is no not-ported list.
Companion to: [the golden wire corpus](corpus.md), [the config corpus](config-corpus.md) and [the error corpus](error-corpus.md).

The wire corpus pins one end-to-end example per error envelope (`gf.http.errors.*`, `gf.http.cors`). This corpus pins the
branches inside the builders: what text a client is shown for an upstream failure, which headers ride on it, how a header value
is made safe, which secrets are redacted, and what the CORS middleware answers. It is outside the `gf.*` gate (357 ids unchanged).

| Path | Role |
|---|---|
| `backend/tests/fixtures/gateway_http/*.json` | One document per group. |
| `backend/tests/gateway_http/cases.py` | Inputs only; never expectations. |
| `backend/tests/gateway_http/harness.py` | Calls the real functions. |
| `backend/tests/gateway_http/recorder.py`, `test_http_corpus.py` | Groups, on-disk format, replay and coverage checks. |

```bash
pytest backend/tests/gateway_http/                                  # replay (CI)
PRELOOP_RECORD_GATEWAY_HTTP=1 pytest backend/tests/gateway_http/    # re-record, then review the diff
```

## Groups

| Group | Recorded from |
|---|---|
| `detail_extraction` | `extract_upstream_error_detail`: litellm prefixes, provider marker, embedded JSON, hints, the 400/160/80 caps |
| `origin_message` | `upstream_origin_message`, its inverse `provider_message_from_label`, and the label parser on arbitrary text |
| `alert_summary` | `summarize_upstream_body_for_alert` |
| `errors` | `ModelGatewayAPIError`: default error type per provider and status, `origin_fields`, `to_payload` in the OpenAI, Anthropic and Gemini envelopes, `response_headers` |
| `denials` | `budget_denial_error`, `is_budget_denial`, `reraise_as_budget_denial` |
| `sanitize_header` | `_sanitize_header_value` |
| `scrub` | `scrub_secrets` and `scrub_with_rule_counts` (the gateway scrubs every surfaced upstream message) |
| `cors` | Starlette's `CORSMiddleware` configured as in `create_app`, for preflight and simple requests in the default and allow-all modes |

## Worth knowing for the port

- Truncation counts code points, not bytes (`"😀"` is one). `scrub_secrets` runs before the cap, so a key cut by the cap is already redacted.
- `provider_message_from_label` and `upstream_origin_message` are inverses only for single-sentence messages; the corpus records the cases where they are not.
- The Gemini `ErrorInfo.metadata.cause` value is Python `json.dumps(sort_keys=True)`: ASCII-escaped (astral characters as surrogate pairs), `", "` and `": "` separators. A port must reproduce those bytes.
- Header names keep the case the builder wrote (`Retry-After`, `X-Preloop-Error-Class`, `x-should-retry`); a budget denial writes `retry-after` in lower case. A terminal verdict removes any inherited `x-should-retry` in any case and writes `false`.
- The CORS preflight method list (`DELETE, GET, HEAD, OPTIONS, PATCH, POST, PUT, QUERY`) and the `Vary` value come from the installed Starlette. Upgrading Starlette can change this corpus legitimately; the diff will say so. `test_cors_settings_match_the_app` fails if `create_app` stops using the settings the harness assumes.
- Python's `scrub_secrets` regexes use one lookahead (URL userinfo followed by `@host`). Rust's `regex` has none, so a port must reproduce the same matches another way; the corpus includes hostile spellings (`a:b@c@host`, two URLs on a line).
- Request ids are `uuid4().hex` minted per request, so there is nothing to record; the shape is pinned by the wire corpus placeholder.

## Known limits of the port

- Python's `json` accepts `NaN`, `Infinity` and lone surrogate escapes inside an embedded error body; `serde_json` rejects them, so such a body is treated as text. Nothing in the corpus relies on it, and no provider is known to send one.
- `str()` of a float inside `requested_providers` follows Python for ordinary values only (`2.0`, `1.5`); exponent forms are not reproduced.
- Object keys keep insertion order (`serde_json` `preserve_order`), as Python's dicts do, so bodies match byte for byte apart from whitespace.

## Not here

Body-size limits and decompression: the Python gateway sets none of its own (uvicorn, nginx and Helm do; the config corpus allowlists those facts). Adding a limit in Rust is a new decision, not a port.
