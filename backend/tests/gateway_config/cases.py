"""The config contract cases: which readers each ``gf.deploy.*`` id records.

Each :class:`ConfigCase` names one fixture id reserved by the T0.2 matrix
(rows ``C1`` to ``C10`` and ``R12``/``B12``) and what proves it:

``readers``
    Real code paths evaluated under a list of environments by
    ``probe_child.py``. The parsed default comes first; the other cases cover
    the spellings the parser accepts, an invalid value, and bounds.
``static``
    Reads made inline in the app factory, its lifespan or ``start_server``,
    which no probe can call on its own. They are recorded as declared
    semantics (``source`` and ``semantics``) so the inventory still accounts
    for them and the Rust port still has them on its list.
``role``
    The route table, middleware stack and role predicates of a service role.
``manifests``
    Allowlisted facts from the Helm chart, the nginx console config and the
    Compose file (``manifests.py``).
``drain``
    The SIGTERM drain recorded against a real uvicorn (``drain.py``).

The variable names a case claims (``env`` of each reader and static entry)
are what ``test_settings_inventory.py`` checks the inventory against.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

EnvCase = Mapping[str, "str | None"]


@dataclass(frozen=True)
class Reader:
    """One code path that turns environment variables into a value.

    Attributes:
        env: Variables this reader consumes; the inventory counts them claimed.
        reader: ``settings:``, ``call:``, ``const:`` or ``probe:`` spec, see
            ``probe_child.py``.
        cases: Environments to evaluate, after the implicit empty one.
        args: Positional arguments for a ``call:`` reader.
        common: Variables set in every case of this reader.
        redact: Record only whether the result is set, never its value.
        note: What the Rust port should take from this reader.
    """

    env: tuple[str, ...]
    reader: str
    cases: tuple[EnvCase, ...] = ()
    args: tuple[Any, ...] = ()
    common: Mapping[str, str | None] = field(default_factory=dict)
    redact: bool = False
    note: str = ""


@dataclass(frozen=True)
class Static:
    """A read the recorder cannot evaluate in isolation.

    Attributes:
        env: Variables read.
        source: ``module:function`` holding the read.
        semantics: How the value is parsed and what it changes.
    """

    env: tuple[str, ...]
    source: str
    semantics: str


@dataclass(frozen=True)
class ConfigCase:
    """One ``gf.deploy.*`` (or drain) fixture and what it records."""

    id: str
    matrix_rows: tuple[str, ...]
    description: str
    readers: tuple[Reader, ...] = ()
    static: tuple[Static, ...] = ()
    role: str | None = None
    manifests: tuple[str, ...] = ()
    drain: str | None = None

    def claimed_names(self) -> set[str]:
        """Return every variable name this case accounts for."""
        names: set[str] = set()
        for reader in self.readers:
            names.update(reader.env)
        for entry in self.static:
            names.update(entry.env)
        return names


def bool_cases(name: str) -> tuple[EnvCase, ...]:
    """Every spelling a boolean knob might be given, and one it should reject."""
    return tuple(
        {name: value}
        for value in (
            "true",
            "True",
            "1",
            "yes",
            "t",
            "T",
            "y",
            " true ",
            "TRUE",
            "on",
            "false",
            "0",
            "off",
            "maybe",
            "",
        )
    )


def int_cases(name: str, sample: str) -> tuple[EnvCase, ...]:
    """A valid value, zero, a negative value and a non-number."""
    return tuple(
        {name: value}
        for value in (
            sample,
            "0",
            "-1",
            "many",
            "",
            " 7 ",
            "+5",
            "\x1f7\x1f",
            "\u20037\u2003",
            "5.0",
            "1_000",
            "\uff11\uff12",
            "99999999999999999999",
        )
    )


def float_cases(name: str, sample: str) -> tuple[EnvCase, ...]:
    """A valid value, zero, a negative value and a non-number."""
    return tuple(
        {name: value}
        for value in (
            sample,
            "0",
            "-1",
            "many",
            "",
            " 7 ",
            "1_5",
            "\x1f7\x1f",
            "\uff11",
            "inf",
            "nan",
            "1e3",
        )
    )


def str_cases(name: str, sample: str) -> tuple[EnvCase, ...]:
    """A set value and an empty one."""
    return ({name: sample}, {name: ""})


def setting(
    name: str,
    kind: str,
    sample: str = "",
    *,
    attr: str | None = None,
    note: str = "",
    extra: tuple[str, ...] = (),
) -> Reader:
    """A ``Settings`` field read from the variable ``name``.

    Args:
        name: Variable name.
        kind: ``bool``, ``int``, ``float`` or ``str``; picks the cases.
        sample: The valid value for ``int``, ``float`` and ``str`` cases.
        attr: Attribute path into ``Settings``; defaults to ``name.lower()``,
            which is also the field pydantic reads implicitly.
        note: Port guidance.
        extra: More values to try, for bounds the field enforces.
    """
    cases = {
        "bool": lambda: bool_cases(name),
        "int": lambda: int_cases(name, sample),
        "float": lambda: float_cases(name, sample),
        "str": lambda: str_cases(name, sample),
    }[kind]()
    cases = cases + tuple({name: value} for value in extra)
    return Reader(
        env=(name,),
        reader=f"settings:{attr or name.lower()}",
        cases=cases,
        note=note,
    )


_ROLES = ({"PRELOOP_SERVICE_ROLE": "gateway"}, {"PRELOOP_SERVICE_ROLE": "api"})

#: The case key ``probe_child`` writes to ``.env`` in the working directory
#: (``probe_child.DOTENV_KEY``).
DOTENV = "<.env>"


def source_cases(name: str, value: str, other: str) -> tuple[EnvCase, ...]:
    """Where pydantic finds a field ``from_env`` leaves to it.

    The name matches in any case, and of two spellings the one later in the
    environment wins; a ``.env`` file in the working directory fills the
    field when no variable does, and its keys match in any case too.

    Args:
        name: The variable, upper case.
        value: A valid value.
        other: A different valid value, to tell two sources apart.
    """
    lower = name.lower()
    mixed = name[:1] + name[1:].lower()
    return (
        {lower: value},
        {mixed: value},
        {name: other, lower: value},
        {lower: value, name: other},
        {DOTENV: f"{name}={value}\n"},
        {DOTENV: f"{lower}={value}\n"},
        {name: other, DOTENV: f"{name}={value}\n"},
        {lower: other, DOTENV: f"{name}={value}\n"},
        {DOTENV: f"{name}={other}\n{lower}={value}\n"},
    )


def explicit_source_cases(name: str, value: str) -> tuple[EnvCase, ...]:
    """A field ``from_env`` reads itself: exact name only, never ``.env``."""
    return (
        {name.lower(): value},
        {DOTENV: f"{name}={value}\n"},
    )


#: ``.env`` syntax (python-dotenv 1.2.3, which ``Settings`` uses), each read
#: into ``PRELOOP_URL``. ``KEY= # note`` is left out: python-dotenv 1.2.4
#: reads it as empty where 1.2.3 keeps ``# note``.
DOTENV_SYNTAX: tuple[EnvCase, ...] = tuple(
    {DOTENV: text}
    for text in (
        "export PRELOOP_URL=https://a.example.com\n",
        "export\tPRELOOP_URL=https://a.example.com\n",
        "  PRELOOP_URL  =  https://a.example.com  \n",
        "PRELOOP_URL=https://a.example.com # a note\n",
        "PRELOOP_URL=https://a.example.com#anchor\n",
        "PRELOOP_URL=#novalue\n",
        "PRELOOP_URL='https://a.example.com # kept'\n",
        'PRELOOP_URL="https://a.example.com" # note\n',
        'PRELOOP_URL="a\\tb\\nc\\\\d\\\'e\\"f\\x41"\n',
        "PRELOOP_URL='a\\tb\\'c\\\\d'\n",
        'PRELOOP_URL="line one\nline two"\n',
        "PRELOOP_URL='unterminated\nOTHER=x\n",
        'PRELOOP_URL="bad" trailing\nPRELOOP_URL=https://b.example.com\n',
        "'PRELOOP_URL'=https://a.example.com\n",
        "PRELOOP_URL\n",
        "PRELOOP_URL=\n",
        "PRELOOP_URL=https://a.example.com\r\n",
        "PRELOOP_URL=https://a.example.com\rOTHER=x\r",
        "\ufeffPRELOOP_URL=https://a.example.com\n",
        "# PRELOOP_URL=https://commented.example.com\n\n\n",
        "=nokey\nPRELOOP_URL=https://a.example.com\n",
        "PRELOOP_URL=https://a.example.com\nPRELOOP_URL=https://b.example.com\n",
        "PRELOOP_URL=${HOST_PART}/x\n",
        "HOST_PART=https://d.example.com\nPRELOOP_URL=${HOST_PART}/x\n",
        "PRELOOP_URL=${HOST_PART}/x\nHOST_PART=https://d.example.com\n",
        "PRELOOP_URL=${MISSING:-https://fallback.example.com}\n",
        "PRELOOP_URL=${MISSING:-}x\n",
        "PRELOOP_URL=$HOST_PART/x\n",
        "PRELOOP_URL='${HOST_PART}'\n",
        "PRELOOP_URL=${HOST_PART\n",
        "PRELOOP_URL=${:-d}${A:-b}c}\n",
        "PRELOOP_URL=   \n",
        "PRELOOP_URL=\tv\tw\t\n",
        "PRELOOP_URL=v\u00a0#x\n",
        "PRELOOP_URL=caf\u00e9\n",
    )
)

CASES: tuple[ConfigCase, ...] = (
    ConfigCase(
        id="gf.deploy.role_gateway",
        matrix_rows=("C1",),
        description=(
            "PRELOOP_SERVICE_ROLE=gateway: the routes, middleware and role "
            "predicates a dedicated gateway serves with, and how the role "
            "variable is normalized."
        ),
        role="gateway",
        readers=(
            Reader(
                env=("PRELOOP_SERVICE_ROLE",),
                reader="call:preloop.services.service_roles:current_service_role",
                cases=tuple(
                    {"PRELOOP_SERVICE_ROLE": value}
                    for value in ("gateway", " Gateway ", "api", "all", "", "worker")
                ),
                note=(
                    "Stripped and lower-cased; empty means 'all'. An unknown "
                    "role is returned as given and matches no predicate."
                ),
            ),
        ),
    ),
    ConfigCase(
        id="gf.deploy.role_api_diff",
        matrix_rows=("C1",),
        description=(
            "What separates the gateway role from the API role: the routes "
            "only one of them serves, and the role predicates of api and all."
        ),
        role="api_diff",
    ),
    ConfigCase(
        id="gf.deploy.db_pool",
        matrix_rows=("C2",),
        description=(
            "Database pool sizing: the Settings view, the pool kwargs each "
            "engine is built with per role, the health and auth engines, and "
            "the gateway chart's pool env."
        ),
        readers=(
            Reader(
                env=("DATABASE_URL",),
                reader="settings:database.url",
                cases=(
                    {"DATABASE_URL": None},
                    {"DATABASE_URL": "postgresql+psycopg://app:pw@db.example.com/app"},
                ),
                note="Unset falls back to the local development database.",
            ),
            setting("DATABASE_POOL_SIZE", "int", "8", attr="database.pool_size"),
            setting("DATABASE_MAX_OVERFLOW", "int", "4", attr="database.max_overflow"),
            setting("DATABASE_POOL_TIMEOUT", "int", "2", attr="database.pool_timeout"),
            setting(
                "DATABASE_POOL_RECYCLE", "int", "900", attr="database.pool_recycle"
            ),
            Reader(
                env=(
                    "DATABASE_POOL_SIZE",
                    "DATABASE_MAX_OVERFLOW",
                    "DATABASE_POOL_TIMEOUT",
                    "DATABASE_POOL_RECYCLE",
                ),
                reader="call:preloop.models.db.session:_request_pool_kwargs",
                args=("SYNC",),
                cases=(
                    *_ROLES,
                    {"PRELOOP_SERVICE_ROLE": "gateway", "DATABASE_POOL_SIZE": "5"},
                    {"PRELOOP_SERVICE_ROLE": "api", "DATABASE_POOL_SIZE": "5"},
                    {"PRELOOP_SERVICE_ROLE": "gateway", "DATABASE_POOL_SIZE": "x"},
                    {
                        "PRELOOP_SERVICE_ROLE": "api",
                        "DATABASE_POOL_SIZE": "1_0",
                        "DATABASE_MAX_OVERFLOW": "",
                        "DATABASE_POOL_TIMEOUT": " 3 ",
                        "DATABASE_POOL_RECYCLE": "1e3",
                        "DATABASE_PERMISSION_SYNC_POOL_SIZE": "two",
                    },
                    {"PRELOOP_SERVICE_ROLE": "gateway", "database_pool_size": "3"},
                    {
                        "PRELOOP_SERVICE_ROLE": "gateway",
                        DOTENV: "DATABASE_POOL_SIZE=3\n",
                    },
                    {
                        "PRELOOP_SERVICE_ROLE": "gateway",
                        "DATABASE_MAX_OVERFLOW": "15",
                        "DATABASE_POOL_TIMEOUT": "2",
                    },
                ),
                note=(
                    "The engines read the same variables as Settings but fall "
                    "back to the default on a non-integer instead of failing. "
                    "The API and all roles give up permission-pool slots from "
                    "the general pool; the gateway keeps all of them."
                ),
            ),
            Reader(
                env=("DATABASE_PERMISSION_POOL_TIMEOUT",),
                reader="call:preloop.models.db.session:_permission_pool_kwargs",
                args=("SYNC",),
                cases=(
                    {"DATABASE_PERMISSION_POOL_TIMEOUT": "1"},
                    {"DATABASE_PERMISSION_SYNC_POOL_SIZE": "4"},
                    {
                        "DATABASE_PERMISSION_POOL_TIMEOUT": "soon",
                        "DATABASE_PERMISSION_SYNC_POOL_SIZE": "0",
                        "DATABASE_POOL_SIZE": "\uff18",
                    },
                ),
                note=(
                    "Permission-check pools; DATABASE_PERMISSION_<SYNC|ASYNC>_"
                    "POOL_SIZE sizes each, minimum 1."
                ),
            ),
            Reader(
                env=(
                    "DATABASE_HEALTH_POOL_TIMEOUT",
                    "DATABASE_AUTH_POOL_SIZE",
                    "DATABASE_AUTH_MAX_OVERFLOW",
                    "DATABASE_AUTH_POOL_TIMEOUT",
                ),
                reader="probe:side_engines",
                cases=(
                    {"DATABASE_HEALTH_POOL_TIMEOUT": "1"},
                    {
                        "DATABASE_AUTH_POOL_SIZE": "4",
                        "DATABASE_AUTH_MAX_OVERFLOW": "0",
                        "DATABASE_AUTH_POOL_TIMEOUT": "1",
                    },
                    {"DATABASE_AUTH_POOL_SIZE": "x"},
                    {
                        "DATABASE_POOL_RECYCLE": "soon",
                        "DATABASE_HEALTH_POOL_TIMEOUT": "",
                    },
                ),
                note=(
                    "The health engine is fixed at one connection; the auth "
                    "engine has its own pool so authentication never queues "
                    "behind request work."
                ),
            ),
        ),
        manifests=("helm_db_pool",),
    ),
    ConfigCase(
        id="gf.deploy.nats",
        matrix_rows=("C2",),
        description="The NATS address every non-testing role connects to at startup.",
        readers=(setting("NATS_URL", "str", "nats://nats.example.com:4222"),),
    ),
    ConfigCase(
        id="gf.deploy.crypto_config",
        matrix_rows=("C3",),
        description=(
            "Signing and encryption material: the placeholder-key gate per "
            "ENVIRONMENT, the encryption key, JWT algorithm and lifetimes, and "
            "the optional vault-compatible secret backend."
        ),
        readers=(
            Reader(
                env=("SECRET_KEY", "ENVIRONMENT"),
                reader="settings:security.secret_key",
                redact=True,
                cases=(
                    {"SECRET_KEY": None},
                    {"SECRET_KEY": None, "ENVIRONMENT": "production"},
                    {
                        "SECRET_KEY": "development_secret_key_do_not_use_in_production",
                        "ENVIRONMENT": "production",
                    },
                    {
                        "SECRET_KEY": "development_secret_key_do_not_use_in_production",
                        "ENVIRONMENT": "staging",
                    },
                    {"ENVIRONMENT": "production"},
                    {"SECRET_KEY": None, "ENVIRONMENT": "Production"},
                    {"SECRET_KEY": "Change-This_Secret", "ENVIRONMENT": " PRODUCTION "},
                    {"SECRET_KEY": "Replace_Me", "ENVIRONMENT": "development"},
                    {"SECRET_KEY": "x-changethis-x", "ENVIRONMENT": "production"},
                ),
                note=(
                    "Production refuses to start without a key or with a "
                    "published placeholder; other environments start with a "
                    "CRITICAL banner."
                ),
            ),
            setting("ENVIRONMENT", "str", "production"),
            Reader(
                env=("SECURITY__ENCRYPTION_KEY",),
                reader="settings:security.encryption_key",
                redact=True,
                cases=({"SECURITY__ENCRYPTION_KEY": "c2VjcmV0LWVuY3J5cHRpb24ta2V5"},),
            ),
            setting("JWT_ALGORITHM", "str", "HS512", attr="security.algorithm"),
            setting(
                "ACCESS_TOKEN_EXPIRE_MINUTES",
                "int",
                "60",
                attr="security.token_expire_minutes",
            ),
            Reader(
                env=("ACCESS_TOKEN_EXPIRE_MINUTES",),
                reader="const:preloop.api.auth.jwt:ACCESS_TOKEN_EXPIRE_MINUTES",
                cases=({"ACCESS_TOKEN_EXPIRE_MINUTES": "60"},),
                note="The token minting module reads the variable again at import.",
            ),
            Reader(
                env=("REFRESH_TOKEN_EXPIRE_DAYS",),
                reader="const:preloop.api.auth.jwt:REFRESH_TOKEN_EXPIRE_DAYS",
                cases=({"REFRESH_TOKEN_EXPIRE_DAYS": "3"},),
            ),
            Reader(
                env=("MAX_SESSION_DAYS",),
                reader="const:preloop.api.auth.jwt:MAX_SESSION_DAYS",
                cases=({"MAX_SESSION_DAYS": "14"},),
            ),
            Reader(
                env=(
                    "VAULT_KV_V2_ENABLED",
                    "VAULT_KV_V2_URL",
                    "VAULT_KV_V2_TOKEN",
                    "VAULT_KV_V2_NAMESPACE",
                    "VAULT_KV_V2_MOUNT",
                    "VAULT_KV_V2_PATH_PREFIX",
                    "VAULT_KV_V2_VERIFY_TLS",
                    "VAULT_KV_V2_CA_CERT_PATH",
                    "VAULT_KV_V2_TIMEOUT_SECONDS",
                ),
                reader="probe:vault_settings",
                cases=(
                    {
                        "VAULT_KV_V2_ENABLED": "true",
                        "VAULT_KV_V2_URL": "https://vault.example.com",
                        "VAULT_KV_V2_TOKEN": "vault-token-placeholder",
                        "VAULT_KV_V2_NAMESPACE": "team",
                        "VAULT_KV_V2_MOUNT": "kv",
                        "VAULT_KV_V2_PATH_PREFIX": "preloop",
                        "VAULT_KV_V2_VERIFY_TLS": "false",
                        "VAULT_KV_V2_CA_CERT_PATH": "/etc/ssl/vault-ca.pem",
                        "VAULT_KV_V2_TIMEOUT_SECONDS": "9",
                    },
                    {"VAULT_KV_V2_ENABLED": "1"},
                    {"VAULT_KV_V2_TIMEOUT_SECONDS": "soon"},
                ),
                note="Model credentials may resolve through this backend.",
            ),
        ),
    ),
    ConfigCase(
        id="gf.deploy.upstream_retry",
        matrix_rows=("C4",),
        description=(
            "The upstream adapter and retry budget, and the runner hop's "
            "idle, silent and total deadlines."
        ),
        readers=(
            setting(
                "MODEL_GATEWAY_UPSTREAM_BACKEND",
                "str",
                "litellm",
                note="Only 'litellm' exists; the field is a Literal.",
            ),
            Reader(
                env=("MODEL_GATEWAY_UPSTREAM_BACKEND",),
                reader="settings:model_gateway_upstream_backend",
                cases=({"MODEL_GATEWAY_UPSTREAM_BACKEND": "native"},),
            ),
            setting("MODEL_GATEWAY_UPSTREAM_RETRY_MAX_ATTEMPTS", "int", "5"),
            setting("MODEL_GATEWAY_UPSTREAM_RETRY_BASE_SECONDS", "float", "0.5"),
            setting("MODEL_GATEWAY_UPSTREAM_RETRY_AFTER_CAP_SECONDS", "float", "4"),
            setting(
                "RUNNER_MODEL_IDLE_SECONDS",
                "float",
                "30",
                extra=("10", "29.9", "30", "inf"),
            ),
            setting(
                "RUNNER_MODEL_SILENT_SECONDS",
                "float",
                "120",
                extra=("inf", "-inf", "nan"),
            ),
            setting(
                "RUNNER_MODEL_TOTAL_SECONDS",
                "float",
                "900",
                extra=("inf", "-inf", "nan"),
            ),
        ),
    ),
    ConfigCase(
        id="gf.deploy.capture_index",
        matrix_rows=("C4",),
        description=(
            "Content capture, interaction indexing and its queue, and the "
            "session search and embedding settings the indexer reads."
        ),
        readers=(
            setting("MODEL_GATEWAY_CAPTURE_CONTENT", "bool"),
            setting("MODEL_GATEWAY_AUTO_INDEX_INTERACTIONS", "bool"),
            setting("MODEL_GATEWAY_AUTO_INDEX_FAILED_INTERACTIONS", "bool"),
            setting("MODEL_GATEWAY_MAX_PREVIEW_CHARS", "int", "1024"),
            setting("GATEWAY_USAGE_INDEX_QUEUE_ENABLED", "bool"),
            setting("GATEWAY_USAGE_INDEX_QUEUE_MAX_PENDING", "int", "64"),
            setting("SESSION_SEARCH_INDEX_ENABLED", "bool"),
            setting("SESSION_SEARCH_BACKFILL_ENABLED", "bool"),
            setting(
                "SESSION_SEARCH_BACKFILL_INTERVAL_SECONDS",
                "int",
                "600",
                extra=("30", "59", "60", "61"),
            ),
            setting("SESSION_SEARCH_BACKFILL_MAX_ROWS_PER_PASS", "int", "100"),
            setting("SESSION_SEARCH_BACKFILL_MAX_ROWS_PER_ACCOUNT", "int", "10"),
            setting("SESSION_SEARCH_BACKFILL_MAX_SECONDS", "float", "5"),
            setting("SESSION_SEARCH_BACKFILL_MAX_AGE_DAYS", "int", "7"),
            setting("SESSION_SEARCH_QUERY_EMBEDDING_TTL_SECONDS", "float", "60"),
            setting("SESSION_SEARCH_QUERY_EMBEDDING_CACHE_SIZE", "int", "16"),
            setting("SESSION_EMBEDDING_ENABLED", "bool"),
            setting("SESSION_EMBEDDING_QUEUE_WORKER_ENABLED", "bool"),
            setting("SESSION_EMBEDDING_BATCH_SIZE", "int", "1000"),
            setting("SESSION_EMBEDDING_QUEUE_MAX_PENDING", "int", "64"),
            setting("SESSION_EMBEDDING_MAX_ATTEMPTS", "int", "2"),
            setting("SESSION_EMBEDDING_TIMEOUT_SECONDS", "float", "5"),
            setting("SESSION_EMBEDDING_DAILY_CAP_USD", "float", "0.5"),
            Reader(
                env=("SESSION_EMBEDDING_API_KEY",),
                reader="settings:session_embedding_api_key",
                redact=True,
                cases=({"SESSION_EMBEDDING_API_KEY": "embedding-key-placeholder"},),
            ),
            setting(
                "SESSION_EMBEDDING_API_KEY_BASE_URLS",
                "str",
                "https://embeddings.example.com/v1",
            ),
        ),
    ),
    ConfigCase(
        id="gf.deploy.activity_storage",
        matrix_rows=("C4",),
        description=(
            "Activity body caps and the compaction, retention and backfill "
            "switches for stored gateway activity."
        ),
        readers=(
            setting("MODEL_GATEWAY_ACTIVITY_MAX_BODY_CHARS", "int", "1024"),
            setting("MODEL_GATEWAY_ACTIVITY_MAX_STORED_BYTES", "int", "65536"),
            setting("MODEL_GATEWAY_ACTIVITY_TRUNCATE_KEEP_CHARS", "int", "256"),
            setting("GATEWAY_ACTIVITY_COMPACTION_ENABLED", "bool"),
            setting("FLOW_LOG_GATEWAY_COMPACTION_ENABLED", "bool"),
            setting("GATEWAY_ACTIVITY_BODY_RETENTION_ENABLED", "bool"),
            setting("GATEWAY_ACTIVITY_SIZE_BACKFILL_ENABLED", "bool"),
            setting("GATEWAY_ACTIVITY_MAINTENANCE_BATCH_SIZE", "int", "20"),
            setting("GATEWAY_ACTIVITY_MAINTENANCE_MAX_BATCHES", "int", "5"),
        ),
    ),
    ConfigCase(
        id="gf.deploy.autoreg_flags",
        matrix_rows=("C5",),
        description=(
            "Claude and Codex family autoregistration and the idle runtime "
            "session closer."
        ),
        readers=(
            setting("MODEL_GATEWAY_CLAUDE_FAMILY_AUTOREGISTER_ENABLED", "bool"),
            setting("MODEL_GATEWAY_CLAUDE_FAMILY_AUTOREGISTER_VERIFY_UPSTREAM", "bool"),
            setting("MODEL_GATEWAY_CODEX_FAMILY_AUTOREGISTER_ENABLED", "bool"),
            setting("RUNTIME_SESSION_IDLE_TIMEOUT_MINUTES", "int", "15"),
        ),
    ),
    ConfigCase(
        id="gf.deploy.codex_ws_config",
        matrix_rows=("C5",),
        description="The Codex upstream WebSocket switch and its socket caps.",
        readers=(
            setting("CODEX_UPSTREAM_WEBSOCKET", "bool"),
            setting("CODEX_UPSTREAM_WEBSOCKET_MAX_SOCKETS", "int", "8"),
            setting("CODEX_UPSTREAM_WEBSOCKET_IDLE_SECONDS", "float", "30"),
            setting("CODEX_UPSTREAM_WEBSOCKET_HTTP_ONLY_SECONDS", "float", "60"),
            Reader(
                env=("CODEX_UPSTREAM_WEBSOCKET",),
                reader="settings:codex_upstream_websocket",
                cases=(
                    {"codex_upstream_websocket": "true"},
                    *source_cases("CODEX_UPSTREAM_WEBSOCKET", "true", "false"),
                    {"CODEX_UPSTREAM_WEBSOCKET": "maybe", DOTENV: "x=1\n"},
                ),
                note=(
                    "Pydantic matches the variable name case-insensitively, "
                    "the later of two spellings wins, and a .env file in the "
                    "working directory fills the field below the environment."
                ),
            ),
        ),
    ),
    ConfigCase(
        id="gf.deploy.endpoint_cidr",
        matrix_rows=("C5",),
        description=(
            "The private-address allowlist for custom model endpoints, raw and "
            "as the parsed network list."
        ),
        readers=(
            setting("MODEL_ENDPOINT_ALLOWED_CIDRS", "str", "10.20.0.0/16"),
            Reader(
                env=("MODEL_ENDPOINT_ALLOWED_CIDRS",),
                reader="call:preloop.services.ai_model_provider:_allowed_endpoint_networks",
                cases=(
                    {"MODEL_ENDPOINT_ALLOWED_CIDRS": "10.20.0.0/16"},
                    {"MODEL_ENDPOINT_ALLOWED_CIDRS": "10.20.0.0/16, fd00::/8"},
                    {"MODEL_ENDPOINT_ALLOWED_CIDRS": "10.20.0.1"},
                    {"MODEL_ENDPOINT_ALLOWED_CIDRS": "10.20.0.0/16,not-a-cidr"},
                    {"MODEL_ENDPOINT_ALLOWED_CIDRS": " , "},
                    {"MODEL_ENDPOINT_ALLOWED_CIDRS": "10.20.5.1/16"},
                    {"MODEL_ENDPOINT_ALLOWED_CIDRS": "fd00:1234::1/16, ::1"},
                    {
                        "MODEL_ENDPOINT_ALLOWED_CIDRS": "0.0.0.0/0,10.0.0.0/33,10.0.0.0/x"
                    },
                    {"MODEL_ENDPOINT_ALLOWED_CIDRS": "10.0.0.0/8 , , 192.168.1.7/24"},
                    *(
                        {"MODEL_ENDPOINT_ALLOWED_CIDRS": token}
                        for token in (
                            "10.0.0.0/255.0.0.0",
                            "10.1.2.3/255.255.0.0",
                            "10.0.0.0/0.0.0.255",
                            "1.2.3.4/0.255.255.255",
                            "0.0.0.0/0.0.0.1",
                            "10.0.0.0/0.0.0.0",
                            "10.0.0.0/255.255.255.255",
                            "1.2.3.4/255.255.255.254",
                            "10.0.0.0/255.0.255.0",
                            "1.2.3.4/1.0.0.0",
                            "10.0.0.0/08",
                            "10.0.0.0/ 8",
                            "1.2.3.4/+8",
                            "1.2.3.4/",
                            "1.2.3.4/0x8",
                            "1.2.3.4/\u0668",
                            "10.0.0.0/32/1",
                            "010.0.0.1",
                            "1.02.3.4",
                            "1.2.3",
                            "1.2.3.256",
                            "\u0661.2.3.4",
                            "1.2.3.4%x",
                            "fe80::1%eth0/64",
                            "fe80::1%eth0",
                            "fe80::%1/64",
                            "::1%x/128",
                            "fe80::1%e th/64",
                            "fe80::1%/64",
                            "fe80::1%a%b",
                            "fe80::1%a/b/64",
                            "2001:DB8::1/64",
                            "2001:db8::/ffff::",
                            "[::1]",
                            "::ffff:1.2.3.4",
                            "::ffff:1.2.3.4/120",
                            "::ffff:0:0/96",
                            "::1.2.3.4",
                            "64:ff9b::1.2.3.4",
                            "1::2:3:4:5:6:7",
                            "1:0:0:2:0:0:3:4",
                            "1:0:0:2::3",
                            "0::0:0",
                            "::/0",
                            "\u00a010.0.0.0/8\u2003,\x1c::1\x1f",
                        )
                    ),
                    *source_cases(
                        "MODEL_ENDPOINT_ALLOWED_CIDRS", "10.30.0.0/16", "10.40.0.0/16"
                    ),
                ),
            ),
        ),
    ),
    ConfigCase(
        id="gf.deploy.idp_network",
        matrix_rows=("C5",),
        description=(
            "Customer IdP discovery: private issuers and the CA bundle used "
            "for JWKS fetches."
        ),
        readers=(
            setting("GATEWAY_IDP_ALLOW_PRIVATE_ISSUERS", "bool"),
            setting("GATEWAY_IDP_CA_BUNDLE", "str", "/etc/ssl/idp-ca.pem"),
            Reader(
                env=("GATEWAY_IDP_CA_BUNDLE",),
                reader="call:preloop.services.gateway_idp_auth:_tls_verify",
                cases=({"GATEWAY_IDP_CA_BUNDLE": "/etc/ssl/idp-ca.pem"},),
                note=(
                    "What the JWKS client passes as httpx's verify argument. A "
                    "bundle path that does not exist raises instead of falling "
                    "back to the system store."
                ),
            ),
        ),
    ),
    ConfigCase(
        id="gf.deploy.billing_flags",
        matrix_rows=("C6",),
        description=(
            "Core budget estimation, trial and free hosted caps, entitlement "
            "enforcement, the hosted-instance flag, and the EE caps read on "
            "the API side."
        ),
        readers=(
            setting("BILLING_ENFORCE_ENTITLEMENTS", "bool"),
            setting("BILLING_TRIAL_DAYS", "int", "7"),
            setting("BILLING_TRIAL_REQUIRES_PAYMENT_METHOD", "bool"),
            setting("BILLING_TRIAL_HOSTED_MODEL_HARD_CAP_USD", "float", "2.5"),
            setting("BILLING_FREE_HOSTED_MODEL_HARD_CAP_USD", "float", "0.5"),
            setting("BILLING_BUDGET_DEFAULT_ESTIMATED_OUTPUT_TOKENS", "int", "512"),
            setting("BILLING_BUDGET_CHARS_PER_TOKEN", "float", "3.5"),
            setting("BILLING_BUDGET_NOTIFICATION_QUEUE_SIZE", "int", "50"),
            setting("BILLING_BUDGET_NOTIFICATION_WORKERS", "int", "1"),
            setting("BILLING_SESSION_TITLE_DAILY_CAP_USD", "float", "0.25"),
            setting("BILLING_SESSION_OPTIMIZATION_DAILY_CAP_USD", "float", "0.25"),
            setting("BILLING_DEFAULT_EXTRA_CREDIT_PRICE_PER_USD", "float", "1.1"),
            setting("BILLING_PREPAID_CREDITS_ENABLED", "bool"),
            setting("BILLING_SUBSCRIPTION_RECONCILE_HOURS", "int", "12"),
            Reader(
                env=("PRELOOP_HOSTED",),
                reader="call:preloop.services.instance_service:is_hosted_instance",
                cases=bool_cases("PRELOOP_HOSTED"),
                note="Decides whether hosted models get the trial and free caps.",
            ),
        ),
    ),
    ConfigCase(
        id="gf.deploy.hosted_reasoning_budget",
        matrix_rows=("C6",),
        description=(
            "The default output budget for hosted reasoning models on the "
            "Responses route."
        ),
        readers=(
            setting(
                "GATEWAY_HOSTED_REASONING_MAX_OUTPUT_TOKENS",
                "int",
                "4096",
                extra=("100", "255", "256", "32768", "32769", "40000"),
            ),
        ),
    ),
    ConfigCase(
        id="gf.deploy.default_execution_limits",
        matrix_rows=("C6",),
        description=(
            "Instance-wide default ceilings for flow executions that set none: "
            "the value and the source the limits report."
        ),
        readers=tuple(
            Reader(
                env=(name,),
                reader="call:preloop.services.flow_execution_limits:_env_default",
                args=(kind,),
                cases=tuple({name: value} for value in values),
            )
            for name, kind, values in (
                (
                    "PRELOOP_DEFAULT_MAX_TOTAL_TOKENS",
                    "max_total_tokens",
                    ("200000", "0", "-5", "1e6", "lots", ""),
                ),
                ("PRELOOP_DEFAULT_MAX_TURNS", "max_turns", ("40", "0", "-1", "x", "")),
                ("PRELOOP_DEFAULT_MAX_USD", "max_usd", ("2.5", "0", "-1", "x", "")),
            )
        ),
    ),
    ConfigCase(
        id="gf.deploy.http_runtime",
        matrix_rows=("C7", "R12", "R13"),
        description=(
            "Bind address and logging, the middleware stack (HSTS, CORS, "
            "profiling, API usage tracking) as each switch shapes it, provider "
            "TLS verification, the restricted-CI auth cache, API usage "
            "recording, and the /version route's environment."
        ),
        readers=(
            Reader(
                env=(
                    "HSTS_ENABLED",
                    "HSTS_MAX_AGE",
                    "HSTS_INCLUDE_SUBDOMAINS",
                    "HSTS_PRELOAD",
                    "DEV_MODE",
                    "ALLOW_ALL_ORIGINS",
                    "PROFILING_ENABLED",
                    "DISABLE_API_USAGE_TRACKING",
                ),
                reader="probe:app_middleware",
                common={"PRELOOP_SERVICE_ROLE": "gateway"},
                cases=(
                    {"DEV_MODE": "true"},
                    {"ALLOW_ALL_ORIGINS": "true"},
                    {"ALLOWED_ORIGINS": "https://console.example.com"},
                    {
                        "HSTS_ENABLED": "false",
                    },
                    {
                        "HSTS_MAX_AGE": "600",
                        "HSTS_INCLUDE_SUBDOMAINS": "yes",
                        "HSTS_PRELOAD": "1",
                    },
                    {"HSTS_MAX_AGE": "soon"},
                    {"HSTS_MAX_AGE": "-1"},
                    {"HSTS_MAX_AGE": "  "},
                    {"HSTS_MAX_AGE": "1_000"},
                    {"HSTS_MAX_AGE": "\u0663"},
                    {"HSTS_MAX_AGE": "\uff11\uff12\uff10"},
                    {"HSTS_MAX_AGE": "+300"},
                    {"HSTS_MAX_AGE": "99999999999999999999"},
                    {"HSTS_MAX_AGE": "\x1f300"},
                    {"HSTS_MAX_AGE": "30\x850"},
                    {"HSTS_MAX_AGE": "1_000_000_000_000_000_000_000"},
                    {"HSTS_MAX_AGE": " 300 ", "HSTS_ENABLED": " OFF "},
                    {
                        "HSTS_MAX_AGE": "31536000",
                        "HSTS_INCLUDE_SUBDOMAINS": " On ",
                        "HSTS_PRELOAD": "TRUE",
                    },
                    {
                        "HSTS_MAX_AGE": "31535999",
                        "HSTS_INCLUDE_SUBDOMAINS": "true",
                        "HSTS_PRELOAD": "true",
                    },
                    {"DEV_MODE": " true "},
                    {"ALLOW_ALL_ORIGINS": "TRUE"},
                    {"PROFILING_ENABLED": "true"},
                    {"DISABLE_API_USAGE_TRACKING": "true"},
                    {"TESTING": "true"},
                ),
                note=(
                    "ALLOWED_ORIGINS does not reach CORS: only DEV_MODE and "
                    "ALLOW_ALL_ORIGINS change it."
                ),
            ),
            setting(
                "ALLOWED_ORIGINS",
                "str",
                "https://a.example.com,https://b.example.com",
                attr="server.allowed_origins",
                note="Parsed into Settings and read by nothing on the gateway path.",
            ),
            setting("SERVER_HOST", "str", "127.0.0.1", attr="server.host"),
            setting("SERVER_PORT", "int", "9000", attr="server.port"),
            setting("DEBUG", "bool", attr="server.debug"),
            setting("LOG_LEVEL", "str", "debug"),
            Reader(
                env=("LOG_LEVEL",),
                reader="const:preloop.logging:LOG_LEVEL",
                cases=({"LOG_LEVEL": "debug"},),
                note="The logging config upper-cases it.",
            ),
            Reader(
                env=("ROOT_LOG_LEVEL",),
                reader="const:preloop.logging:ROOT_LOG_LEVEL",
                cases=({"ROOT_LOG_LEVEL": "info"},),
            ),
            Reader(
                env=("LOG_LEVEL", "ROOT_LOG_LEVEL"),
                reader="probe:logging_config",
                cases=(
                    *(
                        {"LOG_LEVEL": value}
                        for value in (
                            "debug",
                            "Warning",
                            "warn",
                            "fatal",
                            "critical",
                            "notset",
                            " INFO ",
                            "INFO\n",
                            "verbose",
                            "10",
                            "",
                            "\u0131nfo",
                            "\u017fome",
                        )
                    ),
                    {"ROOT_LOG_LEVEL": "error"},
                    {"ROOT_LOG_LEVEL": "loud"},
                    {"ROOT_LOG_LEVEL": ""},
                    {"log_level": "verbose"},
                    {DOTENV: "LOG_LEVEL=verbose\n"},
                ),
                note=(
                    "start_server configures logging first: dictConfig takes "
                    "the upper-cased name (str.upper, so a dotless i counts) "
                    "and stops the process on any other value. The result is "
                    "the numeric level of the preloop and root loggers."
                ),
            ),
            setting("APP_NAME", "str", "Example Gateway"),
            setting(
                "VERSION",
                "str",
                "9.9.9",
                note=(
                    "Pydantic reads VERSION into Settings.version, which "
                    "overrides the packaged server version."
                ),
            ),
            setting("PRELOOP_URL", "str", "https://preloop.example.com"),
            Reader(
                env=("PRELOOP_URL",),
                reader="settings:preloop_url",
                cases=(
                    *source_cases(
                        "PRELOOP_URL",
                        "https://a.example.com",
                        "https://b.example.com",
                    ),
                    {"PRELOOP_URL": "", DOTENV: "PRELOOP_URL=https://a.example.com\n"},
                    {"HOST_PART": "https://e.example.com", **DOTENV_SYNTAX[22]},
                    {"HOST_PART": "https://e.example.com", **DOTENV_SYNTAX[23]},
                    {"HOST_PART": "https://e.example.com", **DOTENV_SYNTAX[24]},
                    *DOTENV_SYNTAX,
                ),
                note=(
                    "Implicit field: any case, the later spelling wins, and "
                    "the working directory's .env (python-dotenv syntax, "
                    "${VAR} expanded from earlier lines first, then the "
                    "environment) fills it below the environment."
                ),
            ),
            Reader(
                env=(
                    "PRELOOP_SSL_VERIFY",
                    "SSL_CERT_FILE",
                    "REQUESTS_CA_BUNDLE",
                    "CURL_CA_BUNDLE",
                ),
                reader="call:preloop.services.tls_verify:ssl_verify_setting",
                cases=(
                    {"PRELOOP_SSL_VERIFY": "false"},
                    {"PRELOOP_SSL_VERIFY": "0"},
                    {"PRELOOP_SSL_VERIFY": "true"},
                    {"SSL_CERT_FILE": "/etc/ssl/a.pem"},
                    {"REQUESTS_CA_BUNDLE": "/etc/ssl/b.pem"},
                    {"CURL_CA_BUNDLE": "/etc/ssl/c.pem"},
                    {
                        "SSL_CERT_FILE": "/etc/ssl/a.pem",
                        "REQUESTS_CA_BUNDLE": "/etc/ssl/b.pem",
                    },
                    {"PRELOOP_SSL_VERIFY": "false", "SSL_CERT_FILE": "/etc/ssl/a.pem"},
                ),
                note="The TLS verify argument for provider HTTP clients.",
            ),
            Reader(
                env=("CI_AUTH_PASS_THROUGH_TTL_SECONDS",),
                reader="call:preloop.api.middleware.ci_auth:_env_seconds",
                args=("CI_AUTH_PASS_THROUGH_TTL_SECONDS", 60.0),
                cases=float_cases("CI_AUTH_PASS_THROUGH_TTL_SECONDS", "30"),
            ),
            Reader(
                env=("CI_AUTH_PASS_THROUGH_STALE_TTL_SECONDS",),
                reader="call:preloop.api.middleware.ci_auth:_env_seconds",
                args=("CI_AUTH_PASS_THROUGH_STALE_TTL_SECONDS", 600.0),
                cases=float_cases("CI_AUTH_PASS_THROUGH_STALE_TTL_SECONDS", "120"),
            ),
            Reader(
                env=("API_USAGE_LOGGING_ENABLED",),
                reader="call:preloop.services.api_usage_recorder:usage_logging_enabled",
                cases=bool_cases("API_USAGE_LOGGING_ENABLED"),
            ),
            *(
                Reader(
                    env=(name,),
                    reader="call:preloop.services.api_usage_recorder:_env_int",
                    args=(name, default),
                    cases=int_cases(name, sample),
                )
                for name, default, sample in (
                    ("API_USAGE_QUEUE_SIZE", 1000, "100"),
                    ("API_USAGE_WORKERS", 2, "4"),
                    ("API_USAGE_BATCH_SIZE", 50, "10"),
                )
            ),
            Reader(
                env=("API_TRAFFIC_FLUSH_SECONDS",),
                reader="call:preloop.services.api_traffic_recorder:_env_float",
                args=("API_TRAFFIC_FLUSH_SECONDS", 10.0),
                cases=float_cases("API_TRAFFIC_FLUSH_SECONDS", "2"),
            ),
            Reader(
                env=(
                    "IOS_LATEST_VERSION",
                    "IOS_MIN_VERSION",
                    "IOS_APP_STORE_URL",
                    "ANDROID_LATEST_VERSION",
                    "ANDROID_MIN_VERSION",
                    "ANDROID_PLAY_STORE_URL",
                ),
                reader="call:preloop.api.endpoints.version:_client_version_contracts",
                cases=(
                    {
                        "IOS_LATEST_VERSION": "2.3.0",
                        "IOS_MIN_VERSION": "2.0.0",
                        "IOS_APP_STORE_URL": "https://apps.apple.com/app/example/id1000000000",
                        "ANDROID_LATEST_VERSION": "2.4.0",
                        "ANDROID_MIN_VERSION": "2.1.0",
                        "ANDROID_PLAY_STORE_URL": (
                            "https://play.google.com/store/apps/details?id=com.example.app"
                        ),
                    },
                    {"IOS_APP_STORE_URL": "https://downloads.example.com/app.ipa"},
                ),
                note=(
                    "A platform appears only when its LATEST_VERSION is set. A "
                    "store URL outside the store's hosts falls back to the "
                    "built-in listing, which is not recorded here."
                ),
            ),
            Reader(
                env=("INSTALLER_AUDIT_ACCOUNT_ID",),
                reader="settings:installer_audit_account_id",
                cases=str_cases(
                    "INSTALLER_AUDIT_ACCOUNT_ID", "00000000-0000-4000-8000-000000000001"
                ),
                note="The /version check-in also stamps this account's installer audit.",
            ),
        ),
        static=(
            Static(
                env=("HOST", "PORT", "DEBUG", "INIT_TEST_DATA"),
                source="preloop.server:start_server",
                semantics=(
                    "HOST (default 0.0.0.0) and int(PORT) (default 8000) bind "
                    "uvicorn; DEBUG == 'true' (case-insensitive) turns on reload; "
                    "INIT_TEST_DATA == 'true' is passed to the app factory. "
                    "SERVER_HOST and SERVER_PORT only reach Settings.server and "
                    "do not bind anything."
                ),
            ),
            Static(
                env=("PYTHONFAULTHANDLER",),
                source="preloop.server:start_server",
                semantics=(
                    "Written, not read: the server sets PYTHONFAULTHANDLER=1 "
                    "before starting uvicorn so a hung worker can dump its "
                    "stacks."
                ),
            ),
            Static(
                env=("FORWARDED_ALLOW_IPS", "WEB_CONCURRENCY"),
                source="uvicorn.config:Config",
                semantics=(
                    "Read by uvicorn 0.52 itself. Proxy headers are on, and "
                    "X-Forwarded-For and X-Forwarded-Proto are trusted from "
                    "FORWARDED_ALLOW_IPS (default 127.0.0.1; '*' trusts every "
                    "peer). int(WEB_CONCURRENCY) sets the worker count when "
                    "set, a non-integer stops startup."
                ),
            ),
        ),
    ),
    ConfigCase(
        id="gf.deploy.otlp",
        matrix_rows=("C7",),
        description=(
            "OTLP export settings with their OTEL_* fallbacks, Sentry, and "
            "the gateway's upstream-error alert interval."
        ),
        readers=(
            Reader(
                env=(
                    "OTLP_ENABLED",
                    "OTLP_ENDPOINT",
                    "OTLP_PROTOCOL",
                    "OTLP_HEADERS",
                    "OTLP_SERVICE_NAME",
                    "OTLP_SERVICE_NAMESPACE",
                    "OTLP_DEPLOYMENT_ENVIRONMENT",
                    "OTLP_SAMPLER_RATIO",
                    "OTEL_EXPORTER_OTLP_ENDPOINT",
                    "OTEL_EXPORTER_OTLP_PROTOCOL",
                    "OTEL_EXPORTER_OTLP_HEADERS",
                    "OTEL_SERVICE_NAME",
                ),
                reader="settings:otlp",
                cases=(
                    {
                        "OTLP_ENABLED": "true",
                        "OTLP_ENDPOINT": "https://otel.example.com:4318",
                        "OTLP_PROTOCOL": "grpc",
                        "OTLP_HEADERS": "x-team=gateway",
                        "OTLP_SERVICE_NAME": "preloop-gateway",
                        "OTLP_SERVICE_NAMESPACE": "example",
                        "OTLP_DEPLOYMENT_ENVIRONMENT": "staging",
                        "OTLP_SAMPLER_RATIO": "0.25",
                    },
                    {
                        "OTEL_EXPORTER_OTLP_ENDPOINT": "https://fallback.example.com",
                        "OTEL_EXPORTER_OTLP_PROTOCOL": "grpc",
                        "OTEL_EXPORTER_OTLP_HEADERS": "x-fallback=1",
                        "OTEL_SERVICE_NAME": "fallback-service",
                    },
                    {
                        "OTLP_ENDPOINT": "https://primary.example.com",
                        "OTEL_EXPORTER_OTLP_ENDPOINT": "https://fallback.example.com",
                    },
                    {"OTLP_ENABLED": "1"},
                    {"OTLP_ENABLED": "yes"},
                    {"OTLP_SAMPLER_RATIO": "2"},
                    {"OTLP_SAMPLER_RATIO": "-0.5"},
                    {"OTLP_SAMPLER_RATIO": "half"},
                ),
            ),
            Reader(
                env=("SENTRY_PROFILES_SAMPLE_RATE",),
                reader="call:preloop.models.sentry:_profiles_sample_rate",
                cases=float_cases("SENTRY_PROFILES_SAMPLE_RATE", "0.1"),
            ),
            Reader(
                env=("GATEWAY_ERROR_ALERT_INTERVAL_SECONDS",),
                reader="call:preloop.services.gateway_error_alerts:_alert_interval_seconds",
                cases=float_cases("GATEWAY_ERROR_ALERT_INTERVAL_SECONDS", "120"),
            ),
        ),
        static=(
            Static(
                env=("SENTRY_DSN",),
                source="preloop.models.sentry:init_sentry",
                semantics=(
                    "Sentry is initialised only when SENTRY_DSN is non-empty; "
                    "PRELOOP_URL becomes its environment tag."
                ),
            ),
        ),
    ),
    ConfigCase(
        id="gf.deploy.telemetry_opt_out",
        matrix_rows=("C7",),
        description=(
            "Outbound instance telemetry: the opt-out, the CI detection that "
            "also suppresses it, the version-check interval and the installer "
            "timestamps. The gateway role registers no instance, so none of "
            "these change a gateway request."
        ),
        readers=(
            Reader(
                env=("PRELOOP_DISABLE_TELEMETRY", "DISABLE_VERSION_CHECK"),
                reader="call:preloop.services.instance_service:is_telemetry_disabled",
                cases=(
                    *bool_cases("PRELOOP_DISABLE_TELEMETRY"),
                    {"DISABLE_VERSION_CHECK": "true"},
                ),
            ),
            Reader(
                env=(
                    "CI",
                    "GITHUB_ACTIONS",
                    "GITLAB_CI",
                    "BUILDKITE",
                    "CIRCLECI",
                    "TRAVIS",
                    "TF_BUILD",
                    "JENKINS_URL",
                    "TEAMCITY_VERSION",
                    "BITBUCKET_BUILD_NUMBER",
                    "CODEBUILD_BUILD_ID",
                    "DRONE",
                ),
                reader="call:preloop.services.instance_service:is_ci_environment",
                cases=(
                    {"CI": "true"},
                    {"CI": "false"},
                    {"GITHUB_ACTIONS": "true"},
                    {"JENKINS_URL": "https://ci.example.com"},
                    {"DRONE": " "},
                ),
            ),
            Reader(
                env=("VERSION_CHECK_INTERVAL",),
                reader="const:preloop.services.instance_service:VERSION_CHECK_INTERVAL",
                cases=({"VERSION_CHECK_INTERVAL": "3600"},),
            ),
            Reader(
                env=("PRELOOP_INSTALL_STARTED_AT", "PRELOOP_INSTALL_COMPLETED_AT"),
                reader="call:preloop.services.instance_service:_installer_timestamps",
                cases=(
                    {
                        "PRELOOP_INSTALL_STARTED_AT": "2026-01-01T00:00:00Z",
                        "PRELOOP_INSTALL_COMPLETED_AT": "2026-01-01T00:05:00Z",
                    },
                    {"PRELOOP_INSTALL_STARTED_AT": "yesterday"},
                ),
            ),
        ),
    ),
    ConfigCase(
        id="gf.deploy.plugin_flag",
        matrix_rows=("C8",),
        description=(
            "Proprietary plugin discovery, the operator token that guards "
            "/health/plugins, and the off-by-default switch that lets content "
            "policy call a classifier."
        ),
        readers=(
            Reader(
                env=("DISABLE_PROPRIETARY_PLUGINS",),
                reader="call:preloop.plugins.base:proprietary_plugins_disabled",
                cases=bool_cases("DISABLE_PROPRIETARY_PLUGINS"),
            ),
            Reader(
                env=("PLUGIN_STATUS_OPERATOR_TOKEN",),
                reader="settings:plugin_status_operator_token",
                cases=str_cases(
                    "PLUGIN_STATUS_OPERATOR_TOKEN", "operator-token-placeholder"
                ),
                note="Unset makes /health/plugins answer 503.",
            ),
            Reader(
                env=("PRELOOP_CLASSIFIER_DETECTOR",),
                reader=(
                    "call:preloop.services.classifier_detector:"
                    "classifier_detector_enabled"
                ),
                cases=bool_cases("PRELOOP_CLASSIFIER_DETECTOR"),
            ),
        ),
    ),
    ConfigCase(
        id="gf.deploy.testing_gates",
        matrix_rows=("C8",),
        description=(
            "Switches that change what starts rather than what a request "
            "does: test mode, schema and seed data initialisation, execution "
            "recovery, RBAC, API key scope enforcement, the audit outbox and "
            "restricted runtime credentials."
        ),
        readers=(
            Reader(
                env=("TESTING",),
                reader="call:preloop.services.gateway_usage_index_queue:_worker_enabled",
                cases=(
                    {"TESTING": "true"},
                    {"TESTING": "True"},
                    {"TESTING": "1"},
                    {"TESTING": "false"},
                ),
                note="Only the exact string 'true' counts as test mode.",
            ),
            setting("DISABLE_RBAC", "bool"),
            Reader(
                env=("DISABLE_RBAC",),
                reader="settings:disable_rbac",
                cases=explicit_source_cases("DISABLE_RBAC", "true"),
                note=(
                    "from_env reads this one with os.getenv: the exact name "
                    "only, and a .env file does not reach it."
                ),
            ),
            setting("API_KEY_SCOPE_ENFORCEMENT", "str", "audit"),
            Reader(
                env=("API_KEY_SCOPE_ENFORCEMENT",),
                reader="settings:api_key_scope_enforcement",
                cases=(
                    {"API_KEY_SCOPE_ENFORCEMENT": " OFF "},
                    {"API_KEY_SCOPE_ENFORCEMENT": "strict"},
                ),
            ),
            Reader(
                env=("PRELOOP_AUDIT_OUTBOX_ENABLED",),
                reader="call:preloop.services.audit.async_writer:outbox_enabled",
                cases=bool_cases("PRELOOP_AUDIT_OUTBOX_ENABLED"),
            ),
            Reader(
                env=("PRELOOP_RESTRICTED_RUNTIME_CREDENTIALS",),
                reader="call:preloop.models.crud.restricted_runtime:enabled",
                cases=bool_cases("PRELOOP_RESTRICTED_RUNTIME_CREDENTIALS"),
            ),
        ),
        static=(
            Static(
                env=("TESTING", "INIT_DB", "INIT_TEST_DATA", "SKIP_EXECUTION_RECOVERY"),
                source="preloop.api.app:lifespan",
                semantics=(
                    "TESTING == 'true' skips NATS, plugin startup and the "
                    "background queues. INIT_DB == 'true' (case-insensitive) "
                    "creates the schema at startup. INIT_TEST_DATA == 'true' "
                    "seeds demo data, on the API role only. "
                    "SKIP_EXECUTION_RECOVERY == 'true' skips execution "
                    "recovery, which only API-capable roles run."
                ),
            ),
        ),
    ),
    ConfigCase(
        id="gf.deploy.db_monitor",
        matrix_rows=("C8",),
        description=(
            "The database pool monitor: the switch, its interval and warn "
            "ratio, and checkout hold diagnostics."
        ),
        readers=(
            Reader(
                env=("DB_MONITORING_ENABLED",),
                reader="call:preloop.services.db_pool_monitor:db_monitoring_enabled",
                cases=bool_cases("DB_MONITORING_ENABLED"),
            ),
            Reader(
                env=("DB_MONITORING_INTERVAL",),
                reader="call:preloop.services.db_pool_monitor:_env_float",
                args=("DB_MONITORING_INTERVAL", 30),
                cases=float_cases("DB_MONITORING_INTERVAL", "5"),
            ),
            Reader(
                env=("DB_POOL_WARN_RATIO",),
                reader="call:preloop.services.db_pool_monitor:_env_float",
                args=("DB_POOL_WARN_RATIO", 0.8),
                cases=float_cases("DB_POOL_WARN_RATIO", "0.9"),
            ),
            Reader(
                env=("DB_POOL_HOLD_DIAGNOSTICS", "DB_POOL_HOLD_STACKS"),
                reader="probe:pool_hold_diagnostics",
                cases=(
                    {"DB_POOL_HOLD_DIAGNOSTICS": "false"},
                    {"DB_POOL_HOLD_DIAGNOSTICS": "0"},
                    {"DB_POOL_HOLD_STACKS": "true"},
                ),
            ),
        ),
    ),
    ConfigCase(
        id="gf.deploy.anthropic_oauth_env",
        matrix_rows=("C9",),
        description=(
            "The Anthropic OAuth swap: what the LiteLLM client sees during an "
            "OAuth passthrough call and what is restored after it."
        ),
        readers=(
            Reader(
                env=("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"),
                reader="probe:anthropic_oauth_environment",
                cases=(
                    {"ANTHROPIC_API_KEY": "ambient-key"},
                    {"ANTHROPIC_AUTH_TOKEN": "ambient-token"},
                    {
                        "ANTHROPIC_API_KEY": "ambient-key",
                        "ANTHROPIC_AUTH_TOKEN": "ambient-token",
                    },
                ),
            ),
        ),
    ),
    ConfigCase(
        id="gf.deploy.provider_env",
        matrix_rows=("C9",),
        description=(
            "Provider-facing environment: the OpenRouter usage flag, the "
            "client identity written for LiteLLM, the pinned local cost map, "
            "the price-map source and refresh settings, and the instance id "
            "sent upstream."
        ),
        readers=(
            Reader(
                env=("OPENROUTER_USAGE_ACCOUNTING",),
                reader="call:preloop.services.openai_gateway:_openrouter_usage_accounting_enabled",
                cases=bool_cases("OPENROUTER_USAGE_ACCOUNTING"),
            ),
            Reader(
                env=("LITELLM_USER_AGENT", "OR_SITE_URL", "OR_APP_NAME"),
                reader="probe:client_identity_env",
                cases=(
                    {"LITELLM_USER_AGENT": "custom-agent/1.0"},
                    {"OR_SITE_URL": "https://example.com", "OR_APP_NAME": "Example"},
                ),
                note="Written only where unset; an operator value wins.",
            ),
            Reader(
                env=("LITELLM_LOCAL_MODEL_COST_MAP",),
                reader="probe:local_cost_map_env",
                cases=({"LITELLM_LOCAL_MODEL_COST_MAP": "false"},),
            ),
            *(
                Reader(
                    env=(name,),
                    reader=f"const:preloop.services.model_price_catalog:{attr}",
                    cases=({name: sample}, {name: "x"}),
                )
                for name, attr, sample in (
                    ("MODEL_PRICE_MAP_TTL_SECONDS", "_REMOTE_TTL_SECONDS", "60"),
                    (
                        "MODEL_PRICE_MAP_FAILURE_BACKOFF_SECONDS",
                        "_REMOTE_FAILURE_BACKOFF_SECONDS",
                        "30",
                    ),
                    (
                        "MODEL_PRICE_MAP_NEGATIVE_TTL_SECONDS",
                        "_NEGATIVE_TTL_SECONDS",
                        "60",
                    ),
                    ("MODEL_PRICE_MAP_FETCH_RETRIES", "_REMOTE_FETCH_RETRIES", "0"),
                )
            ),
            Reader(
                env=("MODEL_PRICE_MAP_URL",),
                reader="const:preloop.services.model_price_catalog:REMOTE_PRICE_MAP_URL",
                cases=str_cases(
                    "MODEL_PRICE_MAP_URL", "https://prices.example.com/map.json"
                ),
            ),
            Reader(
                env=("MODEL_PRICE_MAP_SHA256",),
                reader="const:preloop.services.model_price_catalog:REMOTE_PRICE_MAP_SHA256",
                cases=({"MODEL_PRICE_MAP_SHA256": " ABCDEF "},),
            ),
            Reader(
                env=("OPENROUTER_MODELS_URL",),
                reader="const:preloop.services.model_price_catalog:OPENROUTER_MODELS_URL",
                cases=str_cases(
                    "OPENROUTER_MODELS_URL", "https://models.example.com/v1"
                ),
            ),
            setting("MODEL_PRICE_LIVE_LOOKUP_ENABLED", "bool"),
            setting(
                "MODEL_PRICE_REFRESH_URL",
                "str",
                "https://prices.example.com/reviewed.json",
            ),
            Reader(
                env=("MODEL_PRICE_REFRESH_ALLOWED_MODELS",),
                reader="settings:model_price_refresh_allowed_models",
                cases=(
                    {
                        "MODEL_PRICE_REFRESH_ALLOWED_MODELS": '["gpt-4o-mini", "claude-sonnet"]'
                    },
                    {"MODEL_PRICE_REFRESH_ALLOWED_MODELS": "gpt-4o-mini,claude-sonnet"},
                    {"MODEL_PRICE_REFRESH_ALLOWED_MODELS": ""},
                    *(
                        {"MODEL_PRICE_REFRESH_ALLOWED_MODELS": value}
                        for value in (
                            "null",
                            " null ",
                            "[]",
                            ' \t["a"]\n ',
                            "\u00a0[]",
                            "[1]",
                            "[true]",
                            "[null]",
                            "[NaN]",
                            '["a",]',
                            '"a"',
                            '[["a"]]',
                            '{"a": 1}',
                            "{}",
                            "1",
                            "true",
                            "NaN",
                            '["\\u00e9", "\\ud83d\\ude00"]',
                            '["a"] ["b"]',
                            "Null",
                        )
                    ),
                    *source_cases(
                        "MODEL_PRICE_REFRESH_ALLOWED_MODELS", '["a"]', '["b"]'
                    ),
                ),
                note=(
                    "A list field read implicitly by pydantic: the value must be "
                    "JSON, and a comma-separated list stops startup."
                ),
            ),
            setting(
                "MODEL_PRICE_REFRESH_INTERVAL_SECONDS",
                "int",
                "3600",
                extra=("30", "59", "60", "61"),
            ),
            Reader(
                env=("UNPRICED_MODEL_ALERT_COOLDOWN_HOURS",),
                reader="const:preloop.services.unpriced_model_alert:ALERT_COOLDOWN_HOURS",
                cases=({"UNPRICED_MODEL_ALERT_COOLDOWN_HOURS": "6"},),
            ),
            Reader(
                env=("PRELOOP_INSTANCE_ID",),
                reader="call:preloop.services.upstream_identity:instance_id",
                cases=(
                    {"PRELOOP_INSTANCE_ID": " instance-example "},
                    {"PRELOOP_INSTANCE_ID": ""},
                ),
            ),
        ),
        static=(
            Static(
                env=("AWS_*", "OPENAI_API_KEY", "AZURE_*"),
                source="litellm",
                semantics=(
                    "Provider SDK variables are read by LiteLLM, not by "
                    "preloop code. A Bedrock model with no stored key uses the "
                    "ambient AWS credential chain (gf.provider.bedrock."
                    "ambient_key); the Rust gateway needs the same chain."
                ),
            ),
        ),
    ),
    ConfigCase(
        id="gf.deploy.helm_manifest",
        matrix_rows=("C10",),
        description=(
            "The gateway Deployment, Service and HPA the chart renders with "
            "default values."
        ),
        manifests=("helm_gateway",),
    ),
    ConfigCase(
        id="gf.deploy.ingress_proxy",
        matrix_rows=("C10",),
        description=(
            "How the console nginx routes the model prefixes to the gateway: "
            "timeouts, buffering and session affinity."
        ),
        manifests=("nginx_gateway",),
    ),
    ConfigCase(
        id="gf.deploy.compose",
        matrix_rows=("C10",),
        description="The docker compose gateway service.",
        manifests=("compose_gateway",),
    ),
    ConfigCase(
        id="gf.deploy.sigterm_drain",
        matrix_rows=("C10",),
        description=(
            "SIGTERM during a streamed completion on a real uvicorn: the "
            "listener closes, the stream finishes, the process exits cleanly."
        ),
        drain="process",
    ),
    ConfigCase(
        id="gf.stream.shutdown_drain",
        matrix_rows=("B12",),
        description=(
            "The client's view of the same drain: the whole stream through "
            "[DONE] and exactly one usage row."
        ),
        drain="wire",
    ),
)

CASES_BY_ID: dict[str, ConfigCase] = {case.id: case for case in CASES}
