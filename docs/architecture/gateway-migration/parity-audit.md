# Parity audit of the Rust ports

Rule: the Rust gateway matches Python in everything an end user, the database, billing or an operator can observe. Invisible improvements (speed, memory, code quality) are allowed. This audit reads each Rust port next to its Python source and lists every difference, including inputs the recorded corpora never covered.

Date: 2026-12-19. Three reviewers read separate areas (config and startup, errors and scrubbing, HTTP/SSE/relay); each difference was checked by running Python and, where noted, a probe of the Rust code or the built binary. I re-checked two headline findings myself (the `t` boolean spelling and Python's `\s` matching `\x1c`). Nothing in the Rust or Python code was changed by the audit.

Verdicts: **observable** (copy Python), **invisible** (keep, with a comment), **unknown** (needs a ruling). Counts: 88 entries (3 audits), 63 observable, 12 invisible, 11 unknown, before merging duplicates. Duplicates across audits are merged below.

## 1. Fix first (observable, likely to matter)

- **A1. Booleans lack `t`.** Python's `from_env` booleans accept `true`, `1`, `t`, `yes`; the settings table lists only `true`, `1`, `yes`. `DISABLE_RBAC=t` and `BILLING_ENFORCE_ENTITLEMENTS=t` differ (RBAC and billing enforcement). `DEBUG=t` too. Cause: the corpus never recorded `t`.
- **A2. Weaker bounds.** Python stops at startup where Rust accepts: `GATEWAY_HOSTED_REASONING_MAX_OUTPUT_TOKENS` outside 256..32768 (this also changes output-token budgets), `RUNNER_MODEL_IDLE_SECONDS` under 30, non-finite `RUNNER_MODEL_SILENT_SECONDS` and `..._TOTAL_SECONDS`, `SESSION_SEARCH_BACKFILL_INTERVAL_SECONDS` and `MODEL_PRICE_REFRESH_INTERVAL_SECONDS` under 60.
- **A3. Scrubber leaks.** Python's regexes differ from Rust's in `\s` (also matches `\x1c`-`\x1f`), `\w`/`\b` (Python counts `²`; Rust counts combining marks, U+200D, U+203F) and `(?i)` (Python's `i` matches `ı` and `İ`). A secret that Python redacts is left in the clear by Rust for `Authorization: Bearer\x1c<secret>`, for `\u0301sk-...` and `AIza...\u0301`, and for `?apı_key=<secret>`. The reverse also happens (Rust redacts where Python does not). Security relevant.
- **A4. Credentialed requests skip the database check.** In Python every request carrying `Authorization`, `x-api-key` or a query token passes `RestrictedCiAuthMiddleware`, which inspects the database before routing, ping included. Rust mounts nothing. With the database down Python answers 500 where Rust answers 200. A restricted CI token would be denied in Python.
- **A5. Rust-only and missing routes.** The Rust binary serves `/health` and `POST /echo`, which Python does not. Python's gateway role serves `/api/v1/health`, `/api/v1/version`, `/api/v1/openapi.json`, `/api/v1/spec`, `/docs/api`, `/docs/redoc` and `/static/*`, which Rust lacks.
- **A6. Stated reasons that are wrong.** `not_ported` says `_client_version_contracts` is not needed, but `GET /api/v1/version` calls it (reads `IOS_*` and `ANDROID_*`). `inert_env` lists `HOST` and `PORT` as inert, but Rust now reads them. `SENTRY_DSN` and `OPENAI_API_KEY` are deferred, not inert (the Helm gateway sets both). `FORWARDED_ALLOW_IPS` and `WEB_CONCURRENCY` are read by uvicorn and are on neither list.

## 2. HTTP surface (axum/hyper versus Starlette/uvicorn)

Observable unless noted.
- 404: Python `{"detail":"Not Found"}` as JSON; Rust an empty body. 405: Python JSON body and `allow: GET`; Rust empty body and `allow: GET,HEAD`.
- `HEAD /api/v1/ping`: Python 405; Rust 200.
- Trailing slash: Python 307 to the unslashed path; Rust 404. Percent-encoded path (`/api/v1/%70ing`): Python 200; Rust 404.
- Headers: Python sends `server: uvicorn` and `preloop-server-version` on everything under `/api/v1` (404, 405 and preflights included), in the order date, server, content-length, content-type, CORS, vary, HSTS. Rust sends neither header and orders them differently. The golden allowlist does not record these.
- CORS preflights to mounted routes carry an extra `allow: GET,HEAD` in Rust. Non-ASCII `Origin` or request headers are read as absent in Rust (Python decodes latin-1): a 405 where Python gives 400, no CORS headers, no echoed request headers.
- `Vary`: Rust keeps only the first existing value (latent; no route emits two).
- HSTS: Rust reads only the first `X-Forwarded-Proto` value (Python takes the last from a trusted peer), rejects non-ASCII values, and treats an absolute-form `https://` request target as https. `HSTS_MAX_AGE` of `1_000`, `٣` or a huge value starts in Python and stops Rust.
- Plugin middleware (Enterprise Edition) sits between HSTS and CI auth in Python and is absent in Rust. **Unknown**: depends on installed plugins.
- Connections: Python closes idle keep-alive after 5 s (Rust never); malformed requests get a 400 `Invalid HTTP request received.` body (Rust empty); 150 headers pass in Python and get 431 in Rust; lower-case methods, `Content-Length` with `Transfer-Encoding`, a request line with no version, an HTTP/2 preface and HTTP/1.0 behave differently (edge cases).
- Process (fixed in the process slice, see Status): no access log, startup or shutdown lines in Rust; a second SIGINT during a drain force-exits Python and is swallowed by Rust; Python dies by the signal, Rust exits 143/130; `--host`, `--port`, `--debug` and `--init-test-data` are accepted by Python and rejected by Rust (the compose gateway service passes the last two); `HOST=""`, `::` (IPv6 only in Python), `localhost` (all addresses) and `[::1]` bind differently.

## 3. Config and startup

- Python accepts what Rust rejects: underscores (`1_000`), full-width and other Unicode digits, integers above `i64`, `PORT=-0`, `float` forms of ints (`5.0` for pydantic ints), `MODEL_PRICE_REFRESH_ALLOWED_MODELS=null`, netmask, hostmask and IPv6 scope-id CIDRs.
- Rust accepts what Python rejects: a padded pydantic bool (`" true "`), `LOG_LEVEL=verbose` (Python exits 1 in `dictConfig`).
- Pydantic implicit fields match environment names in any case in Python; Rust tries one or two spellings. When both `X` and `x` are set Python takes the last key. A `.env` file fills implicit fields in Python and is ignored in Rust.
- Warnings: Python logs the pool-size warnings (`Invalid NAME='x'; using default N`), the CIDR and execution-limit warnings on every call, and the warnings before an error. Rust is silent on pool sizes, warns once at startup, and prints none before an error. Python logs structured JSON filtered by `LOG_LEVEL`; Rust prints `warning: ...` to stderr. Python stops at the first error with a traceback; Rust lists all errors on one line (exit code 1 in both).
- `PRELOOP_SERVICE_ROLE` is never read in Rust, which always serves the gateway role. `WEB_CONCURRENCY` and `DEBUG` (reload) are ignored.
- **Unknown**: padded `Str` settings (Python strips; whether the consumer re-strips was not checked), proxy headers (`FORWARDED_ALLOW_IPS`; where the client address is used was not traced).
- **Invisible**: ints pass through `f64` above 2^53; the hard-coded version string equals the package version today (drift risk); `GATEWAY_DRAIN_CAP_SECONDS` exists only in Rust and is off by default.

## 4. Errors and retry

- Same `\s`, `\w`/`\b` and `(?i)` causes as the scrubber, in the error classifier (`code: 402²` and `code:\x1c402` classify differently, which changes status, `ApiUsage.error_class` and the retry decision), in the LiteLLM prefix and provider marker (`litellm.FooError:\x1cbar`) and, when read, `'code':\x1c'content_filter'`.
- Detail extraction: JSON such as `1e400` (Python reads inf), or nesting deeper than 128 levels (Python's depth limit), is not parsed in Rust and the blob is returned as text. `requested_providers` values print differently: `-0`, `1e-5`, `1e16` and integers above `u64`. Python's `repr` escapes every non-printable character inside `str(dict/list)` (`\xa0`, `\u200b`, `\u2028`), Rust only control characters.
- `Retry-After` of `1_0`, a value above `u64` or non-ASCII digits is read by Python and ignored by Rust (header sent to the client and the retry wait). Status attributes `"4_29"` and full-width digits likewise. **Unknown**: how the provider adapters will fill `Attr` (floats, bools, dicts).
- **Invisible**: an origin label containing whitespace (`\x1c`) in a credential-health message; floats in Gemini metadata `cause` (only ints and strings occur today); a retry delay for attempt >= 1024 (Rust saturates, or returns 0 when the base is 0, where Python raises; needs `max_attempts` above 1024); an absurd `reset_seconds` header; `max_attempts` above `u32`.

## 5. SSE parser and relay

- Invisible today: repeated trailing `\r` and `\r\r\n` blank lines differ from the corpus's reference parser (the client still gets every byte; only the observer's frames differ); a trailing invalid UTF-8 byte yields a frame then an error in Rust; `SseFrame::encode` leaves JSON data unchanged where the Python helper re-serializes it (only a test calls it).
- **Unknown, to settle when routes are wired**: `on_complete` runs after the channel closes but before the socket has necessarily flushed the last frame (Python runs it after uvicorn wrote the final body frame, so a database row could land first); Python's `finally` runs the recording callback on success, disconnect and upstream exception, while Rust hands an upstream error back to the caller; a record over 4 MiB or bad UTF-8 stops observation (Python has no cap at this layer; its provider parsers were not checked); disconnect detection is at the next send in Rust, via `receive()` in Python (unverified with real sockets); a handler panic probably drops the connection where Python answers 500 `{"detail":"Internal server error"}`; both header sanitizers let C0 controls other than CR and LF through, and what follows differs (a dropped header in Rust, an error in uvicorn).

## 6. Doc comments that are now false

Fixed in the HTTP surface slice: `cors.rs`, `middleware.rs`, `ping.rs`, `serve.rs`. Still false: `sse.rs` ("semantics follow `parse_sse`", "as `SseFrame.encode` does"), `relay.rs` ("closes the client channel, then bookkeeping" overstates flushing), `retry.rs` (the saturation comment misses the base-0 case), and the `not_ported.json` and `inert_env.json` reasons listed in A6.

## Status

- **Config slice 1 done** (branch `feat/gateway-rust-config-parity`): A1 (`t`, and the per-field spellings), A2 (bounds, including pydantic's finite-number rule), padded pydantic booleans, numeric syntax (underscores, other scripts' digits, integers of any size, pydantic's `5.0`), `HSTS_MAX_AGE` forms and its exact printing, `PORT` forms. Each is a recorded Python case replayed in Rust and mutation-checked. `int()` and `float()` do not strip U+001C to U+001F (unlike `str.strip`), which the older parsers got wrong.
- **Scrubber and classifier done** (branch `feat/gateway-rust-scrub-parity`): A3 and the §4 regex items. The patterns are rebuilt from tables of Python's own `\s`, `\w`, `\d` and `(?i)` folds (`backend/tests/gateway_http/pyclasses.py` writes `rust/crates/gateway-core/src/pyclasses.rs`; a test fails when the table is stale or the image's Python moves), `\b` is checked by hand with Python's word characters, and the fuzz generators now emit those characters. Mutations (the crate's `\s`, `\w`, `\d`, no `(?i)` extras, no leading or trailing `\b`) each fail the corpus.
- **Error detail done** (branch `feat/gateway-rust-detail-parity`): the embedded-JSON reader is now Python's grammar (`NaN`, `Infinity`, `1e400`, integers of any size up to Python's 4300-digit limit, repeated keys, strictness), `repr` escapes what `str.isprintable` rejects (table from Python 3.11 in `pyclasses.rs`), floats print as `repr` does (`1e-05`, `1e+16`, `inf`), and `Retry-After` and status strings are read with `str.strip` and `int()` (underscores, signs, other scripts' digits). Mutation checks fail the corpus for each. Two gaps stay on purpose: nesting beyond 900 levels reads as not JSON (Python 3.11 raises `RecursionError` from about 1000, less its own stack depth, which cannot be reproduced) and a lone surrogate escape reads as U+FFFD (Python's cannot be encoded for the client). A `Retry-After` above `i64` is held at the maximum where Python prints every digit.
- **Config slice 2 done** (branch `feat/gateway-rust-config-parity2`):
  - Settings that pydantic fills (the 101 fields `from_env` does not pass, listed in `config/implicit.rs` and checked against `config.py` by a Python test) match their variable in any case, and the later of two spellings wins.
  - The working directory's `.env` fills those fields below the environment. It is read with a port of python-dotenv 1.2.3, covering `export`, quotes, escapes, comments, bad lines and `${VAR:-default}` expanded from earlier lines before the environment. Fields read with `os.getenv` ignore both.
  - `MODEL_ENDPOINT_ALLOWED_CIDRS` takes netmask and hostmask forms and IPv6 scope ids. A scope id is kept only when no host bits were cleared.
  - `MODEL_PRICE_REFRESH_ALLOWED_MODELS` is decoded with Python's JSON grammar, and `null` reads as unset.
  - `LOG_LEVEL` and `ROOT_LOG_LEVEL` must be level names after `str.upper()`; startup fails otherwise.
  - The pool-size fallbacks log Python's warnings, in Python's read order.
  - The `not_ported.json` and `inert_env.json` reasons from A6 are corrected. `FORWARDED_ALLOW_IPS` and `WEB_CONCURRENCY` are now declared as uvicorn reads, and deferred.
  - Each item is a recorded case, and mutations of each fail a test.
