"""Hold the Rust CI lane to the guarantees T0.5 wrote down.

The lane's value is not that it runs; it is that it runs the same compiler
every time, refuses to resolve a dependency the lockfile does not name, and
checks a downloaded binary before executing it. Each of those is one hurried
edit away from being untrue, and none of them fails loudly when it stops
holding: a `stable` channel still builds, a cargo command without `--locked`
still passes, an unchecked tarball still extracts.

See docs/architecture/gateway-migration/rust-ci.md.
"""

from __future__ import annotations

import json
import re
import subprocess
import tomllib

from tests.ci_workflow import REPO_ROOT, load_ci_jobs, step_script

RUST_DIR = REPO_ROOT / "rust"
CI_POLICY = REPO_ROOT / ".github" / "ci-policy.json"
DEPENDABOT = REPO_ROOT / ".github" / "dependabot.yml"
JOB = "rust-fast"


def _job() -> dict:
    return load_ci_jobs()[JOB]


def _cargo_commands() -> list[str]:
    """Every ``cargo`` invocation in the lane, one per line."""
    scripts = [
        step["run"] for step in _job()["steps"] if isinstance(step.get("run"), str)
    ]
    return [
        line.strip()
        for script in scripts
        for line in script.splitlines()
        if line.strip().startswith("cargo ")
    ]


def test_toolchain_is_pinned_to_an_exact_release() -> None:
    """``stable`` would change the compiler with nothing in the diff."""
    toolchain = tomllib.loads(
        (RUST_DIR / "rust-toolchain.toml").read_text(encoding="utf-8")
    )["toolchain"]
    channel = toolchain["channel"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", channel), (
        f"rust-toolchain.toml pins {channel!r}; the lane requires an exact "
        "x.y.z release so a toolchain bump is a reviewable commit"
    )
    assert set(toolchain["components"]) >= {"rustfmt", "clippy"}


def test_workspace_rust_version_matches_the_pinned_toolchain() -> None:
    """A manifest that outruns the pinned compiler fails only in CI."""
    workspace = tomllib.loads((RUST_DIR / "Cargo.toml").read_text(encoding="utf-8"))
    toolchain = tomllib.loads(
        (RUST_DIR / "rust-toolchain.toml").read_text(encoding="utf-8")
    )
    assert (
        workspace["workspace"]["package"]["rust-version"]
        == toolchain["toolchain"]["channel"]
    )


def test_lockfile_is_committed() -> None:
    """``--locked`` is only a guarantee if the lockfile is in the tree.

    Ignoring ``Cargo.lock`` is the house style for a published library, and
    this workspace builds a binary. The habit would silently turn every
    ``--locked`` in the lane into a no-op.
    """
    assert (RUST_DIR / "Cargo.lock").exists(), "rust/Cargo.lock must be committed"
    ignored = subprocess.run(
        ["git", "check-ignore", "-q", "rust/Cargo.lock"],
        cwd=REPO_ROOT,
        capture_output=True,
        check=False,
    )
    assert ignored.returncode != 0, "rust/Cargo.lock is gitignored"


def test_every_cargo_command_is_locked() -> None:
    """A resolve in CI is a build nobody reviewed."""
    exempt = ("cargo --version", "cargo clippy --version", "cargo fmt --version")
    offenders = [
        command
        for command in _cargo_commands()
        if not command.startswith(exempt)
        and not command.startswith(("cargo fmt ", "cargo deny "))
        and "--locked" not in command
    ]
    assert not offenders, f"cargo commands missing --locked: {offenders}"


def test_clippy_denies_warnings() -> None:
    """A warning nobody fails on is a warning nobody reads."""
    clippy = [c for c in _cargo_commands() if c.startswith("cargo clippy --locked")]
    assert clippy, "the lane must run clippy"
    assert all("-D warnings" in command for command in clippy), clippy


def test_lint_policy_lives_in_the_manifest() -> None:
    """Local `cargo clippy` must give the same verdict CI does."""
    workspace = tomllib.loads((RUST_DIR / "Cargo.toml").read_text(encoding="utf-8"))[
        "workspace"
    ]
    assert workspace["lints"]["rust"]["unsafe_code"] == "forbid"
    assert "clippy" in workspace["lints"]


def test_cargo_deny_is_checked_before_it_runs() -> None:
    """A downloaded binary is verified, or it is an arbitrary binary."""
    job = _job()
    setup = step_script(job, "Set up cargo-deny")
    assert "sha256sum --check" in setup
    assert "CARGO_DENY_SHA256" in setup
    digest = job["env"]["CARGO_DENY_SHA256"]
    assert re.fullmatch(r"[0-9a-f]{64}", str(digest)), digest
    version = str(job["env"]["CARGO_DENY_VERSION"])
    assert re.fullmatch(r"\d+\.\d+\.\d+", version), version
    assert "CARGO_DENY_VERSION" in setup
    assert '>> "$GITHUB_PATH"' in setup
    steps = [step.get("name") for step in job["steps"]]
    assert steps.index("Set up cargo-deny") < steps.index("Check supply-chain policy")


