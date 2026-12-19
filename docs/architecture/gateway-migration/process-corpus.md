# Gateway process corpus

What an operator sees the gateway process do: arguments, `HOST` and `PORT`,
the service role, signals and the drain, the exit status, and log output.
The [config corpus](config-corpus.md) records what each setting parses to;
this corpus records the process around it.

## How it is recorded

`backend/tests/gateway_process/recorder.py` starts the real
`python -m preloop.server` once per case in `cases.py`, in an empty working
directory, with `PRELOOP_SERVICE_ROLE=gateway`, an unreachable
`DATABASE_URL` and a free port. Only NATS is stubbed (`nats_stub.py`):
without it startup retries forever. The gateway role opens no database
connection before its first request, so no database is needed.

Each case runs its actions (requests, a bind check on `127.0.0.1` and `::1`,
a request held open with half a body, signals) and stores the
result in `backend/tests/fixtures/gateway_process/<id>.json`, checked
against `fixture_schema.json`:

- `events`: each action and what it saw (status, which addresses accept,
  whether the process exited within 3 seconds of a signal and whether the
  port still accepted);
- `exit`: `{"signal": "SIGTERM"}` when the process died by a signal,
  `{"code": n}` when it exited, or `{"killed_after_timeout": true}`;
- `stdout` and `stderr`: JSON log records and text lines in order, with
  times, pids, ports, client ports, the working directory and object
  addresses masked.

Log records are kept when they come from uvicorn's loggers or are
warnings and worse. The application's INFO records (plugins, background
workers skipped for the gateway role, the price catalog) and LiteLLM's
own output are not part of the contract. Cases for roles the gateway does
not serve (`logs: "uvicorn"`) keep only uvicorn's records, because those
roles' background workers log database failures in no fixed order.
Tracebacks are reduced to their header and last line.

Process behaviour depends on the interpreter and on uvicorn, so the cases
run only under the Python minor version in `Dockerfile` and the uvicorn
in `requirements/runtime.txt`, and skip elsewhere:

```bash
cd backend
PRELOOP_RECORD_GATEWAY_PROCESS=1 PRELOOP_DISABLE_TELEMETRY=true \
  python -m pytest tests/gateway_process -q --noconftest -p no:cacheprovider
```

Without `PRELOOP_RECORD_GATEWAY_PROCESS` the same command replays each case
and diffs it against its fixture.

## What the recording shows (Python 3.11, uvicorn 0.52.4)

- **Arguments:** argparse with `prog` `server.py`. Unknown arguments, a
  missing value and a non-integer `--port` exit 2 with the usage line and
  an `error:` line on stderr; `-h` prints the help on stdout and exits 0.
  `--port 0` and `--host ''` are falsy and fall back to `PORT` and `HOST`.
  `--debug` serves through uvicorn's reloader (plain-text reloader lines on
  stderr, exit 0 on SIGTERM). Compose runs the gateway with `--debug`.
- **Binding:** `0.0.0.0` and `127.0.0.1` accept IPv4 only; `::` and `::1`
  IPv6 only; `''` and `localhost` both; `[::1]` fails to start (exit 3).
- **Signals:** idle SIGTERM ends with the process killed by SIGTERM; idle
  SIGINT exits 0. With a request in flight the listener closes at once, the
  request finishes, then the process exits as above. A second SIGINT forces
  the exit (code 0); a second SIGTERM does not.
- **Logs:** one JSON object per line on stderr, keys `asctime`, `name`,
  `levelname`, `message`, plus uvicorn's `color_message` on some lines and
  `litellm_redacted` on every `uvicorn.error` record. `LOG_LEVEL=warning`
  silences the lifecycle and access lines.
- **Order:** argument errors first, then `LOG_LEVEL` and `ROOT_LOG_LEVEL`
  (`configure_logging`), then `PORT`, then the settings (loaded when uvicorn
  imports the app, before `Started server process`). A bind failure comes
  after application startup: an `uvicorn.error` record with the `OSError`,
  the two application shutdown lines, and exit 3.
- **Startup errors:** a bad `PORT`, `LOG_LEVEL` or setting prints a Python
  traceback (not JSON) and exits 1, before anything is bound.
- **Role:** `gateway` in any case serves. Unset, `all` and `api` run the
  application's own startup, which needs the database, and exit 3. An
  unknown role starts, answers `/api/v1/ping` but not `/openai/v1/*`, and
  logs in uvicorn's default plain text.