- Found while doing it, not yet matched:
  - `create_app` imports `preloop.sync.config`, which calls `load_dotenv()`. That loads the first `.env` found walking up from the installed package directory (`/app/backend/preloop/sync` in the image) into `os.environ`, for every variable not already set.
    - **Ruling: not copied.** `preloop.server` imports `preloop.config`, and builds `Settings`, before `create_app` runs (checked with `-X importtime` and `sys.modules`), so no `Settings` field sees this file. Only `os.getenv` readers that run later could.
    - Copying it would make the same variable mean different things depending on when it is read. It also needs a package directory the Rust binary does not have.
    - It changes nothing in deployments: the image has no `.env` (`.dockerignore`), Helm and Compose set real variables, and `start.sh` exports `.env` before starting the server, so `load_dotenv` sets nothing.
    - Revisit if a deployment is found that relies on a `.env` the server never exports.
  - python-dotenv logs "could not parse statement" for a bad line through the `dotenv.main` logger. Rust skips the line silently.
  - A lone surrogate escape in the price list reads as U+FFFD, the same gap as the error detail.
- **Process slice done** (branches `feat/gateway-process-cases` and `feat/gateway-rust-process-parity`): the [process corpus](process-corpus.md) runs the real `python -m preloop.server` once per case (45 cases) and `gateway-bin/tests/process_corpus.rs` replays each against the binary.
  - Arguments: Python's argparse parser, ported: abbreviations, `--opt=value`, negative numbers as values, ambiguous prefixes reported before anything else, `-h` in order, the same usage and error lines, exit 2. `--port 0` and `--host ''` fall back to `PORT` and `HOST`. `--init-test-data` is accepted and does nothing for the gateway role, as in Python.
  - Order: arguments, then `LOG_LEVEL`/`ROOT_LOG_LEVEL`, then `PORT`, then `.env` and the settings, then uvicorn's lifecycle; the first stage that fails prints the exception lines Python's traceback ends with (frames left out) and exits 1.
  - Binding: every address the host resolves to, IPv6 sockets IPv6-only, `''` both families, a bad name or a taken port logged as asyncio words it, exit 3. A port outside 0-65535 is Python's `OverflowError`, exit 1.
  - Role: `PRELOOP_SERVICE_ROLE` other than `gateway` fails application startup (exit 3) after the two startup lines.
  - Logs: one JSON object per line on stderr in `pythonjsonlogger`'s format (keys, separators, ASCII escaping), uvicorn's lifecycle and access records with `color_message` and the `litellm_redacted` marker, filtered by `LOG_LEVEL` (`NOTSET` defers to `ROOT_LOG_LEVEL`). Config warnings go out as `preloop.config` (and module) records, the placeholder banner as `CRITICAL`.
  - Signals: the listener closes on the first signal, `Waiting for connections to close` when requests are open, a second SIGINT forces the exit (a request still waiting gets uvicorn's plain 500 after `Finished server process`), a second SIGTERM does not. The process dies by SIGTERM, or exits 0 after SIGINT, as `uvicorn.run` ends.
  - Mutations of each (second SIGINT ignored, exit code instead of the signal, dual-stack IPv6, a dropped access field, records on stdout, role check off, and more) fail the replay.
- Rulings in this slice:
  - **An unknown role is refused.** Python serves a gateway-less application with plain-text logs; this binary serves only the gateway role.
  - **`--debug` has no reloader.** It is accepted and serves as without it; like uvicorn's reloader the process exits 0 on a signal. The reloader's plain-text lines are not printed.
  - **All settings errors at once.** Python stops at the first; the binary names every failing reader (pydantic itself lists all field errors). The class line matches Python's; pydantic's per-field detail lines are not reproduced.
  - **Startup warnings, not first-use warnings.** Python logs the CIDR, sample-rate and execution-limit warnings when a request first reads the value; the binary logs them once at startup under the same logger name. The pool-size warnings (loguru, at pool creation) wait for the Rust database pool.
  - **`asctime` is UTC.** Python uses local time; the image sets no time zone, so both print UTC there.
  - Not reproduced: Python's tracebacks for exceptions inside the application or asyncio (`Exception in ASGI application`, `CancelledError`), whose frames are Python's; `HEAD` on GET routes (HTTP-surface slice).
- **HTTP surface slice done** (branches `feat/gateway-wire-cases` and `feat/gateway-rust-wire-parity`): the [wire corpus](wire-corpus.md) sends raw bytes to the real server once per case (59 cases) and `gateway-bin/tests/wire_corpus.rs` replays each against the binary. This covers §2 and A5, except the CI-auth step (A4, which needs the database).
  - Serving: hyper's HTTP/1 connection under a uvicorn layer (`gateway_http::uvicorn`) replaces `axum::serve`. Every reply starts with `date` and `server: uvicorn`, and gets `connection: close` only when the request sent exactly `close`. An HTTP/1.0 reply still says `HTTP/1.1`. An idle connection closes 5 s after its last reply. What llhttp refuses (unknown or lower-case methods, `Content-Length` with `Transfer-Encoding`, an authority-form target, raw non-ASCII bytes in the path, garbage, the HTTP/2 preface) gets uvicorn's `Invalid HTTP request received.` reply and warning, with no access line. `CONNECT` logs `Unsupported upgrade request.` and is then served.
  - Routing as Starlette and FastAPI do it (`gateway_http::starlette`): JSON 404 and 405 (`allow: GET`), no automatic `HEAD`, the 307 to the path without its trailing slashes (or with one added), with a location built from a valid `Host` or else the bound address, and percent-decoded paths, including the route pattern's `$` matching before a final newline.
  - Middleware in Python's order (`gateway_http::layer`): CORS as Starlette 1.6.0 does it (production's pin: no `QUERY`, preflight `vary: Origin`, `vary` only for an allowed origin, latin-1 values, the first of repeated headers), then HSTS (the first `X-Forwarded-Proto` from any peer), then `preloop-server-version` on `/api/v1` and below. The version is the `VERSION` file, stamped at image build and normalized as `normalize_release_version` does.
  - Proxy headers as uvicorn reads them (`gateway_http::proxy`): `FORWARDED_ALLOW_IPS` (`*`, addresses, networks, literals), the last `X-Forwarded-Proto` and the first untrusted `X-Forwarded-For` entry, from a trusted peer only. They set the scheme (for redirects) and the access-log client.
  - Routes: `/health` is gone. `POST /__test/echo` exists only with the `test-routes` feature, which only gateway-bin's tests turn on. A release build serves neither (checked).
  - `gateway_http/cors.json` and `gf.http.cors` had been recorded under Starlette 1.11 (a newer dev environment). The first is re-recorded under 1.6.0, and the corpus test now skips that group when the installed Starlette is not the pinned one. The golden case needs PostgreSQL, so its one differing value was corrected by hand to what 1.6.0 sends (as `gw.cors.preflight_allowed` shows).
  - Mutations (an empty 404 body, `HEAD` allowed, no 307, no `server` header, `server` before `date`, the first `X-Forwarded-Proto`, keep-alive never closing) each fail the replay.
