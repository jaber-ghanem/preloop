"""Fixtures for the gateway contract suite (see ``gateway.py``)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Callable, Iterator

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from tests.gateway_contract.fake_upstream import FakeUpstream
from tests.gateway_contract.gateway import GATEWAY_ENV, GatewayUnderTest
from tests.gateway_contract.plugin import OPTION
from tests.gateway_contract.tenant import Tenant


@pytest.fixture(scope="session")
def contract_choice(request: pytest.FixtureRequest) -> str:
    """The gateway picked with ``--contract-gateway``; skips without it."""
    choice = request.config.getoption(OPTION)
    if not choice:
        pytest.skip(f"the contract suite runs only with {OPTION}")
    return str(choice)


@pytest.fixture(scope="session")
def fake_upstream(contract_choice: str) -> Iterator[FakeUpstream]:
    """The fake provider every contract model calls."""
    fake = FakeUpstream()
    yield fake
    fake.close()


@pytest.fixture(scope="session")
def gateway_under_test(
    contract_choice: str,
    fake_upstream: FakeUpstream,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[GatewayUnderTest]:
    """The running gateway: started here unless a URL was given."""
    from preloop.config import settings

    logdir: Path = tmp_path_factory.mktemp("contract-gateway")
    gateway = GatewayUnderTest(contract_choice, settings.security.secret_key, logdir)
    yield gateway
    gateway.stop()


@pytest.fixture(scope="session")
def contract_sessions(contract_choice: str) -> Iterator[sessionmaker[Session]]:
    """Sessions that commit, so the gateway process sees the rows.

    Models point at the fake provider on 127.0.0.1, which model validation
    refuses unless an operator allows it; this process allows it as the
    gateway process does (``GATEWAY_ENV``).
    """
    from preloop.config import settings

    allowed = settings.model_endpoint_allowed_cidrs
    settings.model_endpoint_allowed_cidrs = GATEWAY_ENV["MODEL_ENDPOINT_ALLOWED_CIDRS"]
    engine = create_engine(os.environ["DATABASE_URL"])
    try:
        yield sessionmaker(bind=engine, expire_on_commit=False)
    finally:
        engine.dispose()
        settings.model_endpoint_allowed_cidrs = allowed


@pytest.fixture
def upstream(fake_upstream: FakeUpstream) -> Iterator[FakeUpstream]:
    """The fake provider, with no scripts or requests left from other tests."""
    fake_upstream.reset()
    yield fake_upstream
    fake_upstream.reset()


@pytest.fixture
def make_tenant(
    contract_sessions: sessionmaker[Session], upstream: FakeUpstream
) -> Callable[[], Tenant]:
    """Create further accounts, for tests that need two."""
    return lambda: Tenant(contract_sessions, upstream.url)


@pytest.fixture
def tenant(make_tenant: Callable[[], Tenant]) -> Tenant:
    """A fresh account for one test."""
    return make_tenant()


@pytest.fixture
def gateway(gateway_under_test: GatewayUnderTest) -> Iterator[httpx.Client]:
    """An HTTP client for the gateway under test."""
    with httpx.Client(
        base_url=gateway_under_test.url, timeout=30, trust_env=False
    ) as client:
        yield client
