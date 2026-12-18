"""The gateway settings inventory: every environment variable it can read.

T2.2's exit is a config diff between the Rust gateway and the Python
settings inventory, and before this module there was no inventory to diff
against. It is assembled from four sources, because no single one is
complete:

1. **Literal reads in loaded code.** The modules a dedicated gateway process
   holds after startup (``inventory_child.py``), widened by the lazy imports
   of its hot-path modules (:func:`gateway_modules`), are parsed for
   ``os.getenv("NAME")``, ``os.environ.get/pop/setdefault("NAME")``,
   ``os.environ["NAME"]``, ``"NAME" in os.environ``, and calls to the small
   ``_env_int``-style helpers that wrap them.
2. **A runtime trace.** The same child records every lookup ``preloop`` code
   makes while the app starts and answers its probes, which catches names
   held in constants or passed through helpers the parser cannot follow.
3. **Pydantic's implicit reads.** ``Settings`` is a ``BaseSettings``: any
   field ``from_env`` does not pass explicitly is filled from the variable of
   the same name (case-insensitive) or from a ``.env`` file in the working
   directory. Half the fields, including gateway switches such as
   ``CODEX_UPSTREAM_WEBSOCKET``, are read that way.
4. **Acknowledged dynamic reads.** A read whose name is computed (an
   f-string, a constant, a loop over names) is reported by its enclosing
   function and must be acknowledged in ``not_gateway.toml`` together with the
   names it can resolve to.

``test_settings_inventory.py`` requires every name to be claimed by a config
fixture or excluded with a reason, so a new variable on the gateway path
fails CI until someone decides what it means for the port.
"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[2]

#: Modules on the request path whose function-level imports run per request.
#: ``create_app`` does not load those, so their targets (and what the targets
#: import at module level) are added to the scanned set. Lazy imports from
#: anywhere else are not followed: ``preloop.api.app`` alone lazily imports
#: most of the control plane behind role checks.
HOT_PATH_MODULE_RE = re.compile(
    r"preloop\.(?:"
    r"services\.(?:"
    r".*gateway.*|model_.*|openai_.*|anthropic_.*|gemini_.*|codex_.*"
    r"|runtime_session.*|litellm.*|hosted_.*|budget.*|deepseek.*|qwen.*"
    r"|bedrock.*|azure_.*|runner_model.*|responses_.*|session_title.*"
    r"|upstream_.*"
    r")"
    r"|api\.endpoints\.(?:openai_gateway|anthropic_gateway|gemini_gateway"
    r"|health|version)"
    r")$"
)

_ENV_NAME_RE = re.compile(r"[A-Z][A-Z0-9_]+")


@dataclass
class Inventory:
    """Everything the gateway can read from its environment.

    Attributes:
        names: Variable name to the sources that read it (a module, or
            ``Settings`` for pydantic's implicit reads).
        dynamic: Enclosing ``module:function`` of each read whose name the
            parser cannot see, to the source lines it covers.
        modules: The scanned module set.
    """

    names: dict[str, set[str]] = field(default_factory=dict)
    dynamic: dict[str, list[int]] = field(default_factory=dict)
    modules: list[str] = field(default_factory=list)

    def add(self, name: str, source: str) -> None:
        self.names.setdefault(name, set()).add(source)


def _module_path(module: str) -> Path | None:
    candidate = BACKEND_ROOT / (module.replace(".", "/") + ".py")
    if candidate.exists():
        return candidate
    candidate = BACKEND_ROOT / module.replace(".", "/") / "__init__.py"
    return candidate if candidate.exists() else None


def _clean_env() -> dict[str, str]:
    """The child's environment: enough to run Python, nothing to configure."""
    env = {key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ}
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    # The child only builds and starts the app; it never needs a reachable
    # database, and a fixed address keeps the trace independent of one.
    env["DATABASE_URL"] = "postgresql+psycopg://golden:golden@127.0.0.1:9/golden"
    env["PRELOOP_SERVICE_ROLE"] = "gateway"
    return env


@lru_cache(maxsize=1)
def run_child() -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]]:
    """Run ``inventory_child`` and return its loaded modules and traced reads."""
    with tempfile.TemporaryDirectory() as workdir:
        completed = subprocess.run(
            [sys.executable, "-m", "tests.gateway_config.inventory_child"],
            cwd=workdir,
            env=_clean_env(),
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
    try:
        payload = json.loads(completed.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError) as exc:
        raise AssertionError(
            f"inventory child produced no JSON\nstderr:\n{completed.stderr[-4000:]}"
        ) from exc
    reads = tuple((str(name), str(module)) for name, module in payload["reads"])
    return tuple(payload["modules"]), reads


def _imports(module: str, *, lazy: bool) -> list[str]:
    """Return the ``preloop`` modules ``module`` imports.

    ``lazy`` includes imports inside functions; otherwise only module-level
    statements count, which is what importing the module executes.
    """
    path = _module_path(module)
    if path is None:
        return []
    package = module if path.name == "__init__.py" else module.rpartition(".")[0]
    tree = ast.parse(path.read_text(encoding="utf-8"))
    nodes = list(ast.walk(tree)) if lazy else list(tree.body)
    found: list[str] = []
    for node in nodes:
        targets: list[str] = []
        if isinstance(node, ast.Import):
            targets = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parts = package.split(".")
                parts = parts[: len(parts) - (node.level - 1)]
                base = ".".join(parts + ([base] if base else []))
            targets = [base] + [f"{base}.{alias.name}" for alias in node.names]
        found.extend(
            target
            for target in targets
            if target.startswith("preloop") and _module_path(target)
        )
    return found


def gateway_modules(loaded: tuple[str, ...]) -> list[str]:
    """Widen the loaded set by what the hot path imports per request."""
    seen = set(loaded)
    pending: list[str] = []
    for module in loaded:
        if HOT_PATH_MODULE_RE.match(module):
            pending.extend(_imports(module, lazy=True))
    while pending:
        module = pending.pop()
        if module in seen:
            continue
        seen.add(module)
        pending.extend(_imports(module, lazy=bool(HOT_PATH_MODULE_RE.match(module))))
        parts = module.split(".")
        pending.extend(
            ".".join(parts[:index])
            for index in range(1, len(parts))
            if ".".join(parts[:index]) not in seen
        )
    return sorted(module for module in seen if _module_path(module))


def _is_os_environ(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "environ"
        and isinstance(node.value, ast.Name)
        and node.value.id == "os"
    )


def _env_key_of(node: ast.AST) -> tuple[bool, ast.AST | None]:
    """Return whether ``node`` reads the environment, and the key expression."""
    if isinstance(node, ast.Call):
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "getenv"
            and isinstance(func.value, ast.Name)
            and func.value.id == "os"
        ) or (
            isinstance(func, ast.Attribute)
            and func.attr in ("get", "pop", "setdefault")
            and _is_os_environ(func.value)
        ):
            return True, node.args[0] if node.args else None
    elif isinstance(node, ast.Subscript) and _is_os_environ(node.value):
        return True, node.slice
    elif isinstance(node, ast.Compare) and any(
        _is_os_environ(comparator) for comparator in node.comparators
    ):
        return True, node.left
    return False, None


