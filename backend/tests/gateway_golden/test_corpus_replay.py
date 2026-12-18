"""Record the golden corpus, or replay it and assert the gateway still matches.

This is the executable form of G1 (route and protocol parity), G2 (wire
fidelity) and the persistence half of G4 from the migration plan. Today it
holds the Python gateway to its own recorded behavior; once the Rust data
plane exists the same corpus is what proves the replacement is drop-in.

Run with ``PRELOOP_RECORD_GATEWAY_GOLDEN=1`` to (re)write fixtures.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from preloop.models.models.user import User

from .cases import CASES
from .corpus import Fixture, dump_fixture, fixture_path, load_fixture
from .diff import describe
from .recorder import FixtureCase, record_case, recording_enabled
from .seeding import seed_case
from .runner import GoldenRunner
from .upstream import GoldenUpstream, GoldenWsUpstream

pytestmark = pytest.mark.usefixtures("isolate_system_ai_models")


@pytest.mark.parametrize("case", CASES, ids=[case.id for case in CASES])
def test_fixture_matches_recorded_behavior(
    case: FixtureCase,
    golden_client: TestClient,
    db_session: Session,
    test_user: User,
    golden_upstream: GoldenUpstream,
    golden_ws_upstream: GoldenWsUpstream,
    golden_runner: GoldenRunner,
    revision: str,
    asgi_spec_version: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Replay one case and compare it against its stored fixture."""
    seeded = seed_case(
        db_session,
        test_user,
        case.seed,
        upstream_base_url=golden_upstream.base_url,
        monkeypatch=monkeypatch,
        upstream_tls_base_url=golden_upstream.tls_base_url,
        upstream_ca_path=golden_upstream.ca_path,
        ws_upstream_url=golden_ws_upstream.url,
        runner=golden_runner,
        request_specs=[spec.to_json() for spec in (*case.prelude, case.request)],
    )

    case.script(golden_upstream.script)
    case.ws_script(golden_ws_upstream.script)
    case.runner_script(golden_runner.script)

    with caplog.at_level(logging.DEBUG):
        recorded = record_case(
            case,
            client=golden_client,
            db=db_session,
            account_id=test_user.account_id,
            substitutions=seeded.substitutions,
            upstream=golden_upstream,
            revision=revision,
            asgi_spec_version=asgi_spec_version["spec_version"],
            credentials=seeded.credentials,
            observe=seeded.observe,
            literals=seeded.literals,
            ws_upstream=golden_ws_upstream,
            runner=golden_runner,
        )
    _assert_no_secret_reaches_client_or_logs(recorded, caplog.text, seeded.secrets)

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


def _assert_no_secret_reaches_client_or_logs(
    recorded: Fixture, log_text: str, secrets: list[str]
) -> None:
    """Hold every case to the A10 rule: credentials never leak.

    The client response and everything logged while serving it must be free
    of every credential the case minted: the caller's bearer, the model's
    upstream key or OAuth access token, and any execution marker. This runs
    on every case rather than as one fixture, because a leak is just as bad
    on a success path as on a rejection.
    """
    response_text = json.dumps(recorded.gateway_response, default=str)
    leaked = [
        f"{where}: {secret[:6]}..."
        for secret in secrets
        if secret
        for where, text in (("response", response_text), ("logs", log_text))
        if secret in text
    ]
    assert not leaked, f"Credential material escaped in {recorded.id}: {leaked}"
