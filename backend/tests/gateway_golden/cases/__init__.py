"""Every recorded golden case, grouped by the slice that recorded it.

Each entry claims a ``gf.*`` id reserved by the T0.2 matrix and names the
matrix rows it proves, so ``test_corpus_coverage`` can hold the corpus and
the inventory to each other.
"""

from __future__ import annotations

from ..recorder import FixtureCase
from .accounting import ACCOUNTING_CASES
from .adapters import ADAPTER_CASES
from .anthropic import ANTHROPIC_CASES
from .codex import CODEX_CASES
from .embeddings import EMBEDDING_CASES
from .errors_streams import ERRORS_STREAMS_CASES
from .flags import FLAG_CASES
from .gemini import GEMINI_CASES
from .governance import GOVERNANCE_CASES
from .models_auth import MODELS_AUTH_CASES
from .notes_tools import NOTES_TOOLS_CASES
from .openai import OPENAI_CASES
from .plugins import PLUGIN_CASES
from .probes import PROBE_CASES
from .responses import RESPONSES_CASES
from .runner import RUNNER_CASES
from .side_effects import SIDE_EFFECTS_CASES

CASES: list[FixtureCase] = [
    *OPENAI_CASES,
    *MODELS_AUTH_CASES,
    *ANTHROPIC_CASES,
    *RESPONSES_CASES,
    *ADAPTER_CASES,
    *GEMINI_CASES,
    *EMBEDDING_CASES,
    *GOVERNANCE_CASES,
    *ACCOUNTING_CASES,
    *ERRORS_STREAMS_CASES,
    *SIDE_EFFECTS_CASES,
    *PLUGIN_CASES,
    *CODEX_CASES,
    *NOTES_TOOLS_CASES,
    *RUNNER_CASES,
    *FLAG_CASES,
    *PROBE_CASES,
]

CASES_BY_ID = {case.id: case for case in CASES}

assert len(CASES_BY_ID) == len(CASES), "duplicate golden case id"