def _literal(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _scan_module(module: str, inventory: Inventory, helpers: set[str]) -> None:
    """Add one module's literal reads and dynamic read sites to ``inventory``.

    ``helpers`` names functions that read a variable named by their first
    argument; a call to one with a literal name counts as a read.
    """
    path = _module_path(module)
    if path is None:
        return
    tree = ast.parse(path.read_text(encoding="utf-8"))

    def visit(node: ast.AST, scope: list[str]) -> None:
        for child in ast.iter_child_nodes(node):
            inner = scope
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                inner = [*scope, child.name]
            reads, key = _env_key_of(child)
            if reads:
                name = _literal(key)
                if name is not None:
                    inventory.add(name, module)
                else:
                    site = f"{module}:{'.'.join(scope) or '<module>'}"
                    inventory.dynamic.setdefault(site, []).append(
                        getattr(child, "lineno", 0)
                    )
            elif isinstance(child, ast.Call) and child.args:
                func = child.func
                callee = (
                    func.id
                    if isinstance(func, ast.Name)
                    else func.attr
                    if isinstance(func, ast.Attribute)
                    else None
                )
                name = _literal(child.args[0])
                if (
                    callee in helpers
                    and name is not None
                    and _ENV_NAME_RE.fullmatch(name)
                ):
                    inventory.add(name, module)
            visit(child, inner)

    visit(tree, [])


def _helper_names(inventory: Inventory) -> set[str]:
    """Functions that read a variable named by an argument.

    They are exactly the innermost functions of the dynamic read sites whose
    key is a parameter: ``_env_int(name, default)`` and its siblings.
    """
    helpers: set[str] = set()
    for site in inventory.dynamic:
        qualname = site.partition(":")[2]
        innermost = qualname.rpartition(".")[2]
        if innermost != "<module>":
            helpers.add(innermost)
    return helpers


def pydantic_implicit_names() -> set[str]:
    """``Settings`` fields that ``from_env`` leaves for pydantic to read.

    ``from_env`` builds ``cls(...)`` with explicit keywords; every other
    field is populated by ``BaseSettings`` from the variable named after it.
    """
    source = (BACKEND_ROOT / "preloop" / "config.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    settings = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "Settings"
    )
    fields = [
        node.target.id
        for node in settings.body
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
    ]
    from_env = next(
        node
        for node in settings.body
        if isinstance(node, ast.FunctionDef) and node.name == "from_env"
    )
    explicit: set[str] = set()
    for node in ast.walk(from_env):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "cls"
        ):
            explicit |= {keyword.arg for keyword in node.keywords if keyword.arg}
    return {name.upper() for name in fields if name not in explicit}


@lru_cache(maxsize=1)
def build_inventory() -> Inventory:
    """Assemble the inventory from the four sources in the module docstring."""
    loaded, reads = run_child()
    inventory = Inventory(modules=gateway_modules(loaded))
    first_pass = Inventory()
    for module in inventory.modules:
        _scan_module(module, first_pass, helpers=set())
    helpers = _helper_names(first_pass)
    for module in inventory.modules:
        _scan_module(module, inventory, helpers=helpers)
    for name, module in reads:
        inventory.add(name, module)
    for name in pydantic_implicit_names():
        inventory.add(name, "preloop.config:Settings")
    return inventory
