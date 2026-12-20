# Rust CI lane (T0.5)

Status: complete (2026-12-15).
Plan: [Gateway Rust migration](index.md).

T2.1 opens Phase 2 with "crates compiling in CI; image builds" as its exit
criterion. Without this task, the first Rust pull request would have to invent
toolchain pinning, lint policy, caching, supply-chain rules and path routing
*while* writing the gateway skeleton, and every one of those decisions would
be reviewed as a footnote to a thousand lines of new code. T0.5 lands them
first, on a workspace small enough that each one can be argued on its own.

What exists after T0.5 is one crate, a lane that builds and lints and tests
it, a supply-chain gate, and a container build. What does not exist is a
gateway; `preloop-gateway --version` is the whole binary.

## The workspace

| Path | Role |
|---|---|
| `rust/rust-toolchain.toml` | The compiler, pinned to an exact release. |
| `rust/Cargo.toml` | Workspace, shared package metadata, lint policy. |
| `rust/Cargo.lock` | Committed. Every `cargo` invocation passes `--locked`. |
| `rust/crates/gateway-core/` | Shared types. Today: build provenance and the `preloop-gateway` binary. |
| `rust/deny.toml` | Advisory, licence, duplicate-version and source policy. |
| `rust/Dockerfile` | Container build. Not published, not the release image. |

`gateway-core` holds `BuildInfo` and `build_info()`, which answer `--version`
with three facts: what the binary is, which release it was cut from, and which
commit it was built at. That is the contract T2.1 needs, and it is a real
function with real tests rather than a placeholder that proves nothing about
the lane.

T2.1 (2026-12-18) added `gateway-http`, `gateway-providers`, `gateway-relay`,
`gateway-accounting`, `gateway-control-client` and `gateway-bin`, which owns the
`preloop-gateway` binary. The lane needed no change: it builds, lints and tests
the workspace, not a list of crate names. Path dependencies carry
`version = "0.0.0"` because `cargo deny` treats a versionless path dependency
as a wildcard.

Task 7 (2026-12-21) added `gateway-store`: sqlx, the gateway's own database
pool, API-key authentication and the model inventory. `deny.toml` skips the
older `base64` and `hashbrown` that sqlx 0.9 pins. Its query test
(`tests/schema.rs`) runs only with `PRELOOP_STORE_TEST_DATABASE_URL` set;
the `rust-acceptance` job sets it to the migrated CI database, so a
migration that breaks a gateway query fails there.

## What the lane guarantees

### The same compiler, every time

`rust-toolchain.toml` pins `channel` to an exact `x.y.z`. `stable` would mean
the compiler changes under CI with nothing in the diff to explain it: a lint
added in a new release turns a green branch red, and a developer's local
`cargo build` is a different compiler from the one that produced the image. An
exact pin makes a toolchain bump a reviewable commit, and dependabot is
deliberately not pointed at the file, so the bump stays deliberate.

The lane installs nothing: GitHub's hosted image ships `rustup`, which reads
the toolchain file and fetches exactly what it names. That is also why the job
runs on hosted `ubuntu-24.04` rather than through `pick-runners.sh` — the
self-hosted images are not known to carry a `rustup`. Routing is a follow-up,
not a prerequisite.

### The dependencies the lockfile names, and no others

`rust/Cargo.lock` is committed and every command passes `--locked`. A resolve
that happens in CI is a build nobody reviewed; `--locked` turns a stale
lockfile into a failure at the start of the job instead of a silent upgrade in
the middle of it.

Dependabot watches the workspace through the existing `routine-dependencies`
group, for the reason recorded at the top of `.github/dependabot.yml`: timely
security updates are an obligation, and "someone notices" is not a mechanism.
A cargo lockfile has no separate compile step, so unlike the backend's
uv-compiled locks it is safe for dependabot to rewrite directly.

### Lint policy in the manifest, not the command line

`[workspace.lints]` sets `unsafe_code = "forbid"`, `missing_docs`,
`unreachable_pub`, and clippy's `all` and `pedantic` groups. Putting the policy
in `Cargo.toml` means `cargo clippy` on a developer machine returns the same
verdict CI does; the workflow adds only `-D warnings`, which decides what
happens to a finding rather than what counts as one.

### A supply-chain gate, written before it is needed

