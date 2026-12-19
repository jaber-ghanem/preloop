# llhttp corpus

uvicorn parses HTTP/1 with httptools 0.8.0, which wraps llhttp 9.4.1 (its
vendored `llhttp.c` is byte-identical to what llhttp's own build of the
`v9.4.1` tag generates). The Rust gateway parses with a safe-Rust port of the
same two layers, `rust/crates/gateway-llhttp`:

- the llhttp state machine, generated from the unmodified 9.4.1 grammar by
  an llparse-to-Rust generator (taken from Meta's MIT `ferroxygen_http1`
  and re-pinned to 9.4.1);
- llhttp's hand-written C (`http.c`, `api.c`), httptools' Cython wrapper
  (`parser.pyx`) and the http-parser URL parser behind `parse_url`, ported
  by hand.

This corpus proves the port against the real thing. It feeds inputs to a
real `httptools.HttpRequestParser`, whose protocol object has exactly the
methods uvicorn's `HttpToolsProtocol` defines. It records every callback,
with what the parser reports at that point (version, method, upgrade,
keep-alive), and every `feed_data` outcome (ok, upgrade offset, or error
class and message).

## Inputs (`backend/tests/gateway_llhttp/cases.py`)

- `wire`: every connection of every [wire corpus](wire-corpus.md) case.
- `handmade`: framing (`Content-Length`, `Transfer-Encoding`, chunks,
  extensions, trailers), versions, methods, line endings, special headers,
  pipelining, upgrades and broken requests.
- `bytes`: every byte value at 16 positions of a request.
- `mutants`: 3000 seeded random edits of the handmade inputs.
- `urls`: `parse_url` inputs, including every byte at 9 positions and the
  65535-byte limit.

Each parser input is fed whole, split at every position (sampled past 600
bytes) and one byte at a time. Handmade inputs are also fed with each
callback raising, as uvicorn's callbacks do for a bad URL, and with
`lenient_data_after_close` off.

## Recording and replay

```bash
cd backend
PRELOOP_RECORD_GATEWAY_LLHTTP=1 PRELOOP_DISABLE_TELEMETRY=true \
  python -m pytest tests/gateway_llhttp -q -p no:cacheprovider
```

Recording runs only when the installed httptools is the version
`requirements/runtime.txt` pins. Without the variable, the same command
checks the fixtures against httptools. `rust/crates/gateway-llhttp/tests/llhttp_corpus.rs`
replays every run against the Rust crate and must match all of them.