- Gaps left in this slice (`KNOWN_GAPS` in the replay; each must still differ, so a fix forces taking it off the list):
  - **LiteLLM's access-log filter.** Python's access line is scrubbed by LiteLLM: credentials in the request line become `REDACTED`, lines over 512 characters are truncated, and `LITELLM_DISABLE_ACCESS_LOG_PATHS` drops records. The Rust access line is unfiltered, so a credential in a query string reaches the Rust log in the clear. **Security relevant; proposed as the next slice.** (`gw.logs.access_redaction`, `access_long_target`, `access_disabled_paths`.)
  - **What only a hand-written HTTP/1 parser would match**, each an edge case a normal client does not send:
    - a request line without a version (llhttp serves it as HTTP/0.9) or `HTTP/2.0` (served as HTTP/1.1); hyper refuses both (`gw.invalid.no_version`, `gw.invalid.versions`);
    - `Connection: Close` in another spelling: uvicorn keeps the connection, hyper closes it (`gw.headers.connection_close`);
    - HTTP/1.0 with `Connection: keep-alive`: uvicorn closes anyway, hyper keeps it (`gw.headers.http10`);
    - `Transfer-Encoding: gzip`: uvicorn runs the app before refusing, hyper refuses the head (`gw.invalid.framing`);
    - a request whose body the app never read: uvicorn keeps the connection and discards the body, hyper closes it (`gw.headers.expect_continue`);
    - a target of exactly 65535 bytes: llhttp takes it, the `http` crate stops at 65534 (`gw.path.long_target`);
    - a websocket upgrade: uvicorn hands it to the websockets library, which answers its own 403 (`gw.invalid.upgrade`).
  - **Header limits (ruling needed).** llhttp sets none (10000 headers and a 1 MiB value pass). The binary allows 1000 headers and a 16 MiB head; more gets the invalid-request reply (`gw.headers.many`).
  - `/api/v1/health` and `/api/v1/version` read the database, so they wait for T1.x with the CI-auth step. `/api/v1/openapi.json`, `/api/v1/spec`, `/docs/*` and `/static/*` are not ported.

## 7. Proposed order of fixes

One branch per area, each starting with Python cases recorded into the matching corpus so the gap fails first.
1. Config: booleans with `t`, bounds, numeric syntax (underscores, Unicode digits, big ints), case-insensitive implicit fields, CIDR forms, `null` price list, the pool-size warnings, `.env`, role and arguments.
2. Scrubber and classifier: a Python-compatible `\s`, `\w`/`\b` and case folding (hand-written matchers or a small preprocessing step, not the `regex` defaults), with the fuzz generators extended to these characters.
3. Error detail: depth and `inf` JSON, number and `repr` rendering, `Retry-After` and status attribute integers.
4. HTTP: JSON 404 and 405, HEAD, slash redirect, path decoding, `server` and `preloop-server-version` headers and header order, CORS non-ASCII and `Allow`, HSTS forwarded proto, the missing routes, the CI-auth step (needs a database call, so it waits for T1.x), keep-alive timeout, malformed request bodies, header limits. **Done** except CI auth, the database routes and the listed gaps; see Status.
5. Process: arguments, second-signal force exit, `HOST` binding, access and lifecycle logs in Python's JSON shape. **Done**, see Status.

Items under "unknown" wait for a ruling; they are not touched.
