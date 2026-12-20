"""Gateway tests that run in process under ``--gateway-via-rust``.

Each entry is a test node id (or a prefix: a module or class) and the reason
the test cannot run over HTTP. A test belongs here only when what it checks
does not exist on the wire, never because the Rust gateway answered
differently: that is a bug to fix.
"""

from __future__ import annotations

from typing import Dict

EXCLUDED: Dict[str, str] = {}
