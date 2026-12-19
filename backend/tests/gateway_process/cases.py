"""The process contract cases: what an operator sees the gateway process do.

Each :class:`ProcessCase` starts the real ``python -m preloop.server`` (NATS
stubbed, see ``serve_child.py``) with its arguments and environment, runs its
actions against it, and records what came out: whether it served, which
addresses accepted a connection, the log records, and how the process ended.

Arguments and environment values may contain ``<port>``, replaced by a free
port when the case runs (and masked back in the recording).

Actions:

``("request", METHOD, PATH)``
    One HTTP request; the status is recorded (``None`` if it failed).
``("binds",)``
    Which of ``127.0.0.1`` and ``::1`` accept a TCP connection on the port.
``("hold",)``
    Open a request whose body never finishes arriving, so it is in flight
    (``POST /openai/v1/chat/completions`` with half a body).
``("release",)``
    Send the rest of the held body; the response status is recorded.
``("signal", NAME)``
    Send the signal, then record whether the process exited within a few
    seconds and whether the port still accepts connections.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

Action = tuple[str, ...]


@dataclass(frozen=True)
class ProcessCase:
    """One recorded run of the gateway process."""

    id: str
    description: str
    argv: tuple[str, ...] = ()
    env: Mapping[str, str | None] = field(default_factory=dict)
    actions: tuple[Action, ...] = ()
    #: ``contract``: uvicorn's records and WARNING and worse from any logger.
    #: ``uvicorn``: uvicorn's records only, for roles the gateway does not
    #: serve, whose background workers log database failures in no fixed
    #: order.
    logs: str = "contract"
    #: Listen on ``127.0.0.1:<port>`` before the server starts.
    occupy: bool = False


_SERVE_AND_STOP: tuple[Action, ...] = (
    ("request", "GET", "/api/v1/ping"),
    ("signal", "SIGTERM"),
)


def _host(name: str, value: str) -> ProcessCase:
    return ProcessCase(
        id=f"gp.host.{name}",
        description=f"HOST={value!r}: which loopback addresses the server binds.",
        env={"HOST": value},
        actions=(("binds",), ("signal", "SIGTERM")),
    )


CASES: tuple[ProcessCase, ...] = (
    ProcessCase(
        id="gp.lifecycle.sigterm",
        description=(
            "Start, serve a found and a missing path, stop on SIGTERM: the "
            "lifecycle and access log records and the exit status."
        ),
        actions=(
            ("request", "GET", "/api/v1/ping"),
            ("request", "GET", "/api/v1/nope"),
            ("request", "HEAD", "/api/v1/ping"),
            ("signal", "SIGTERM"),
        ),
    ),
    ProcessCase(
        id="gp.lifecycle.sigint",
        description="Stop on SIGINT while idle.",
        actions=(("signal", "SIGINT"),),
    ),
    ProcessCase(
        id="gp.drain.sigterm",
        description=(
            "SIGTERM with a request in flight: the listener closes, the "
            "process waits for the request, then exits."
        ),
        actions=(("hold",), ("signal", "SIGTERM"), ("release",)),
    ),
    ProcessCase(
        id="gp.drain.sigint_twice",
        description="A second SIGINT during the drain forces the exit.",
        actions=(("hold",), ("signal", "SIGINT"), ("signal", "SIGINT")),
    ),
    ProcessCase(
        id="gp.drain.sigterm_twice",
        description="A second SIGTERM during the drain.",
        actions=(("hold",), ("signal", "SIGTERM"), ("signal", "SIGTERM")),
    ),
    ProcessCase(
        id="gp.args.port",
        description="--port binds that port; PORT is ignored.",
        argv=("--port", "<port>"),
        env={"PORT": "1"},
        actions=_SERVE_AND_STOP,
    ),
    ProcessCase(
        id="gp.args.port_zero",
        description="--port 0 is falsy, so PORT decides.",
        argv=("--port", "0"),
        actions=_SERVE_AND_STOP,
    ),
    ProcessCase(
        id="gp.args.host",
        description="--host 127.0.0.1 binds IPv4 loopback only.",
        argv=("--host", "127.0.0.1"),
        actions=(("binds",), ("signal", "SIGTERM")),
    ),
    ProcessCase(
        id="gp.args.host_empty",
        description="--host '' is falsy, so HOST decides.",
        argv=("--host", ""),
        env={"HOST": "127.0.0.1"},
        actions=(("binds",), ("signal", "SIGTERM")),
    ),
    ProcessCase(
        id="gp.args.init_test_data",
        description="--init-test-data on the gateway role: accepted, no seeding.",
        argv=("--init-test-data",),
        actions=_SERVE_AND_STOP,
    ),
    ProcessCase(
        id="gp.args.debug",
        description="--debug turns on uvicorn's reloader.",
        argv=("--debug",),
        actions=_SERVE_AND_STOP,
    ),
    ProcessCase(
        id="gp.args.help",
        description="-h prints the usage and exits.",
        argv=("-h",),
    ),
    ProcessCase(
        id="gp.args.unknown",
        description="An unknown argument stops before anything starts.",
        argv=("--workers", "2"),
    ),
    ProcessCase(
        id="gp.args.missing_value",
        description="--port without a value.",
        argv=("--port",),
    ),
    ProcessCase(
        id="gp.args.bad_port",
        description="--port with text that is not an integer.",
        argv=("--port", "eighty"),
    ),
    ProcessCase(
        id="gp.args.abbreviated",
        description="argparse accepts an unambiguous prefix of an option.",
        argv=("--po", "<port>"),
        env={"PORT": "1"},
        actions=_SERVE_AND_STOP,
    ),
    ProcessCase(
        id="gp.args.equals",
        description="--port=VALUE.",
        argv=("--port=<port>",),
        env={"PORT": "1"},
        actions=_SERVE_AND_STOP,
    ),
    ProcessCase(
        id="gp.args.ambiguous",
        description="--h could be --help or --host.",
        argv=("--h",),
    ),
    ProcessCase(
        id="gp.args.host_missing_value",
        description="--host followed by another option.",
        argv=("--host", "--debug"),
    ),
    ProcessCase(
        id="gp.args.positional",
        description="A positional argument is unrecognized.",
        argv=("serve",),
    ),
    ProcessCase(
        id="gp.args.help_after_unknown",
        description="-h after an unknown argument still prints the help.",
        argv=("--workers", "-h"),
    ),
    ProcessCase(
        id="gp.args.unknown_and_bad_port",
        description="An unknown argument and a bad --port value: which is reported.",
        argv=("--workers", "--port", "eighty"),
    ),
    ProcessCase(
        id="gp.order.setting_and_argument",
        description="An invalid setting and an unknown argument: which stops first.",
        argv=("--workers",),
        env={"GATEWAY_HOSTED_REASONING_MAX_OUTPUT_TOKENS": "1"},
    ),
    ProcessCase(
        id="gp.order.argument_and_log_level",
        description="A bad --port value and a bad LOG_LEVEL: which stops first.",
        argv=("--port", "eighty"),
        env={"LOG_LEVEL": "verbose"},
    ),
    ProcessCase(
        id="gp.order.log_level_and_port",
        description="A bad LOG_LEVEL and a bad PORT: which stops first.",
        env={"LOG_LEVEL": "verbose", "PORT": "eighty"},
    ),
    ProcessCase(
        id="gp.order.setting_and_log_level",
        description="An invalid setting and a bad LOG_LEVEL: which stops first.",
        env={
            "GATEWAY_HOSTED_REASONING_MAX_OUTPUT_TOKENS": "1",
            "LOG_LEVEL": "verbose",
        },
    ),
    ProcessCase(
        id="gp.order.setting_and_port",
        description="An invalid setting and a bad PORT: which stops first.",
        env={"GATEWAY_HOSTED_REASONING_MAX_OUTPUT_TOKENS": "1", "PORT": "eighty"},
    ),
    ProcessCase(
        id="gp.bind.in_use",
        description="The port is already taken on the address HOST names.",
        env={"HOST": "127.0.0.1"},
        occupy=True,
    ),
    _host("empty", ""),
    _host("ipv4_any", "0.0.0.0"),
    _host("ipv6_any", "::"),
    _host("ipv6_loopback", "::1"),
    _host("bracketed", "[::1]"),
    _host("localhost", "localhost"),
    ProcessCase(
        id="gp.env.bad_port",
        description="PORT that is not an integer stops startup.",
        env={"PORT": "eighty"},
    ),
    ProcessCase(
        id="gp.env.bad_log_level",
        description="A LOG_LEVEL dictConfig rejects stops startup.",
        env={"LOG_LEVEL": "verbose"},
    ),
    ProcessCase(
        id="gp.env.log_level_warning",
        description="LOG_LEVEL=warning silences the lifecycle and access lines.",
        env={"LOG_LEVEL": "warning"},
        actions=_SERVE_AND_STOP,
    ),
    ProcessCase(
        id="gp.env.root_log_level",
        description="ROOT_LOG_LEVEL=debug: what reaches the root logger.",
        env={"ROOT_LOG_LEVEL": "debug"},
        actions=_SERVE_AND_STOP,
    ),
    ProcessCase(
        id="gp.env.config_warning",
        description=(
            "Settings warnings logged while the settings module is imported, "
            "before logging is configured."
        ),
        env={"SECRET_KEY": None, "DATABASE_URL": None},
        actions=_SERVE_AND_STOP,
    ),
    ProcessCase(
        id="gp.env.invalid_setting",
        description="A setting that fails validation stops startup.",
        env={"GATEWAY_HOSTED_REASONING_MAX_OUTPUT_TOKENS": "1"},
    ),
    ProcessCase(
        id="gp.role.unset",
        description="No PRELOOP_SERVICE_ROLE: the all-in-one role.",
        env={"PRELOOP_SERVICE_ROLE": None},
        actions=_SERVE_AND_STOP,
        logs="uvicorn",
    ),
    ProcessCase(
        id="gp.role.all",
        description="PRELOOP_SERVICE_ROLE=all.",
        env={"PRELOOP_SERVICE_ROLE": "all"},
        actions=_SERVE_AND_STOP,
        logs="uvicorn",
    ),
    ProcessCase(
        id="gp.role.api",
        description="PRELOOP_SERVICE_ROLE=api.",
        env={"PRELOOP_SERVICE_ROLE": "api"},
        actions=(
            ("request", "GET", "/api/v1/ping"),
            ("request", "GET", "/openai/v1/models"),
            ("signal", "SIGTERM"),
        ),
        logs="uvicorn",
    ),
    ProcessCase(
        id="gp.role.upper",
        description="PRELOOP_SERVICE_ROLE=GATEWAY.",
        env={"PRELOOP_SERVICE_ROLE": "GATEWAY"},
        actions=(
            ("request", "GET", "/api/v1/ping"),
            ("request", "GET", "/openai/v1/models"),
            ("signal", "SIGTERM"),
        ),
    ),
    ProcessCase(
        id="gp.role.unknown",
        description="PRELOOP_SERVICE_ROLE=worker.",
        env={"PRELOOP_SERVICE_ROLE": "worker"},
        actions=(
            ("request", "GET", "/api/v1/ping"),
            ("request", "GET", "/openai/v1/models"),
            ("signal", "SIGTERM"),
        ),
    ),
)

CASES_BY_ID: dict[str, ProcessCase] = {case.id: case for case in CASES}
