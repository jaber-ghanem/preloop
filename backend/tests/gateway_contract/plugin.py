"""Command-line switch and marker for the gateway contract suite.

Imported by ``tests/conftest.py``, so the option is known to every run.
Without ``--contract-gateway`` the suite is skipped: it starts gateway
processes and commits rows, which the unit-test runs should not do.
"""

from __future__ import annotations

import pytest

OPTION = "--contract-gateway"


def add_options(parser: pytest.Parser) -> None:
    """Add ``--contract-gateway``."""
    parser.addoption(
        OPTION,
        default=None,
        help="run the gateway contract suite against python (Python gateway), "
        "rust-front (Rust in front of it; PRELOOP_RUST_GATEWAY_BIN) or a "
        "running gateway's URL",
    )


def configure(config: pytest.Config) -> None:
    """Register the ``covers`` marker."""
    config.addinivalue_line(
        "markers",
        "covers(*ids): the route-inventory rows (matrix.md) a contract test covers",
    )
