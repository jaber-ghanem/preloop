"""Record the golden corpus, or replay it and assert the gateway still matches.

This is the executable form of G1 (route and protocol parity), G2 (wire
fidelity) and the persistence half of G4 from the migration plan. Today it
holds the Python gateway to its own recorded behavior; once the Rust data
plane exists the same corpus is what proves the replacement is drop-in.

Run with ``PRELOOP_RECORD_GATEWAY_GOLDEN=1`` to (re)write fixtures.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from preloop.models.models.user import User

from .cases import CASES
from .corpus import Fixture, dump_fixture, fixture_path, load_fixture
from .diff import describe
from .recorder import FixtureCase, record_case, recording_enabled
from .seeding import mint_runtime_token, seed_gateway_model
from .upstream import GoldenUpstream

pytestmark = pytest.mark.usefixtures("isolate_system_ai_models")


@pytest.mark.parametrize("case", CASES, ids=[case.id for case in CASES])
def test_fixture_matches_recorded_behavior(
    case: FixtureCase,
    golden_client: TestClient,
    db_session: Session,
    test_user: User,
    golden_upstream: GoldenUpstream,
    revision: str,
    asgi_spec_version: dict[str, Any],
) -> None:
    """Replay one case and compare it against its stored fixture."""
    model_api_key = "golden-upstream-key"
    seed_gateway_model(
        db_session,
        test_user.account_id,
        alias=case.seed.alias,
        provider_name=case.seed.provider_name,
        model_identifier=case.seed.model_identifier,
        api_endpoint=(
            golden_upstream.base_url if case.seed.point_at_upstream else None
        ),
        gateway_meta=case.seed.gateway_meta,
        api_key=model_api_key,
    )
    _, token = mint_runtime_token(
        db_session,
        test_user.account_id,
        test_user.id,
        principal=case.seed.principal,
    )
    db_session.flush()

    case.script(golden_upstream.script)

    recorded = record_case(
        case,
        client=golden_client,
        db=db_session,
        account_id=test_user.account_id,
        token=token,
        upstream=golden_upstream,
        revision=revision,
        asgi_spec_version=asgi_spec_version["spec_version"],
        credentials={
            model_api_key: "<credential:model_api_key>",
            token: "<credential:gateway_bearer>",
        },
    )

    path = fixture_path(case.id)
    if recording_enabled():
        dump_fixture(recorded)
        return

    assert path.exists(), (
        f"No fixture recorded for {case.id}. Re-run with "
        f"PRELOOP_RECORD_GATEWAY_GOLDEN=1 to create {path}."
    )
    _assert_matches(load_fixture(path), recorded)


def _assert_matches(expected: Fixture, actual: Fixture) -> None:
    differences = describe(expected.comparable, actual.comparable)
    if differences:
        pytest.fail(
            f"Gateway behavior drifted from fixture {expected.id}:\n"
            f"{differences}\n\n"
            "If the change is intended, re-record with "
            "PRELOOP_RECORD_GATEWAY_GOLDEN=1 and review the fixture diff.",
            pytrace=False,
        )
