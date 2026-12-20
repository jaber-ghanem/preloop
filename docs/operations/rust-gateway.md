# Rust gateway in front of the Python gateway

The model gateway can run as two processes: the Rust gateway (`rust/`) in
front and the Python gateway behind it. Clients see no difference. They use
the same URLs, port, routes, errors and usage records. Rust relays the
requests and streams, which use the most memory and CPU per call. Python
keeps every decision and every database write. The design is in
[the migration plan](../architecture/gateway-migration/index.md).

```
client ──► Rust gateway (port 8000) ──► Python gateway (internal port)
              │                            auth, models, budgets, policy,
              │                            usage rows
              └── native Responses upstream calls that Python hands back
```

- Rust forwards every request to Python with the same method, path, headers
  and body. Python answers it as it always has, except for a native
  Responses passthrough. For that one, it hands Rust the upstream request.
  Rust makes the call, relays the stream, and reports the result back to
  Python's `/internal/gateway/record`.
- Rust answers `/api/v1/ping` itself. `/api/v1/health` is forwarded, so a
  gateway pod is ready only when Python is.
- Rust and Python both read the same environment. The internal key that
  marks Rust's calls is derived from `SECRET_KEY`, so both must see the same
  value. The chart and the Compose file give both containers one env list
  for this reason.
- The Python port and `/internal/*` are not reachable from outside the pod
  (Helm) or the Compose network (Compose). Rust never forwards `/internal/*`,
  and it strips any copy of the internal key that a client sends.

## Helm

Set `gateway.rust.enabled: true`. It is off by default; `values-ci.yaml`
turns it on for preview installs.

- The gateway pod runs two containers from the release image:
  - `gateway`: the Rust binary (`/usr/local/bin/preloop-gateway`). It takes
    port 8000, the Service, the liveness and readiness probes, and the
    `preStop` delay.
  - `preloop`: the Python gateway, as a native sidecar (an init container
    with `restartPolicy: Always`) on `127.0.0.1:<gateway.rust.backendPort>`
    (8001 by default).
- Kubernetes starts Python first and waits for its startup probe. At
  shutdown it stops Python only after Rust has exited. Rust drains open
  streams within `terminationGracePeriodSeconds`, and Python is still
  running for each stream's final record call.
- Native sidecars need **Kubernetes 1.29 or later**. On an older cluster the
  pod never leaves `Init`, because the sidecar never exits.
- `gateway.resources` stays the Python container's budget.
  `gateway.rust.resources` sizes the Rust container (small: it only relays
  bytes). The HPA still scales the pod on CPU across both containers.
- Client addresses: Rust applies `FORWARDED_ALLOW_IPS` the way uvicorn did
  (default `127.0.0.1`), then passes the result to Python in
  `X-Forwarded-For`. Python trusts it because Rust connects from
  `127.0.0.1`. Set `FORWARDED_ALLOW_IPS` through `extraEnv` as before; both
  containers receive it.

**Rollback:** set `gateway.rust.enabled: false` and upgrade the release. The
pod returns to the single Python container it ran before, with the same
spec the chart rendered before the Rust option existed.

## Docker Compose (development)

`docker compose up` runs the Rust gateway as `gateway` (host port 8001, as
before) and the Python gateway as `gateway-backend`. `gateway-backend` has
no published port, and `gateway` waits until it is healthy.

To run the Python gateway directly, set `PRELOOP_GATEWAY_RUST=false` in
`.env` or the environment and recreate `gateway`. It then runs today's
Python command; `gateway-backend` keeps running but receives no traffic.

`gateway-backend` sets `FORWARDED_ALLOW_IPS='*'` so it trusts the client
address Rust forwards. Only Compose services can reach it.

The release Compose file (`docker-compose.release.yaml`) still runs the
Python gateway alone. The [cost check](gateway-migration-rust-results.md)
found no saving from this topology, so it stays that way.

## Logs

Rust writes uvicorn-style JSON log records to stdout, as the Python gateway
does. In Kubernetes, read them with `kubectl logs <pod> -c gateway`. The
Python side's logs are in `-c preloop`.
