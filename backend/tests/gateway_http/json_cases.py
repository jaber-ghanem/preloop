"""Embedded-JSON error bodies whose reading depends on Python's ``json`` module.

Python's decoder accepts ``NaN``, ``Infinity`` and numbers that overflow a
float, keeps integers of any size, nests far deeper than a limit of 128, and
rejects a few things other decoders accept. What the gateway shows a client
(the provider's message, the ``requested_providers`` hint) depends on whether
the body parsed and on how its numbers and strings print, so these texts are
recorded from Python and replayed in Rust.
"""

from __future__ import annotations

import json


def _blob(message: str, **extra: object) -> str:
    return json.dumps({"error": {"message": message, **extra}})


def _providers(items_json: str) -> str:
    """A litellm-style body whose ``requested_providers`` is written verbatim."""
    return (
        'OpenrouterException - {"error": {"message": "Provider returned error", '
        '"metadata": {"requested_providers": ' + items_json + "}}}"
    )


_M = '{"error": {"message": "m"}'

PARSING: list[str] = [
    _M + ', "n": 1e400}',
    _M + ', "n": -1e400}',
    _M + ', "n": NaN}',
    _M + ', "n": Infinity, "k": -Infinity}',
    _M + ', "n": 1E5, "k": 1.5e-3, "z": -0, "y": 0.0}',
    _M + ', "n": 123456789012345678901234567890}',
    _M + ', "n": 01}',
    _M + ', "n": 1.}',
    _M + ', "n": .5}',
    _M + ', "n": +1}',
    _M + ', "n": 1e}',
    _M + ', "n": nan}',
    _M + ', "n": "\\ud800"}',
    _M + ', "n": "\\ud800\\ud83d\\ude00"}',
    _M + ', "n": "\\ud83d\\ude00"}',
    _M + ', "n": "a\tb"}',
    _M + ', "n": "\\x41"}',
    _M + ', "n": "\\u00G1"}',
    _M + ', "n": "\\/"}',
    _M + ",}",
    _M + ' "x": 1}',
    _M + "} trailing text",
    '{\u00a0"error": {"message": "m"}}',
    '{\x0b"error": {"message": "m"}}',
    '{\u2028"error": {"message": "m"}}',
    '{"error":\n\t\r {"message": "m"}}',
    '{"error": {"message": "first", "message": "last"}}',
    _M + ', "error": {"message": "again"}}',
    '{"a": ' * 129 + "1" + "}" * 129,
    _M + ', "x": ' + "[" * 300 + "]" * 300 + "}",
    _M + ', "x": ' + "{" * 5 + "}" * 5,
    "\ufeff" + _blob("bom first"),
]

# Items of requested_providers; the hint prints str() of the first three.
PROVIDER_LISTS: list[str] = [
    "[-0, 1e-5, 1e16]",
    "[1E5, 123456789012345678901234, 0.1]",
    "[1.0, -0.0, 100000000000000000.0]",
    "[1e22, 1e-7, 5e-324]",
    "[1.5, 2.25, 1e300]",
    "[0.0001, 0.00001, 123456789.123456789]",
    "[0.1, 0.30000000000000004, 1.7976931348623157e308]",
    "[true, false, null]",
    '[{"a": 1.0}, [1e16, "x"], "s"]',
    "[NaN, Infinity, -Infinity]",
    "[1e400, -1e400, 2]",
    "[{}, [], {\"a\": []}]",
    '["it\'s", "say \\"hi\\"", "both \' and \\""]',
    '[{"k": "\\u00a0"}, ["\\u200b"], {"\\u2028": "\\u007f"}]',
    '[{"k": "\\u0378"}, ["\\ud83d\\ude00"], {"x": "\\ue000"}]',
    '[{"k": "\\u00ad"}, ["\\u0301"], {"x": "\\ufffd"}]',
    '[{"k": "\\u1680"}, ["\\u3000"], {"x": "\\u0085"}]',
    '[{"é": "日本"}, ["\\u00e9"], {"\\u0000": "\\u001f"}]',
    '[{"k": "\\u061c"}, ["\\u2060"], {"x": "\\ufeff"}]',
    '[{"k": "\\u10ff"}, ["\\u0000"], {"x": "\\udbff\\udfff"}]',
    '["\\\\", "\\n", "\\t\\r"]',
]

DETAIL_JSON: list[str] = PARSING + [_providers(items) for items in PROVIDER_LISTS]
