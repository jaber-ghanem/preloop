"""Evaluate gateway configuration readers inside a clean child interpreter.

The parent (``recorder.py``) starts this module with ``python -m`` and an
environment reduced to ``PATH`` and ``HOME``, from a temporary working
directory, so neither the developer's shell nor a ``.env`` file next to the
repository can leak into a recording. It reads one JSON request on stdin and
prints one JSON answer as the last line of stdout.

Each reader is evaluated once per case. Before every evaluation the process
environment is replaced wholesale by the base pair plus the case's variables,
so a case observes exactly what it declares. A reader is one of:

``settings:<dotted.attr>``
    ``Settings.from_env()`` and an attribute path into the result. This is the
    object every role builds at import time.
``call:<module>:<qualname>``
    A zero-argument callable; an ``lru_cache`` is cleared first.
``const:<module>:<NAME>``
    A module constant computed at import: the module is reloaded under the
    case environment, then the attribute is read.
``probe:<name>``
    One of the named probes below, for contracts that are not a single value
    (the CORS and middleware stack ``create_app`` builds, the Anthropic OAuth
    environment swap).
"""

from __future__ import annotations

import enum
import importlib
import ipaddress
import json
import logging
import os
import subprocess
import sys
import warnings
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import PurePath
from typing import Any

#: Variables every evaluation keeps. ``PATH`` lets a reader that shells out
#: still find binaries; ``HOME`` keeps libraries that expand ``~`` quiet.
_BASE_KEYS = ("PATH", "HOME")

#: Where every evaluation points the database unless a case says otherwise.
#: Engines are created lazily and no reader opens a connection, so the
#: address only has to parse.
_PROBE_DATABASE_URL = "postgresql+psycopg://golden:golden@127.0.0.1:9/golden"

#: The variables every evaluation starts from besides :data:`_BASE_KEYS`.
#: Without them each ``Settings.from_env()`` logs the unset-database and
#: placeholder-key warnings, which would bury the warning a case is about.
#: A case that records those defaults removes them with a ``null`` value.
_CASE_DEFAULTS = {
    "DATABASE_URL": _PROBE_DATABASE_URL,
    "SECRET_KEY": "config-corpus-signing-key-0123456789abcdef",
}

#: The case key whose value becomes the ``.env`` file in the working
#: directory, which ``Settings`` reads for the fields pydantic fills. No
#: variable can have this name, so it never reaches the environment.
DOTENV_KEY = "<.env>"


def _jsonable(value: Any) -> Any:
    """Return ``value`` as plain JSON data, sorted where order is not meaning."""
    from pydantic import BaseModel, SecretStr

    if isinstance(value, SecretStr):
        return "<secret:set>" if value.get_secret_value() else "<secret:empty>"
    if isinstance(value, BaseModel):
        return _jsonable(value.model_dump())
    if isinstance(value, enum.Enum):
        return _jsonable(value.value)
    if isinstance(
        value,
        (
            PurePath,
            ipaddress.IPv4Network,
            ipaddress.IPv6Network,
            ipaddress.IPv4Address,
            ipaddress.IPv6Address,
        ),
    ):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in sorted(value.items())}
    if isinstance(value, (set, frozenset)):
        return sorted(_jsonable(item) for item in value)
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if hasattr(value, "__dict__") and type(value).__module__.startswith("preloop"):
        return {
            key: _jsonable(item)
            for key, item in sorted(vars(value).items())
            if not key.startswith("_")
        }
    return repr(value)


class _Capture(logging.Handler):
    """Collect the warning-level messages a reader logs while it runs.

    The ``preloop`` logger does not propagate (``preloop/logging.py``), so the
    handler is attached to it and to the root logger; a record reaching both
    is kept once. Modules that log through loguru (the database session
    helpers) reach :meth:`loguru_sink` instead, in the same list, so the
    order of the two kinds is kept.
    """

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.messages: list[str] = []
        # The records themselves, not their ids: a freed record's id can be
        # reused by the next one, which would then be dropped as a duplicate.
        self._records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        if not record.name.startswith("preloop") or any(
            seen is record for seen in self._records
        ):
            return
        self._records.append(record)
        self.messages.append(record.getMessage())

    def loguru_sink(self, message: Any) -> None:
        self.messages.append(message.record["message"])


