"""Report what a dedicated gateway process loads and which variables it reads.

Run by ``inventory.py`` in a clean child interpreter. It wraps
``os.environ`` before anything from ``preloop`` is imported, builds the
gateway-role app, runs its startup with NATS stubbed out, answers the probe
routes, and prints one JSON document as the last line of stdout:

``modules``
    Every ``preloop.*`` module loaded by then.
``reads``
    ``[name, module]`` for each environment read whose nearest caller outside
    the standard library is ``preloop`` code. Third-party reads (LiteLLM,
    loguru, the OpenTelemetry SDK) are their libraries' contract, not the
    gateway's, and are left out.
"""

from __future__ import annotations

import json
import os
import sys
from types import FrameType
from typing import Any

_READS: set[tuple[str, str]] = set()

#: Frames to step over when attributing a read: ``os.getenv`` and the
#: ``Mapping.get`` it calls live in these modules.
_PASS_THROUGH = {"os", "_collections_abc", "collections.abc", "typing", __name__}


def _note(key: str) -> None:
    frame: FrameType | None = sys._getframe(2)
    while frame is not None and frame.f_globals.get("__name__", "") in _PASS_THROUGH:
        frame = frame.f_back
    if frame is None:
        return
    module = str(frame.f_globals.get("__name__", ""))
    if module == "preloop" or module.startswith("preloop."):
        _READS.add((key, module))


_Environ: Any = type(os.environ)


class _TracingEnviron(_Environ):  # type: ignore[misc]
    """``os.environ`` that remembers which keys ``preloop`` code looked up."""

    def __getitem__(self, key: str) -> str:
        _note(key)
        return str(super().__getitem__(key))

    def __contains__(self, key: object) -> bool:
        if isinstance(key, str):
            _note(key)
        return bool(super().__contains__(key))


def main() -> None:
    original = os.environ
    # Replacing the mapping, not clearing it, is the point: every later
    # lookup goes through the tracing subclass with the same contents.
    os.environ = _TracingEnviron(  # type: ignore[assignment]  # noqa: B003
        original._data,  # type: ignore[attr-defined]
        original.encodekey,  # type: ignore[attr-defined]
        original.decodekey,  # type: ignore[attr-defined]
        original.encodevalue,  # type: ignore[attr-defined]
        original.decodevalue,  # type: ignore[attr-defined]
    )
    from unittest.mock import AsyncMock, patch

    from fastapi.testclient import TestClient

    import preloop.server  # noqa: F401 - the process entry point reads HOST/PORT
    from preloop.api.app import create_app

    app = create_app()
    with (
        patch("preloop.api.app.connect_nats", AsyncMock()),
        patch("preloop.api.app.close_nats", AsyncMock()),
    ):
        try:
            with TestClient(app, raise_server_exceptions=False) as client:
                for path in ("/api/v1/ping", "/api/v1/health", "/api/v1/version"):
                    client.get(path)
        except Exception as exc:  # noqa: BLE001 - startup against no database
            print(f"startup stopped early: {type(exc).__name__}", file=sys.stderr)
    modules = sorted(
        name for name in sys.modules if name == "preloop" or name.startswith("preloop.")
    )
    sys.stdout.write(
        "\n"
        + json.dumps({"modules": modules, "reads": sorted(_READS)}, sort_keys=True)
        + "\n"
    )


if __name__ == "__main__":
    main()