`cargo deny check` runs on every pull request that touches `rust/`, covering
all four checks: advisories, bans, licences and sources. `deny.toml` denies
duplicate versions, wildcards, unknown registries and unknown git sources, and
allows permissive licences only — a copyleft dependency in a binary that ships
in the Preloop image is a distribution question that must be answered
deliberately, not resolved by a transitive pull.

The policy is written while the workspace has zero dependencies and every
answer is cheap, rather than at the pull request that adds a hundred
transitive crates and has somewhere else to be.

cargo-deny itself is downloaded, not installed from source: a pinned version
and a pinned sha256, checked before the binary runs. That is the pattern
`docs.yml` already uses for ShellCheck and PowerShell. It runs inside
`rust-fast` while the workspace is small; if it starts costing real time, it
moves to its own job.

### A container that builds from pinned inputs

`rust/Dockerfile` is a two-stage build: a digest-pinned `rust:1.100.1-slim`
builder and a digest-pinned `debian:bookworm-slim` runtime with no toolchain,
no source and no package-manager state in the final layer, running as a
non-root user. The commit arrives as `--build-arg GIT_SHA` and is stamped into
`BuildInfo`; a build with no commit to report says `unknown` rather than
leaving the field blank.

CI builds the image and does not push it. Folding the binary into the release
image — and into `scripts/release.py --check-versions`, which does not yet
know about `rust/Cargo.toml` — lands with T2.1/Phase 5, when there is a server
to ship.

## How the lane is wired into CI

| Piece | Where |
|---|---|
| Path filter | `.github/ci-policy.json`, `legacy.rust: ["rust/**"]` |
| Flag | `scripts/ci_select.py` computes one output per `legacy` key; `ci.yml` declares `rust` |
| Job | `rust-fast` in `.github/workflows/ci.yml` |
| Gate | `rust-fast` is in `fast`'s `needs` **and** in its completeness assertion |
| Early exit | `rust-fast` is in `cancel-fast-failure`'s `needs` |
| Updates | `.github/dependabot.yml`, `package-ecosystem: cargo` |

Being in `fast`'s `needs` is not by itself a gate: `fast` runs with
`always() && !cancelled()`, so its "Require complete fast checks" step is what
actually decides. A job added to `needs` without a line there can fail without
failing the run.

## Running the lane locally

```bash
cd rust
cargo fmt --check
cargo clippy --locked --all-targets --all-features -- -D warnings
cargo build --locked
cargo test --locked
cargo deny check
docker build --build-arg GIT_SHA="$(git rev-parse --short HEAD)" .
```

`backend/tests/test_rust_ci_workflow.py` holds the lane to the guarantees
above. The point is that none of them fails loudly when it stops holding: a
`stable` channel still builds, a cargo command without `--locked` still
passes, an unchecked tarball still extracts, and a `Cargo.lock` added to
`.gitignore` turns every `--locked` into a no-op. The test is what makes those
edits visible.

## The gateway tests through the Rust gateway

The `rust-acceptance` job runs the gateway tests written before the
migration with every request sent through the Rust binary (task 3 of the
[migration plan](index.md)). It needs the build with the test-only upstream
override, which a normal build never contains (`rust-fast` checks that):

```bash
cd rust && cargo build --locked --bin preloop-gateway --features gateway-http/test-routes
cd ../backend && PRELOOP_RUST_GATEWAY_BIN=$PWD/../rust/target/debug/preloop-gateway \
  pytest tests/endpoints tests/integration/test_gateway_e2e.py --gateway-via-rust
```

The flag selects the acceptance suite itself; the summary at the end says
how many tests sent requests through Rust, how many handed-off upstream
calls it made, and which tests are excluded. The job is advisory while the
migration is in progress: the fast gate does not wait for it.

## Deliberately deferred

- **Picker routing.** `rust-fast` stays on hosted runners until Rust CI time
  is worth the capacity-sharing complexity.
- **Release-image wiring.** The binary is built, not shipped.
- **musl and cross-compilation.** `deny.toml` resolves against linux gnu and
  musl targets so a crate that cannot build for musl fails now rather than in
  Phase 5; CI compiles gnu only, because that is the only artifact anything
  consumes.
- **A split fast/full pair.** The Go lane has one; this workspace is small
  enough that splitting it would cost more in queueing than it saves.