@contextmanager
def _case_environment(
    base: Mapping[str, str], env: Mapping[str, str | None]
) -> Iterator[None]:
    """Replace the process environment for the duration of one evaluation.

    A ``None`` value removes a variable, which is how a case asks for one of
    :data:`_CASE_DEFAULTS` to be absent.
    """
    saved = dict(os.environ)
    os.environ.clear()
    os.environ.update(base)
    os.environ.update(_CASE_DEFAULTS)
    dotenv = env.get(DOTENV_KEY)
    if dotenv is not None:
        with open(".env", "w", encoding="utf-8", newline="") as handle:
            handle.write(dotenv)
    for key, value in env.items():
        if key == DOTENV_KEY:
            continue
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)
        if dotenv is not None:
            os.remove(".env")


def _resolve(module_name: str, qualname: str) -> Any:
    target: Any = importlib.import_module(module_name)
    for part in qualname.split("."):
        target = getattr(target, part)
    return target


def _read_settings(path: str) -> Any:
    from preloop.config import Settings

    value: Any = Settings.from_env()
    for part in path.split("."):
        value = getattr(value, part)
    return value


def _read_call(spec: str, args: list[Any]) -> Any:
    module_name, _, qualname = spec.partition(":")
    target = _resolve(module_name, qualname)
    cache_clear = getattr(target, "cache_clear", None)
    if callable(cache_clear):
        cache_clear()
    return target(*args)


def _read_const(spec: str) -> Any:
    module_name, _, name = spec.partition(":")
    module = importlib.reload(importlib.import_module(module_name))
    return getattr(module, name)


def _probe_app_middleware() -> Any:
    """Return the middleware stack ``create_app`` builds, outermost last.

    CORS options are kept because ``DEV_MODE`` and ``ALLOW_ALL_ORIGINS`` decide
    them; the other entries record presence and order only.
    """
    from preloop.api.app import create_app

    app = create_app()
    stack: list[dict[str, Any]] = []
    for middleware in app.user_middleware:
        cls = middleware.cls
        name = getattr(cls, "__name__", repr(cls))
        entry: dict[str, Any] = {"class": name}
        if name == "CORSMiddleware":
            entry["options"] = _jsonable(dict(middleware.kwargs))
        if name == "HSTSMiddleware":
            settings = middleware.kwargs.get("settings")
            if settings is not None:
                entry["options"] = _jsonable(settings)
        stack.append(entry)
    return stack


def _probe_anthropic_oauth_environment() -> Any:
    """Return what the LiteLLM client sees inside and after the OAuth swap."""
    from preloop.services.openai_gateway import _anthropic_oauth_environment

    def snapshot() -> dict[str, str | None]:
        return {
            "ANTHROPIC_API_KEY": _mask(os.environ.get("ANTHROPIC_API_KEY")),
            "ANTHROPIC_AUTH_TOKEN": _mask(os.environ.get("ANTHROPIC_AUTH_TOKEN")),
        }

    with _anthropic_oauth_environment("oauth-token-placeholder"):
        inside = snapshot()
    return {"inside": inside, "after": snapshot()}


def _mask(value: str | None) -> str | None:
    """Name which synthetic value a variable holds without copying it."""
    if value is None:
        return None
    if value == "oauth-token-placeholder":
        return "<oauth-token>"
    return "<ambient-value>"


def _pool_facts(engine: Any) -> dict[str, Any]:
    pool = engine.pool
    return {
        "pool": type(pool).__name__,
        "size": pool.size(),
        "max_overflow": pool._max_overflow,
        "timeout": pool.timeout(),
        "recycle": pool._recycle,
        "pre_ping": pool._pre_ping,
    }


def _probe_side_engines() -> Any:
    """Build the health and auth engines and report how their pools are sized.

    Neither getter connects, so a fresh copy of the session module is enough;
    the request engines are recorded through ``_request_pool_kwargs`` instead,
    because ``get_engine`` opens a connection to check pgvector.
    """
    session = importlib.reload(importlib.import_module("preloop.models.db.session"))
    health = session.get_health_engine()
    auth = session.get_auth_session_factory().kw["bind"]
    return {"health": _pool_facts(health), "auth": _pool_facts(auth)}


