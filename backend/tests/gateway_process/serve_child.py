"""Run ``python -m preloop.server`` as production does, with NATS stubbed.

The recorder starts this module instead of ``preloop.server``. Nothing else
changes: the arguments reach ``preloop.server``'s own parser, and logging,
uvicorn, signal handling and the exit status are the real ones.
``site/sitecustomize.py`` installs the same stub in uvicorn's reload worker.
"""

from __future__ import annotations

import runpy
import sys

from tests.gateway_process.nats_stub import install

if __name__ == "__main__":
    install()
    sys.argv[0] = "server.py"
    runpy.run_module("preloop.server", run_name="__main__", alter_sys=True)
