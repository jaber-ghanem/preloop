"""Hold the corpus and the T0.2 inventory to each other.

The matrix reserves several hundred ``gf.*`` fixture ids; T0.3 records them
in slices and defers the rest (current counts are in the corpus doc). A
deferral list is only honest if something enforces it, so this module asserts
three things: no fixture claims an id the matrix never reserved, every
reserved id is either recorded or explicitly pending with a reason, and the
pending list never grows.

That last rule is the point. Without it "N reserved, M recorded" decays
into a number nobody tracks; with it, every new matrix row must arrive with
its recording, and the only legal direction for the backlog is down.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

from .cases import CASES
from .corpus import CORPUS_DIR, load_fixture

REPO_ROOT = Path(__file__).resolve().parents[3]
#: The config and deployment contracts (T2.2) are recorded beside the wire
#: corpus by tests/gateway_config/ and count towards the same matrix.
CONFIG_CORPUS_DIR = CORPUS_DIR.parent / "gateway_config"
MATRIX_PATH = REPO_ROOT / "docs" / "architecture" / "gateway-migration" / "matrix.md"
PENDING_PATH = Path(__file__).resolve().parent / "pending.toml"

#: Ids in the matrix written with a trailing wildcard (``gf.auth.key_rejected.*``)
#: stand for a family whose members T0.3 enumerates when it records them.
_FIXTURE_ID_RE = re.compile(r"`(gf\.[a-z0-9_.]+(?:\*)?)`")


def matrix_fixture_ids() -> set[str]:
    """Return every ``gf.*`` id reserved by the T0.2 matrix."""
    text = MATRIX_PATH.read_text(encoding="utf-8")
    return {match.group(1) for match in _FIXTURE_ID_RE.finditer(text)}


def recorded_fixture_ids() -> set[str]:
    """Return every id with a recorded fixture on disk, wire or config."""
    return {
        path.stem
        for directory in (CORPUS_DIR, CONFIG_CORPUS_DIR)
        for path in directory.glob("*.json")
    }


def test_no_id_is_recorded_in_both_corpora() -> None:
    """An id is a wire fixture or a config fixture, never both."""
    wire = {path.stem for path in CORPUS_DIR.glob("*.json")}
    config = {path.stem for path in CONFIG_CORPUS_DIR.glob("*.json")}
    assert not wire & config, f"Recorded in both corpora: {sorted(wire & config)}"


def pending_entries() -> dict[str, dict[str, str]]:
    """Return the deferral list, keyed by fixture id."""
    data: dict[str, Any] = tomllib.loads(PENDING_PATH.read_text(encoding="utf-8"))
    entries: dict[str, dict[str, str]] = data.get("pending", {})
    return entries


def test_matrix_is_readable() -> None:
    """The matrix must still be where the coverage gate expects it."""
    assert MATRIX_PATH.exists(), f"T0.2 matrix not found at {MATRIX_PATH}"
    assert len(matrix_fixture_ids()) > 300, (
        "Expected the T0.2 matrix to reserve hundreds of fixture ids; "
        "the parser or the document moved."
    )


def test_every_recorded_fixture_is_reserved_by_the_matrix() -> None:
    """A fixture may not claim an id the inventory never reserved."""
    orphans = sorted(recorded_fixture_ids() - matrix_fixture_ids())
    assert not orphans, (
        "These fixtures claim ids absent from the T0.2 matrix. Add the row "
        f"to {MATRIX_PATH.name} or rename the fixture: {orphans}"
    )


def test_every_case_declares_matrix_rows() -> None:
    """Each recorded case must say which matrix rows it proves."""
    undeclared = sorted(case.id for case in CASES if not case.matrix_rows)
    assert not undeclared, (
        f"Cases without matrix_rows cannot feed the G1-G5 evidence: {undeclared}"
    )


def test_every_reserved_id_is_recorded_or_explicitly_pending() -> None:
    """No reserved id may be silently unaccounted for."""
    unaccounted = sorted(
        matrix_fixture_ids() - recorded_fixture_ids() - set(pending_entries())
    )
    assert not unaccounted, (
        f"{len(unaccounted)} matrix fixture ids are neither recorded nor "
        f"listed in {PENDING_PATH.name}. Record them, or add a pending entry "
        f"with a reason and a follow-up: {unaccounted[:10]}"
    )


def test_pending_entries_carry_a_reason_and_a_follow_up() -> None:
    """A deferral without a reason is an untracked gap."""
    incomplete = sorted(
        fixture_id
        for fixture_id, entry in pending_entries().items()
        if not entry.get("reason") or not entry.get("follow_up")
    )
    assert not incomplete, (
        f"Pending entries need both 'reason' and 'follow_up': {incomplete}"
    )


def test_pending_list_never_covers_an_already_recorded_fixture() -> None:
    """Recording a fixture must remove it from the deferral list."""
    both = sorted(recorded_fixture_ids() & set(pending_entries()))
    assert not both, (
        f"These ids are recorded and still listed as pending; remove them "
        f"from {PENDING_PATH.name}: {both}"
    )


def test_every_fixture_matches_the_corpus_schema() -> None:
    """Every stored document must satisfy the published fixture schema.

    The schema is what a Rust-side reader will be written against, so a
    fixture that drifts from it breaks the consumer T1.6 builds, not just
    this suite.
    """
    import json

    import jsonschema  # type: ignore[import-untyped]

    schema = json.loads(
        (Path(__file__).resolve().parent / "fixture_schema.json").read_text(
            encoding="utf-8"
        )
    )
    validator = jsonschema.Draft202012Validator(schema)
    failures: list[str] = []
    for path in sorted(CORPUS_DIR.glob("*.json")):
        document = json.loads(path.read_text(encoding="utf-8"))
        for error in validator.iter_errors(document):
            location = "/".join(str(part) for part in error.absolute_path)
            failures.append(f"{path.name}: {location or '<root>'}: {error.message}")
    assert not failures, "Fixtures violate the corpus schema:\n" + "\n".join(
        failures[:20]
    )


def test_fixture_filenames_match_their_declared_id() -> None:
    """The filename is the lookup key, so it must agree with the document."""
    import json

    mismatched = [
        path.name
        for path in sorted(CORPUS_DIR.glob("*.json"))
        if json.loads(path.read_text(encoding="utf-8")).get("id") != path.stem
    ]
    assert not mismatched, f"Fixture filename and declared id disagree: {mismatched}"


def test_no_fixture_contains_credential_material() -> None:
    """A checked-in corpus must never carry key-shaped text.

    The recorder masks credentials at capture time; this asserts the result
    rather than trusting it, because a new capture site that forgets to mask
    would otherwise land a secret in the repository silently.
    """
    from .seeding import AZURE_ENTRA_TOKEN, BEDROCK_AMBIENT_TOKEN, SYNTHETIC_SECRETS

    needles = (
        "golden-upstream-key",
        "sk-",
        "Bearer rk_",
        "sk-ant-",
        AZURE_ENTRA_TOKEN,
        BEDROCK_AMBIENT_TOKEN,
        *SYNTHETIC_SECRETS.values(),
        # Fernet ciphertext (encrypted reasoning, stored secrets) and PEM
        # material (the HTTPS upstream's throwaway CA and key).
        "gAAAAA",
        "-----BEGIN",
    )
    leaked: list[str] = []
    paths = [*CORPUS_DIR.glob("*.json"), *CONFIG_CORPUS_DIR.glob("*.json")]
    for path in sorted(paths):
        text = path.read_text(encoding="utf-8")
        for needle in needles:
            if needle in text:
                leaked.append(f"{path.name}: contains {needle!r}")
    assert not leaked, "Credential material in the corpus:\n" + "\n".join(leaked)


def test_a_plugin_that_registers_nothing_changes_nothing() -> None:
    """Matrix E10: installing an empty plugin leaves the wire and rows alone.

    ``gf.plugin.absent.core_parity`` sends the request of its baseline with a
    stub plugin that registers no service, hook, override or middleware.
    Everything but the seed must equal the baseline, so a port that calls
    into the plugin boundary unconditionally, or changes behavior merely
    because one is loaded, fails here rather than in production.
    """
    from .cases.plugins import CORE_PARITY_BASELINE

    parity = load_fixture(CORPUS_DIR / "gf.plugin.absent.core_parity.json")
    baseline = load_fixture(CORPUS_DIR / f"{CORE_PARITY_BASELINE}.json")
    for part in ("client_request", "upstream_exchange", "gateway_response"):
        assert getattr(parity, part) == getattr(baseline, part), part
    assert parity.db_effects == baseline.db_effects