def test_supply_chain_policy_covers_every_check() -> None:
    """deny.toml must answer all four questions, not just advisories."""
    policy = tomllib.loads((RUST_DIR / "deny.toml").read_text(encoding="utf-8"))
    assert {"advisories", "bans", "licenses", "sources"} <= set(policy)
    assert policy["bans"]["multiple-versions"] == "deny"
    assert policy["bans"]["wildcards"] == "deny"
    assert policy["sources"]["unknown-registry"] == "deny"
    assert policy["sources"]["unknown-git"] == "deny"
    assert policy["licenses"]["allow"], "an empty allow-list permits nothing"


def test_path_filter_selects_the_lane() -> None:
    """Without the filter the job never runs and nothing says so."""
    legacy = json.loads(CI_POLICY.read_text(encoding="utf-8"))["legacy"]
    assert legacy["rust"] == ["rust/**"]
    condition = _job()["if"]
    assert "needs.changes.outputs.rust == 'true'" in condition
    # A job below a skipped need inherits an implicit success() that is false;
    # tests/test_ci_skipped_ancestor_conditions.py is the general guard.
    assert "!cancelled()" in condition


def test_fast_gate_waits_for_the_lane() -> None:
    """A green `fast` with a red Rust lane is a false gate."""
    jobs = load_ci_jobs()
    assert JOB in jobs["fast"]["needs"]
    assert JOB in jobs["cancel-fast-failure"]["needs"]
    completeness = step_script(jobs["fast"], "Require complete fast checks")
    assert "('rust-fast', 'rust')" in completeness


def test_dependabot_watches_the_workspace() -> None:
    """Routine updates are a mechanism, not someone noticing."""
    text = DEPENDABOT.read_text(encoding="utf-8")
    assert "package-ecosystem: cargo" in text
    assert "directory: /rust" in text


def test_container_build_is_reproducible() -> None:
    """The image pins what it builds from and what it builds with."""
    dockerfile = (RUST_DIR / "Dockerfile").read_text(encoding="utf-8")
    bases = [
        line.split()[1] for line in dockerfile.splitlines() if line.startswith("FROM ")
    ]
    assert bases, "rust/Dockerfile declares no base image"
    unpinned = [base for base in bases if "@sha256:" not in base]
    assert not unpinned, f"base images must be digest-pinned: {unpinned}"
    builds = [line.strip() for line in dockerfile.splitlines() if "cargo build" in line]
    assert builds, "rust/Dockerfile does not build the binary"
    assert all("--locked" in line for line in builds), builds


def test_release_image_ships_the_release_binary() -> None:
    """The release image builds the gateway with rust/Dockerfile's toolchain
    image, from the lockfile, without the test-only features."""
    rust_base = next(
        line.split()[1]
        for line in (RUST_DIR / "Dockerfile").read_text(encoding="utf-8").splitlines()
        if line.startswith("FROM ")
    )
    release = (RUST_DIR.parent / "Dockerfile").read_text(encoding="utf-8")
    stage = next(
        line for line in release.splitlines() if line.endswith(" AS rust-gateway")
    )
    assert rust_base in stage.split()
    assert "--platform=$BUILDPLATFORM" in stage
    builds = [line.strip() for line in release.splitlines() if "cargo build" in line]
    assert len(builds) == 1, builds
    assert "--locked" in builds[0] and "--release" in builds[0]
    assert "--features" not in builds[0] and "--all-features" not in builds[0]
    assert (
        "COPY --from=rust-gateway /preloop-gateway /usr/local/bin/preloop-gateway"
        in release
    )
    ignored = (RUST_DIR.parent / ".dockerignore").read_text(encoding="utf-8")
    assert "rust/target/" in ignored.splitlines()


def test_contract_suite_runs_against_python_and_rust() -> None:
    """The contract suite is proved on Python and run with Rust in front.

    Without the Python run, a broken test could pass on Rust unnoticed;
    without the Rust run, the suite would not check the migration.
    """
    scripts = [
        step["run"]
        for step in load_ci_jobs()["rust-acceptance"]["steps"]
        if isinstance(step.get("run"), str)
    ]
    runs = [line for line in scripts if "tests/gateway_contract" in line]
    assert any("--contract-gateway=python" in line for line in runs), runs
    assert any("--contract-gateway=rust-front" in line for line in runs), runs


def test_contract_suite_runs_with_native_routes_on_and_off() -> None:
    """Rust is checked both serving its native routes and forwarding them."""
    steps = [
        step
        for step in load_ci_jobs()["rust-acceptance"]["steps"]
        if "--contract-gateway=rust-front" in str(step.get("run"))
    ]
    native = [step.get("env", {}).get("PRELOOP_CONTRACT_NATIVE_ROUTES") for step in steps]
    assert None in native, native  # the suite's default: every ported group
    assert "" in native, native


def test_store_queries_run_against_the_migrated_schema() -> None:
    """A migration that breaks a Rust gateway query fails the Rust job."""
    steps = load_ci_jobs()["rust-acceptance"]["steps"]
    names = [step.get("name") for step in steps]
    store = names.index("Run the Rust store's database tests")
    assert names.index("Initialize database") < store, names
    run = str(steps[store]["run"])
    assert 'PRELOOP_STORE_TEST_DATABASE_URL="$DATABASE_URL"' in run
    assert "-p gateway-store --test schema" in run
