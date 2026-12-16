"""Readable structural diffs for replay failures.

A failing parity assertion is read by someone deciding whether the gateway
changed or the fixture is stale. ``assert actual == expected`` on a nested
document the size of a recorded SSE stream does not support that decision, so
the comparison is flattened to leaf paths and reported as a short list of
concrete differences.
"""

from __future__ import annotations

from typing import Any, Iterator


def flatten(value: Any, prefix: str = "") -> Iterator[tuple[str, Any]]:
    """Yield ``(path, leaf)`` pairs for a nested document."""
    if isinstance(value, dict):
        for key in sorted(value):
            yield from flatten(value[key], f"{prefix}.{key}" if prefix else str(key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from flatten(item, f"{prefix}[{index}]")
    else:
        yield prefix, value


def describe(expected: Any, actual: Any, *, limit: int = 25) -> str:
    """Return a human-readable account of how ``actual`` differs.

    Args:
        expected: The stored fixture's comparable section.
        actual: The freshly recorded section.
        limit: Maximum differences to list before summarizing the rest.

    Returns:
        A multi-line description, or an empty string when they match.
    """
    expected_leaves = dict(flatten(expected))
    actual_leaves = dict(flatten(actual))
    lines: list[str] = []

    for path in sorted(set(expected_leaves) | set(actual_leaves)):
        if path not in actual_leaves:
            lines.append(f"  - {path}: missing (expected {expected_leaves[path]!r})")
        elif path not in expected_leaves:
            lines.append(f"  + {path}: unexpected ({actual_leaves[path]!r})")
        elif expected_leaves[path] != actual_leaves[path]:
            lines.append(
                f"  ~ {path}: expected {expected_leaves[path]!r}, "
                f"got {actual_leaves[path]!r}"
            )

    if not lines:
        return ""
    shown, hidden = lines[:limit], len(lines) - limit
    body = "\n".join(shown)
    if hidden > 0:
        body += f"\n  ... and {hidden} more difference(s)"
    return body
