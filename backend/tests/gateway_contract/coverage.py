"""Which route-inventory rows the contract suite covers.

``python -m tests.gateway_contract.coverage`` (from ``backend/``) lists the
rows of ``docs/architecture/gateway-migration/matrix.md`` with the contract
tests that name them in ``@pytest.mark.covers``, then the rows no test
covers yet. It reads the test files' source, so it needs no database or
gateway.
"""

from __future__ import annotations

import ast
import re
from collections import defaultdict
from pathlib import Path
from typing import Dict, List

HERE = Path(__file__).resolve().parent
MATRIX = HERE.parents[2] / "docs" / "architecture" / "gateway-migration" / "matrix.md"
_ROW = re.compile(r"^\| `([A-Z]+[0-9]+)` \|", re.MULTILINE)


def matrix_rows() -> List[str]:
    """The inventory's row ids, in document order."""
    return _ROW.findall(MATRIX.read_text(encoding="utf-8"))


def _covers(decorator: ast.expr) -> List[str]:
    if not isinstance(decorator, ast.Call):
        return []
    func = decorator.func
    if not (isinstance(func, ast.Attribute) and func.attr == "covers"):
        return []
    return [
        arg.value
        for arg in decorator.args
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
    ]


def covered() -> Dict[str, List[str]]:
    """Row id to the contract tests (``file::name``) that cover it."""
    found: Dict[str, List[str]] = defaultdict(list)
    for path in sorted(HERE.glob("test_*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for decorator in node.decorator_list:
                    for row in _covers(decorator):
                        found[row].append(f"{path.name}::{node.name}")
    return dict(found)


def main() -> None:
    """Print covered and uncovered rows."""
    rows = matrix_rows()
    tests = covered()
    print(f"Covered: {sum(1 for row in rows if row in tests)} of {len(rows)} rows")
    for row in rows:
        if row in tests:
            print(f"  {row}: {len(tests[row])} tests")
    print("Not covered yet: " + ", ".join(row for row in rows if row not in tests))


if __name__ == "__main__":
    main()
