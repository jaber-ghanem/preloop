"""Hold the gateway's environment to the config corpus (T2.2).

``inventory.py`` lists every variable a dedicated gateway process can read.
Each one must be claimed by a config fixture case or excluded with a reason
in ``not_gateway.toml``; each computed read must be acknowledged there with
the names it resolves to. A new variable on the gateway path therefore fails
here until someone records what it does or says why the port can ignore it,
and the Rust gateway's config diff can start from a list that is complete.
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

import pytest

from .cases import CASES
from .inventory import Inventory, build_inventory

EXCLUSIONS_PATH = Path(__file__).resolve().parent / "not_gateway.toml"


def _exclusions() -> dict[str, Any]:
    data: dict[str, Any] = tomllib.loads(EXCLUSIONS_PATH.read_text(encoding="utf-8"))
    return data


def excluded_names() -> set[str]:
    """Names ``not_gateway.toml`` excludes outright."""
    return {
        name for group in _exclusions().get("excluded", []) for name in group["names"]
    }


def dynamic_acknowledgements() -> dict[str, dict[str, Any]]:
    """Acknowledged computed reads, keyed by ``module:qualname``."""
    entries: dict[str, dict[str, Any]] = _exclusions().get("dynamic", {})
    return entries


def claimed_names() -> set[str]:
    """Names the config fixture cases account for."""
    return set().union(*(case.claimed_names() for case in CASES))


@pytest.fixture(scope="module")
def inventory() -> Inventory:
    return build_inventory()


def _required_names(inventory: Inventory) -> set[str]:
    """Inventory names plus what acknowledged dynamic reads resolve to."""
    resolved = {
        name
        for entry in dynamic_acknowledgements().values()
        for name in entry["names"]
        if "<" not in name
    }
    return set(inventory.names) | resolved


def test_inventory_finds_the_gateway_settings(inventory: Inventory) -> None:
    """The scan must still see the variables everyone knows the gateway reads.

    A refactor that hid reads from the parser (a new helper name, a settings
    object built some other way) would otherwise empty the inventory and
    pass every other test here.
    """
    for name in (
        "DATABASE_POOL_SIZE",
        "MODEL_GATEWAY_UPSTREAM_RETRY_MAX_ATTEMPTS",
        "CODEX_UPSTREAM_WEBSOCKET",
        "OPENROUTER_USAGE_ACCOUNTING",
        "HSTS_ENABLED",
        "PRELOOP_SERVICE_ROLE",
    ):
        assert name in inventory.names, f"inventory no longer finds {name}"
    assert len(inventory.names) > 250, len(inventory.names)


def test_every_gateway_variable_is_claimed_or_excluded(inventory: Inventory) -> None:
    """No variable the gateway can read is left unaccounted for."""
    unaccounted = sorted(
        _required_names(inventory) - claimed_names() - excluded_names()
    )
    details = [
        f"{name} (read in {', '.join(sorted(inventory.names.get(name, {'dynamic'})))})"
        for name in unaccounted
    ]
    assert not unaccounted, (
        f"{len(unaccounted)} variables the gateway can read are neither "
        "recorded by a config fixture (tests/gateway_config/cases.py) nor "
        f"excluded in {EXCLUSIONS_PATH.name}:\n  " + "\n  ".join(details)
    )


def test_every_computed_read_is_acknowledged(inventory: Inventory) -> None:
    """A read whose name the parser cannot see needs a human to name it."""
    missing = sorted(set(inventory.dynamic) - set(dynamic_acknowledgements()))
    assert not missing, (
        f"Computed environment reads without an entry in {EXCLUSIONS_PATH.name} "
        f"[dynamic]: {missing}"
    )
    incomplete = sorted(
        site
        for site, entry in dynamic_acknowledgements().items()
        if not entry.get("reason") or "names" not in entry
    )
    assert not incomplete, f"[dynamic] entries need 'names' and 'reason': {incomplete}"


def test_exclusions_name_only_variables_the_gateway_reads(inventory: Inventory) -> None:
    """Removing a read must remove its exclusion, or the list stops meaning much."""
    stale = sorted(excluded_names() - _required_names(inventory))
    assert not stale, (
        f"{EXCLUSIONS_PATH.name} excludes variables the gateway no longer reads; "
        f"delete them: {stale}"
    )
    stale_sites = sorted(set(dynamic_acknowledgements()) - set(inventory.dynamic))
    assert not stale_sites, (
        f"{EXCLUSIONS_PATH.name} acknowledges computed reads that no longer "
        f"exist; delete them: {stale_sites}"
    )


def test_no_variable_is_both_claimed_and_excluded() -> None:
    """A variable is either part of the contract or not."""
    both = sorted(claimed_names() & excluded_names())
    assert not both, f"Claimed by a fixture and excluded at once: {both}"


def test_exclusions_carry_reasons() -> None:
    """An exclusion without a reason is an untracked gap."""
    missing = [
        group.get("names", [])[:3]
        for group in _exclusions().get("excluded", [])
        if not group.get("reason")
    ]
    assert not missing, f"[[excluded]] groups without a reason: {missing}"
