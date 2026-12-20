"""The coverage report reads the inventory and the suite correctly.

These run in every backend run: they need no gateway or database.
"""

from __future__ import annotations

from tests.gateway_contract import coverage


def test_every_covered_row_exists_in_the_inventory() -> None:
    """A ``covers`` id that isn't a matrix row is a typo or a stale id."""
    rows = set(coverage.matrix_rows())
    unknown = sorted(set(coverage.covered()) - rows)
    assert unknown == []


def test_the_inventory_is_read() -> None:
    """The matrix still has its row ids in the expected form."""
    rows = coverage.matrix_rows()
    assert len(rows) > 100
    assert rows[0] == "R1"
    assert len(rows) == len(set(rows))
