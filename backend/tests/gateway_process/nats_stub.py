"""A NATS stub for the recorded gateway process.

The gateway's startup otherwise blocks retrying a NATS server the recording
has no use for (``gateway_config/drain.py`` stubs it the same way). The stub
is installed when ``preloop.sync.services.event_bus`` is first imported, not
by importing it here, so modules load in the order the real entry point
loads them and log what they log.
"""

from __future__ import annotations

import importlib.abc
import importlib.machinery
import sys
from types import ModuleType
from typing import Any

_EVENT_BUS = "preloop.sync.services.event_bus"


async def _no_nats() -> None:
    """Stand-in for ``connect_nats`` and ``close_nats``."""


class _StubNats(importlib.abc.MetaPathFinder):
    """Replace the NATS lifecycle hooks once the event bus module loads."""

    def find_spec(
        self, fullname: str, path: Any, target: ModuleType | None = None
    ) -> importlib.machinery.ModuleSpec | None:
        if fullname != _EVENT_BUS:
            return None
        spec = importlib.machinery.PathFinder.find_spec(fullname, path)
        if spec is None or spec.loader is None:
            return spec
        loader = spec.loader
        exec_module = loader.exec_module

        def patched(module: ModuleType) -> None:
            exec_module(module)
            module.connect_nats = _no_nats  # type: ignore[attr-defined]
            module.close_nats = _no_nats  # type: ignore[attr-defined]

        loader.exec_module = patched  # type: ignore[method-assign]
        return spec


def install() -> None:
    """Put the stub first on ``sys.meta_path``, once per interpreter."""
    if not any(isinstance(finder, _StubNats) for finder in sys.meta_path):
        sys.meta_path.insert(0, _StubNats())
