# Gateway wire corpus

What a client sees on the wire before any route logic runs: replies to
unknown paths and wrong methods, redirects, path decoding, response headers
and their order, CORS, HSTS, proxy headers, keep-alive and broken requests.
The [process corpus](process-corpus.md) records the process around it; the
[golden corpus](corpus.md) records the routes.

## How it is recorded

`backend/tests/gateway_wire/recorder.py` starts the real
`python -m preloop.server` once per case in `cases.py`, the way the process
corpus starts it (gateway role, NATS stubbed, unreachable database). It then
opens a TCP connection to `127.0.0.1` and runs the case's steps: `send`
writes raw bytes (latin-1, with repeated runs stored as `{"repeat", "times"}`),
`read` waits up to a number of seconds for bytes or a close, and `connect`
opens a new connection.

Each fixture in `backend/tests/fixtures/gateway_wire/<id>.json`, checked
against `fixture_schema.json`, keeps:

- every reply byte for byte, as latin-1 text, with `date`, the
  `preloop-server-version` value, the ping timestamp and the port masked;
- whether the server closed the connection, and after how many whole
  seconds;
- uvicorn's access records and its warnings, masked as in the process
  corpus.

Requests that need the database are left out: an `Authorization` or
`x-api-key` header, or a `token`, `access_token` or `api_key` query
parameter, sends the request through the restricted CI check, which reads
it (a 503 here). `/api/v1/health` and `/api/v1/version` answer from the
database as well, and wait for T1.x.

Replies depend on uvicorn, httptools and Starlette, so the cases run only
under the versions the production image pins and skip elsewhere:

```bash
cd backend
PRELOOP_RECORD_GATEWAY_WIRE=1 PRELOOP_DISABLE_TELEMETRY=true \
  python -m pytest tests/gateway_wire -q -p no:cacheprovider
```

Without `PRELOOP_RECORD_GATEWAY_WIRE` the same command replays each case and
diffs it against its fixture.

## What the recording shows (uvicorn 0.52.4, httptools 0.8.0, Starlette 1.6.0)

- **Parser:** uvicorn parses HTTP/1 with httptools (llhttp), not h11.
  llhttp knows a fixed method list (`PROPFIND`, `PURGE`, `QUERY` and the
  like reach routing; `FOO`, `get` and `Get` do not), keeps request targets
  up to 65535 bytes, and sets no limit on header count or size (10000
  headers and a 1 MiB value pass). `Content-Length` with
  `Transfer-Encoding`, two lengths, a bad length, a space in the path or a
  header name, a raw non-ASCII byte in the path, `HTTP/1.2` and the HTTP/2
  preface are invalid requests. A request line with no version is HTTP/0.9
  and is served, and so is `HTTP/2.0`.
- **Invalid requests:** `400` with the text `Invalid HTTP request received.`,
  `connection: close`, no version header and no access record, and a
  `uvicorn.error` warning with the same text. With
  `Transfer-Encoding: gzip` the head is accepted and the body is not: the
  400 goes out, then the route's access record is logged for a reply that
  never reaches the client.
- **Header order:** `date`, `server: uvicorn`, then the route's headers
  (Starlette writes `content-length` before `content-type`), then what each
  middleware adds from the inside out: CORS, HSTS, and last
  `preloop-server-version`. The version header goes on every reply whose
  decoded path is `/api/v1` or starts with `/api/v1/`, including 404, 405,
  redirects and preflights, and on none other. `connection: close` is
  appended when the request sent exactly `Connection: close`.
- **Not found, wrong method:** `{"detail":"Not Found"}` and
  `{"detail":"Method Not Allowed"}` with `allow: GET`. GET routes do not
  answer HEAD (405), and OPTIONS without CORS headers is a 405 too. HEAD
  replies keep `content-length` and send no body.
- **Paths:** the path is percent-decoded before routing (`/api%2Fv1%2Fping`
  is the probe, and `%ff` decodes to U+FFFD). Double slashes and dot
  segments are not normalized. A trailing slash redirects (307) to the
  path without it, whatever the method, keeping the query string. The
  location is built from the scheme, the `Host` header (or the bound
  address when there is none or it has a space) and the decoded path.
- **Proxy headers:** uvicorn trusts `FORWARDED_ALLOW_IPS` (default
  `127.0.0.1`; networks must be strict, other values are literals, `*`
  trusts all). From a trusted peer the last `X-Forwarded-Proto` sets the
  scheme when it is exactly `http`, `https`, `ws` or `wss` (after
  stripping), and `X-Forwarded-For` sets the logged client: the last
  untrusted entry, or the first when all are trusted or everyone is.
- **HSTS** (on by default, one year): added when the scheme is `https` or
  the first `X-Forwarded-Proto` header's first value is `https` in any
  case, from any peer. An absolute-form `https://` target does not count.
- **CORS** (Starlette 1.6): preflights list `DELETE, GET, HEAD, OPTIONS,
  PATCH, POST, PUT` with `vary: Origin`; simple replies get `vary` only
  when the origin is allowed. Headers are read as latin-1, and the first of
  repeated headers decides.
- **Keep-alive:** an idle connection closes 5 seconds after its last
  response, and a new request restarts the wait. A connection that never
  completes a request head is not timed out. HTTP/1.0 closes after each
  reply, with or without `Connection: keep-alive`, and its status line
  still says `HTTP/1.1`.
- **Access log:** LiteLLM installs a filter on `uvicorn.access` that
  redacts credentials in the request target (`?apikey=…` becomes
  `?REDACTED`, a percent-encoded name too), scans at most 512 characters
  (a longer target is cut back to a whole query parameter and marked
  `... (N more chars truncated) ...`), drops records for paths in
  `LITELLM_DISABLE_ACCESS_LOG_PATHS`, and is off with
  `LITELLM_DISABLE_REDACT_SECRETS=true`.

The CORS group of the [HTTP corpus](http-corpus.md) had been recorded under
Starlette 1.11; it is re-recorded under the pinned 1.6.0 and now compares
only under that version.
The golden case `gf.http.cors` carried the same 1.11 value; recording it
needs PostgreSQL, so that one value is corrected by hand to what 1.6.0
sends.

## Rust replay

`rust/crates/gateway-bin/tests/wire_corpus.rs` starts the binary once per
case with the case's environment, sends the same bytes, reads with the same
timeouts and masks, and compares the replies and the kept log records.
`KNOWN_GAPS` in that file names each case the binary still answers
differently, with the reason; a listed case must keep differing, so a fix
has to take it off the list. The gaps and the rulings they wait on are in
the [parity audit](parity-audit.md#status).

```bash
cd rust
cargo test --locked -p gateway-bin --test wire_corpus
WIRE_CASE=gw.path cargo test --locked -p gateway-bin --test wire_corpus
```