def _probe_vault_settings() -> Any:
    """The vault-compatible backend settings with the token reduced to set/unset."""
    vault = _read_settings("vault_kv_v2").model_dump()
    vault["token"] = "<set>" if vault.get("token") else "<empty>"
    return vault


def _probe_pool_hold_diagnostics() -> Any:
    """Whether checkout hold tracking is installed, and how deep it records."""
    from sqlalchemy import create_engine

    from preloop.models.db import pool_diagnostics

    engine = create_engine(_PROBE_DATABASE_URL)
    pool_diagnostics.install_pool_hold_diagnostics(engine)
    installed = getattr(engine, pool_diagnostics._ATTRIBUTE, None)
    return {
        "installed": installed is not None,
        "frame_limit": getattr(installed, "_frame_limit", None),
    }


def _probe_client_identity_env() -> Any:
    """The LiteLLM identity variables after the gateway fills its defaults."""
    from preloop.services import litellm_routing
    from preloop.services.upstream_identity import preloop_user_agent

    litellm_routing.ensure_preloop_client_identity.cache_clear()
    litellm_routing.ensure_preloop_client_identity()
    agent = os.environ.get("LITELLM_USER_AGENT")
    return {
        "LITELLM_USER_AGENT": (
            "<preloop-user-agent>" if agent == preloop_user_agent() else agent
        ),
        "OR_SITE_URL": os.environ.get("OR_SITE_URL"),
        "OR_APP_NAME": os.environ.get("OR_APP_NAME"),
    }


