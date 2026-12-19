"""The Rust gateway's list of pydantic-filled settings matches ``Settings``.

Pydantic reads the fields ``Settings.from_env`` does not pass explicitly:
their variable names match in any case and a ``.env`` file can supply them.
The Rust port keeps those names in ``config/implicit.rs`` and reads them the
same way; this test fails when a field moves in or out of ``from_env``.
"""

from __future__ import annotations

import re

from .inventory import BACKEND_ROOT, pydantic_implicit_names

_RUST_LIST = BACKEND_ROOT.parent / "rust/crates/gateway-core/src/config/implicit.rs"


def test_rust_list_matches_from_env() -> None:
    text = _RUST_LIST.read_text(encoding="utf-8")
    body = text.split("PYDANTIC_FIELDS: &[&str] = &[", 1)[1].split("];", 1)[0]
    listed = re.findall(r'"([A-Z0-9_]+)"', body)
    assert listed == sorted(listed), "keep the Rust list sorted"
    assert set(listed) == pydantic_implicit_names()