def _probe_logging_config() -> Any:
    """Configure logging the way ``start_server`` does, in a fresh process.

    ``LOG_LEVEL`` and ``ROOT_LOG_LEVEL`` are read when ``preloop.logging`` is
    imported, and ``dictConfig`` rejects a level it does not know, which ends
    the server with a traceback. A subprocess keeps that configuration out of
    the recorder. The result is the numeric level of the ``preloop`` logger
    and of the root logger; a rejected level is the ``ValueError``.
    """
    script = (
        "import json, logging, preloop.logging as l\n"
        "l.configure_logging()\n"
        "print(json.dumps({'preloop': logging.getLogger('preloop').level,"
        " 'root': logging.getLogger().level}))\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "PYTHONPATH": str(PurePath(__file__).parents[2])},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if completed.returncode != 0:
        last = completed.stderr.strip().splitlines()[-1]
        raise ValueError(last)
    return json.loads(completed.stdout.strip().splitlines()[-1])


def _probe_local_cost_map_env() -> Any:
    """``LITELLM_LOCAL_MODEL_COST_MAP`` after the gateway pins its default."""
    from preloop.services.litellm_cost_map import pin_local_litellm_cost_map

    pin_local_litellm_cost_map()
    return os.environ.get("LITELLM_LOCAL_MODEL_COST_MAP")


_PROBES: dict[str, Callable[[], Any]] = {
    "app_middleware": _probe_app_middleware,
    "anthropic_oauth_environment": _probe_anthropic_oauth_environment,
    "side_engines": _probe_side_engines,
    "vault_settings": _probe_vault_settings,
    "pool_hold_diagnostics": _probe_pool_hold_diagnostics,
    "client_identity_env": _probe_client_identity_env,
    "local_cost_map_env": _probe_local_cost_map_env,
    "logging_config": _probe_logging_config,
}


def _refresh_settings(base: Mapping[str, str]) -> None:
    """Rebuild the process-wide ``preloop.config.settings`` in place.

    Runtime readers consult the ``settings`` object built at import, which a
    real process builds once from its environment. Rebuilding it under each
    case gives the reader the object that process would have had. Modules
    hold the object itself (``from preloop.config import settings``), so it
    is updated in place rather than replaced. When the case environment does
    not even parse, the reader is evaluated against the defaults, so its own
    handling of the value is still what gets recorded; the parse failure
    itself belongs to the ``settings:`` reader for that variable.
    """
    from preloop import config

    try:
        fresh = config.Settings.from_env()
    except Exception:  # noqa: BLE001 - recorded by the settings reader instead
        with _case_environment(base, {}):
            fresh = config.Settings.from_env()
    config.settings.__dict__.update(fresh.__dict__)


def _evaluate(reader: str, args: list[Any]) -> Any:
    kind, _, spec = reader.partition(":")
    if kind == "settings":
        return _read_settings(spec)
    if kind == "call":
        return _read_call(spec, args)
    if kind == "const":
        return _read_const(spec)
    if kind == "probe":
        return _PROBES[spec]()
    raise ValueError(f"unknown reader kind {kind!r}")


def _run_case(
    reader: str,
    args: list[Any],
    base: Mapping[str, str],
    env: Mapping[str, str | None],
    *,
    redact: bool = False,
) -> dict[str, Any]:
    """Evaluate one reader under one environment and describe the outcome."""
    from loguru import logger as loguru_logger

    capture = _Capture()
    loggers = (logging.getLogger(), logging.getLogger("preloop"))
    for logger in loggers:
        logger.addHandler(capture)
    sink = loguru_logger.add(
        capture.loguru_sink,
        level="WARNING",
        format="{message}",
        filter=lambda record: str(record["name"]).startswith("preloop"),
    )
    outcome: dict[str, Any] = {}
    try:
        with _case_environment(base, env), warnings.catch_warnings(record=True):
            warnings.simplefilter("always")
            try:
                if not reader.startswith("settings:"):
                    _refresh_settings(base)
                result = _jsonable(_evaluate(reader, args))
                if redact:
                    result = (
                        "<set>" if result and result != "<secret:empty>" else "<empty>"
                    )
                outcome["result"] = result
            except Exception as exc:  # noqa: BLE001 - the error class is the contract
                outcome["error"] = type(exc).__name__
    finally:
        for logger in loggers:
            logger.removeHandler(capture)
        loguru_logger.remove(sink)
    if capture.messages:
        outcome["warnings"] = capture.messages
    return outcome


def _settings(request: Mapping[str, Any], base: Mapping[str, str]) -> Any:
    entries: list[dict[str, Any]] = []
    for entry in request["entries"]:
        common = entry.get("env", {})
        cases = [
            {
                "env": dict(case_env),
                **_run_case(
                    entry["reader"],
                    list(entry.get("args", [])),
                    base,
                    {**common, **case_env},
                    redact=bool(entry.get("redact")),
                ),
            }
            for case_env in entry["cases"]
        ]
        entries.append({"cases": cases})
    return entries


def _role(request: Mapping[str, Any], base: Mapping[str, str]) -> Any:
    """Return the route table and lifecycle predicates of one service role."""
    role = request["role"]
    env: dict[str, str | None] = {"PRELOOP_SERVICE_ROLE": role}
    with _case_environment(base, env):
        from fastapi.routing import iter_route_contexts

        from preloop.api.app import create_app
        from preloop.services import service_roles

        app = create_app()
        routes = sorted(
            {
                (",".join(sorted(context.methods or {"WEBSOCKET"})), context.path)
                for context in iter_route_contexts(app.routes)
            },
            key=lambda item: (item[1], item[0]),
        )
        predicates = {
            name: getattr(service_roles, name)(role)
            for name in (
                "serves_api_traffic",
                "serves_gateway_traffic",
                "is_dedicated_gateway",
                "background_passes_allowed",
            )
        }
        middleware = [
            getattr(item.cls, "__name__", repr(item.cls))
            for item in app.user_middleware
        ]
    return {
        "routes": [{"methods": methods, "path": path} for methods, path in routes],
        "predicates": predicates,
        "middleware": middleware,
    }


def main() -> None:
    request = json.loads(sys.stdin.read())
    base = {key: os.environ[key] for key in _BASE_KEYS if key in os.environ}
    # Import the settings module once before any case: its module-level
    # ``Settings.from_env()`` would otherwise log into the first case only.
    with _case_environment(base, {}):
        importlib.import_module("preloop.config")
    handlers: dict[str, Callable[[Mapping[str, Any], Mapping[str, str]], Any]] = {
        "settings": _settings,
        "role": _role,
    }
    answer = handlers[request["op"]](request, base)
    sys.stdout.write("\n" + json.dumps(answer, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
