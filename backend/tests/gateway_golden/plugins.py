"""A stub extension plugin, built from a fixture's ``seed.plugin`` block.

Everything the gateway hands an extension is exercised here through the real
seams: services from ``Plugin.get_services``, account hooks registered in
``on_gateway_startup`` (as an extension does in a gateway-only process),
``get_dependencies`` overrides and ``get_middlewares`` guards, both applied
by ``create_app``. The block names behaviours, never code, so a replayer in
another language can build the same stub from the fixture alone.

Every call the gateway makes into the stub is appended to one log, with the
method, the arguments that make up the contract (the model's alias, never
the model object; the keys of the kwargs core hands to LiteLLM, never their
values) and what the stub answered. The ``plugin_calls`` observation records
that log.

``seed.plugin`` keys:

``role``
    ``gateway`` runs the case on a gateway-role app whose lifespan starts and
    stops the plugins itself; lifecycle calls are logged. Absent, the shared
    all-role test app is used and the harness runs ``startup_gateway`` and
    ``shutdown_gateway`` around the case.
``plugins``
    Extra lifecycle-only plugins, in registration order, registered after
    the stub. ``fail_startup`` names the one whose ``on_gateway_startup``
    raises.
``services``
    ``hosted_spend``: ``{"prepare": mode, "prepare_native": mode,
    "guard_unmetered": mode, "selectable": bool}`` with mode ``pass``,
    ``refuse_tariff`` (the terminal 503 core builds with
    ``hosted_tariff_unconfigured_error``), ``tariff_from_meta`` (refuse as
    ``refuse_tariff`` unless the model's ``meta_data.hosted_metering``
    names every price, read as the billing plugin reads it) or
    ``refuse_credit`` (a 402).
    ``entitlement_enforcement``: ``enforce``, ``waive`` or ``raise``.
    ``session_title_scheduler``: ``record``.
    ``analysis_model_authorizer``: ``allow`` or ``deny`` (a 402).
``hooks``
    ``authorizer``: ``{"deny": [alias, ...]}`` (H4).
    ``budget_extension``: ``{"extra_policy": {"period": ...,
    "hard_limit_usd": ...}}`` (H5).
    ``halt_ancestry``: scopes reported halted (H6).
    ``billing_account``: ``unknown``, an account id with no subscription
    (H7).
``dependencies``
    ``get_budget_enforcer``: ``record`` (wraps the core enforcer) or
    ``deny_budget`` (raises the legacy 403 budget denial).
``middleware``
    ``record`` or ``deny`` (403 on gateway paths before any route).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from preloop.plugins.account_hooks import BudgetExtension, HaltAncestry
from preloop.plugins.base import Plugin, PluginManager, PluginMetadata

#: Name the stub registers under; extra lifecycle plugins use their own.
STUB_NAME = "golden-stub"

#: The account id the H7 ``unknown`` resolver answers: no account, so no
#: subscription.
UNKNOWN_BILLING_ACCOUNT = "00000000-0000-4000-8000-0000000000b7"

#: Fixed id for the H5 extra policy, which is never stored.
EXTRA_POLICY_ID = "00000000-0000-4000-8000-0000000000b5"

#: What a refusing hosted meter and analysis authorizer say.
CREDIT_MESSAGE = "Hosted credit exhausted; add credit or use your own provider key."
ANALYSIS_DENIED = "Session analysis on hosted models needs a paid plan."
MIDDLEWARE_DENIED = "Blocked by the golden plugin's request guard."
BUDGET_OVERRIDE_DENIED = "Model gateway budget exceeded for this team."
STARTUP_FAILURE = "required gateway governance unavailable"


def model_alias(model: Any) -> Any:
    """Name a model in the log by its gateway alias, as a client would."""
    meta = getattr(model, "meta_data", None)
    gateway = meta.get("gateway") if isinstance(meta, dict) else None
    alias = gateway.get("model_alias") if isinstance(gateway, dict) else None
    return alias or getattr(model, "model_identifier", None)


@dataclass
class Installation:
    """One case's plugin manager, its stub and the shared call log."""

    spec: dict[str, Any]
    manager: PluginManager
    log: list[dict[str, Any]] = field(default_factory=list)

    @property
    def gateway_role(self) -> bool:
        """Whether the case runs on a gateway-role app."""
        return self.spec.get("role") == "gateway"


_active: Installation | None = None


def active() -> Installation | None:
    """Return the installation for the running case, if it declared one."""
    return _active


def install(spec: dict[str, Any], monkeypatch: Any) -> Installation:
    """Build the case's plugin manager and make it the process singleton.

    ``preloop.plugins.base._plugin_manager`` is the one place every caller
    reaches, whether it looks ``get_plugin_manager`` up per call or bound it
    at import. The builtin plugin is discovered first, as in production;
    the proprietary package never is.
    """
    global _active
    import preloop.plugins.base as plugin_base

    manager = PluginManager()
    manager.discover_plugins("preloop.plugins.builtin")
    installation = Installation(spec=spec, manager=manager)
    manager.register_plugin(GoldenStubPlugin(installation))
    for name in spec.get("plugins") or []:
        manager.register_plugin(
            LifecyclePlugin(name, installation, fail=name == spec.get("fail_startup"))
        )
    monkeypatch.setattr(plugin_base, "_plugin_manager", manager)
    _active = installation
    return installation


def uninstall() -> None:
    """Forget the running case's installation."""
    global _active
    _active = None


class LifecyclePlugin(Plugin):
    """A plugin that only logs its gateway lifecycle."""

    def __init__(
        self, name: str, installation: Installation, *, fail: bool = False
    ) -> None:
        """Log into ``installation``; raise on startup when ``fail``."""
        self._name = name
        self._installation = installation
        self._fail = fail

    @property
    def metadata(self) -> PluginMetadata:
        """Name the plugin."""
        return PluginMetadata(self._name, "1", "golden corpus", "Lifecycle stub")

    async def on_gateway_startup(self) -> None:
        """Log, then fail if asked to."""
        self._lifecycle("on_gateway_startup")
        if self._fail:
            raise RuntimeError(STARTUP_FAILURE)

    async def on_gateway_shutdown(self) -> None:
        """Log."""
        self._lifecycle("on_gateway_shutdown")

    def _lifecycle(self, call: str) -> None:
        if self._installation.gateway_role:
            self._installation.log.append({"call": call, "plugin": self._name})


class GoldenStubPlugin(LifecyclePlugin):
    """The case's extension: services, hooks, overrides and middleware."""

    def __init__(self, installation: Installation) -> None:
        """Build every piece the spec names, logging into ``installation``."""
        super().__init__(
            STUB_NAME,
            installation,
            fail=installation.spec.get("fail_startup") == STUB_NAME,
        )
        self._spec = installation.spec
        self._log = installation.log

    def get_services(self) -> dict[str, Any]:
        """Return the services the spec names."""
        specs = self._spec.get("services") or {}
        services: dict[str, Any] = {}
        if "hosted_spend" in specs:
            services["hosted_spend"] = HostedSpendStub(specs["hosted_spend"], self._log)
        if "entitlement_enforcement" in specs:
            services["entitlement_enforcement"] = _entitlement(
                specs["entitlement_enforcement"], self._log
            )
        if "session_title_scheduler" in specs:
            services["session_title_scheduler"] = _title_scheduler(self._log)
        if "analysis_model_authorizer" in specs:
            services["analysis_model_authorizer"] = _analysis_authorizer(
                specs["analysis_model_authorizer"], self._log
            )
        return services

    def get_dependencies(self) -> dict[Any, Any]:
        """Return the dependency overrides the spec names."""
        mode = (self._spec.get("dependencies") or {}).get("get_budget_enforcer")
        if mode is None:
            return {}
        from preloop.api.deps import get_budget_enforcer

        return {get_budget_enforcer: _budget_enforcer(mode, self._log)}

    def get_middlewares(self) -> list[type]:
        """Return the request guard the spec names."""
        mode = self._spec.get("middleware")
        return [] if mode is None else [_middleware(mode, self._log)]

    async def on_gateway_startup(self) -> None:
        """Register the account hooks, as an extension does at gateway start."""
        await super().on_gateway_startup()
        from preloop.plugins import account_hooks

        hooks = self._spec.get("hooks") or {}
        if "authorizer" in hooks:
            account_hooks.register_authorizer(
                _authorizer(hooks["authorizer"], self._log)
            )
        if "budget_extension" in hooks:
            account_hooks.register_budget_extension(
                _BudgetExtension(hooks["budget_extension"], self._log)
            )
        if "halt_ancestry" in hooks:
            account_hooks.register_halt_ancestry(
                _HaltAncestry(list(hooks["halt_ancestry"]), self._log)
            )
        if "billing_account" in hooks:
            account_hooks.register_billing_account_resolver(
                _billing_resolver(hooks["billing_account"], self._log)
            )

    async def on_gateway_shutdown(self) -> None:
        """Unregister the hooks."""
        await super().on_gateway_shutdown()
        from preloop.plugins import account_hooks

        account_hooks.reset_account_hooks()


# ---------------------------------------------------------------------------
# hosted_spend (matrix G8, E7)
# ---------------------------------------------------------------------------


def _refusal(mode: str, model: Any) -> Exception | None:
    """Build what a refusing meter raises, or ``None`` to let the call run."""
    from preloop.services.hosted_spend_guard import hosted_tariff_unconfigured_error
    from preloop.services.model_gateway_errors import ModelGatewayAPIError

    if mode == "pass":
        return None
    if mode == "refuse_tariff":
        return hosted_tariff_unconfigured_error(model)
    if mode == "tariff_from_meta":
        # The tariff check the billing plugin makes, through the reader core
        # ships for reservation recovery: the model's ``hosted_metering``
        # must name every price, or the call is refused as unconfigured.
        from preloop.services.hosted_reservation_recovery import tariff_for

        try:
            tariff_for(model)
        except ValueError:
            return hosted_tariff_unconfigured_error(model)
        return None
    if mode == "refuse_credit":
        return ModelGatewayAPIError(
            provider="openai",
            status_code=402,
            message=CREDIT_MESSAGE,
            code="hosted_credit_exhausted",
        )
    raise ValueError(f"unknown hosted_spend mode {mode!r}")


class _MeteredCall:
    """What ``prepare`` and ``prepare_native`` hand back to core."""

    def __init__(self, kind: str, log: list[dict[str, Any]]) -> None:
        self._kind = kind
        self._log = log

    def invoke(self, fn: Callable[[], Any], *, stream: bool = False) -> Any:
        """Run the upstream call core passes in."""
        self._log.append({"call": f"{self._kind}.invoke", "stream": stream})
        return fn()

    def observe(
        self, response: Any, *, stream: bool = False, terminal: bool = False
    ) -> None:
        """Record a streamed response object core reports."""
        status = response.get("status") if isinstance(response, dict) else None
        self._log.append(
            {
                "call": f"{self._kind}.observe",
                "stream": stream,
                "terminal": terminal,
                "response_status": status,
            }
        )

    def finish(self) -> None:
        """Settle the call."""
        self._log.append({"call": f"{self._kind}.finish"})


class HostedSpendStub:
    """The hosted-metering service core calls on every upstream dispatch."""

    def __init__(self, spec: dict[str, Any], log: list[dict[str, Any]]) -> None:
        """Answer each entry point as ``spec`` says."""
        self._spec = spec
        self._log = log

    def prepare(
        self,
        db: Any,
        *,
        account_id: Any,
        model: Any,
        kwargs: dict[str, Any],
        owns_session: bool,
    ) -> _MeteredCall:
        """Meter one LiteLLM call, or refuse it."""
        mode = self._spec.get("prepare", "pass")
        self._log.append(
            {
                "call": "prepare",
                "account_id": str(account_id),
                "model": model_alias(model),
                "kwargs_keys": sorted(kwargs),
                "kwargs_model": kwargs.get("model"),
                "owns_session": owns_session,
                "answer": mode,
            }
        )
        refusal = _refusal(mode, model)
        if refusal is not None:
            raise refusal
        return _MeteredCall("prepare", self._log)

    def prepare_native(
        self,
        db: Any,
        *,
        account_id: Any,
        model: Any,
        body: Any,
        url: str,
        owns_session: bool,
    ) -> _MeteredCall:
        """Meter one native Responses call, or refuse it."""
        mode = self._spec.get("prepare_native", "pass")
        self._log.append(
            {
                "call": "prepare_native",
                "account_id": str(account_id),
                "model": model_alias(model),
                "body_model": body.get("model") if isinstance(body, dict) else None,
                "url": url,
                "owns_session": owns_session,
                "answer": mode,
            }
        )
        refusal = _refusal(mode, model)
        if refusal is not None:
            raise refusal
        return _MeteredCall("prepare_native", self._log)

    def guard_unmetered(self, model: Any) -> None:
        """Refuse a hosted model on a path core cannot meter, or let it pass."""
        mode = self._spec.get("guard_unmetered", "pass")
        self._log.append(
            {"call": "guard_unmetered", "model": model_alias(model), "answer": mode}
        )
        refusal = _refusal(mode, model)
        if refusal is not None:
            raise refusal

    def selectable(self, model: Any) -> bool:
        """Say whether a hosted model may be offered for picking."""
        answer = bool(self._spec.get("selectable", True))
        self._log.append(
            {"call": "selectable", "model": model_alias(model), "answer": answer}
        )
        return answer

    def initialize_new_account(self, db: Any, *, account_id: Any) -> None:
        """Accept a new account.

        Not logged: the fixture user's account is created after the stub is
        installed, so every case would otherwise log a call no request made.
        """


# ---------------------------------------------------------------------------
# entitlement_enforcement, session_title_scheduler, analysis_model_authorizer
# ---------------------------------------------------------------------------


def _entitlement(mode: str, log: list[dict[str, Any]]) -> Callable[[Any], bool]:
    def entitlement_enforcement(account_id: Any) -> bool:
        log.append(
            {
                "call": "entitlement_enforcement",
                "account_id": str(account_id),
                "answer": mode,
            }
        )
        if mode == "raise":
            raise RuntimeError("billing service unavailable")
        if mode not in {"enforce", "waive"}:
            raise ValueError(f"unknown entitlement mode {mode!r}")
        return mode == "enforce"

    return entitlement_enforcement


def _title_scheduler(log: list[dict[str, Any]]) -> Callable[..., None]:
    def session_title_scheduler(*, account_id: Any, session_ids: list[Any]) -> None:
        log.append(
            {
                "call": "session_title_scheduler",
                "account_id": str(account_id),
                "session_ids": [str(s) for s in session_ids],
            }
        )

    return session_title_scheduler


def _analysis_authorizer(mode: str, log: list[dict[str, Any]]) -> Callable[..., None]:
    def analysis_model_authorizer(
        db: Any, *, account: Any, ai_model: Any, feature: str
    ) -> None:
        log.append(
            {
                "call": "analysis_model_authorizer",
                "account_id": str(account.id),
                "model": model_alias(ai_model),
                "feature": feature,
                "answer": mode,
            }
        )
        if mode == "deny":
            from fastapi import HTTPException

            raise HTTPException(
                status_code=402,
                detail={"code": "upgrade_required", "message": ANALYSIS_DENIED},
            )

    return analysis_model_authorizer


# ---------------------------------------------------------------------------
# Account hooks H4-H7
# ---------------------------------------------------------------------------


def _authorizer(spec: dict[str, Any], log: list[dict[str, Any]]) -> Callable:
    from preloop.plugins.account_hooks import ALLOW, Decision

    denied = set(spec.get("deny") or [])

    def authorize(ctx: Any, action: str, resource: Any) -> Any:
        alias = model_alias(resource)
        decision = (
            Decision(
                "deny",
                rule_ids=("golden-deny-model",),
                reason="Denied by the golden authorizer.",
            )
            if alias in denied
            else ALLOW
        )
        log.append(
            {
                "call": "authorize",
                "account_id": str(ctx.account_id),
                "action": action,
                "resource": alias,
                "answer": decision.effect,
            }
        )
        return decision

    return authorize


class _BudgetExtension(BudgetExtension):
    """H5: one extra policy on the request's own account, no extra buckets."""

    def __init__(self, spec: dict[str, Any], log: list[dict[str, Any]]) -> None:
        self._policy = spec.get("extra_policy")
        self._log = log

    def extra_policies(
        self,
        db: Any,
        *,
        account_id: Any,
        auth_context: Any,
        ai_model: Any,
        model_alias: Any,
    ) -> list[Any]:
        from uuid import UUID

        from preloop.models import models

        self._log.append(
            {
                "call": "extra_policies",
                "account_id": str(account_id),
                "model_alias": model_alias,
            }
        )
        if not self._policy:
            return []
        return [
            models.BudgetPolicy(
                id=UUID(EXTRA_POLICY_ID),
                account_id=account_id,
                subject_type="account",
                subject_id=None,
                model_alias=None,
                period=models.BudgetPeriod(self._policy["period"]),
                hard_limit_usd=float(self._policy["hard_limit_usd"]),
                soft_limit_usd=None,
                notify_on_soft=False,
            )
        ]

    def extra_spend_scopes(
        self,
        db: Any,
        *,
        account_id: Any,
        subject_scopes: Any,
        model_alias: Any,
    ) -> list[Any]:
        self._log.append(
            {
                "call": "extra_spend_scopes",
                "account_id": str(account_id),
                "model_alias": model_alias,
            }
        )
        return []


class _HaltAncestry(HaltAncestry):
    """H6: report scopes halted on an ancestor the core cannot see."""

    def __init__(self, scopes: list[str], log: list[dict[str, Any]]) -> None:
        self._scopes = scopes
        self._log = log

    def extra_halted_scopes(self, db: Any, account_id: Any) -> list[str]:
        self._log.append(
            {
                "call": "extra_halted_scopes",
                "account_id": str(account_id),
                "answer": list(self._scopes),
            }
        )
        return list(self._scopes)


def _billing_resolver(mode: str, log: list[dict[str, Any]]) -> Callable:
    if mode != "unknown":
        raise ValueError(f"unknown billing_account mode {mode!r}")

    def resolve(db: Any, account_id: Any) -> str:
        log.append(
            {
                "call": "billing_account",
                "account_id": str(account_id),
                "answer": UNKNOWN_BILLING_ACCOUNT,
            }
        )
        return UNKNOWN_BILLING_ACCOUNT

    return resolve


# ---------------------------------------------------------------------------
# Dependency override and middleware (matrix E1, G10)
# ---------------------------------------------------------------------------


def _budget_enforcer(mode: str, log: list[dict[str, Any]]) -> Callable[[], Any]:
    from preloop.services.model_gateway_budget_enforcer import (
        ModelGatewayBudgetEnforcer,
    )
    from preloop.services.model_gateway_errors import ModelGatewayAPIError

    class GoldenBudgetEnforcer:
        def __init__(self) -> None:
            self._core = ModelGatewayBudgetEnforcer()

        def enforce_or_raise(
            self, db: Any, auth_context: Any, ai_model: Any, payload: Any
        ) -> Any:
            log.append(
                {
                    "call": "enforce_or_raise",
                    "account_id": str(auth_context.account_id),
                    "model": model_alias(ai_model),
                    "answer": mode,
                }
            )
            if mode == "deny_budget":
                raise ModelGatewayAPIError(
                    provider="openai",
                    status_code=403,
                    message=BUDGET_OVERRIDE_DENIED,
                )
            if mode != "record":
                raise ValueError(f"unknown get_budget_enforcer mode {mode!r}")
            return self._core.enforce_or_raise(db, auth_context, ai_model, payload)

    def get_budget_enforcer() -> Any:
        return GoldenBudgetEnforcer()

    return get_budget_enforcer


def _middleware(mode: str, log: list[dict[str, Any]]) -> type:
    if mode not in {"record", "deny"}:
        raise ValueError(f"unknown middleware mode {mode!r}")

    class GoldenRequestGuard:
        def __init__(self, app: Any) -> None:
            self.app = app

        async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
            if scope.get("type") != "http":
                await self.app(scope, receive, send)
                return
            entry: dict[str, Any] = {
                "call": "middleware",
                "method": scope.get("method"),
                "path": scope.get("path"),
                "answer": mode,
            }
            log.append(entry)
            if mode == "deny" and str(scope.get("path", "")).startswith("/openai/"):
                from starlette.responses import JSONResponse

                response = JSONResponse({"detail": MIDDLEWARE_DENIED}, status_code=403)
                await response(scope, receive, send)
                return

            async def observed_send(message: Any) -> None:
                if message.get("type") == "http.response.start":
                    entry["response_status"] = message.get("status")
                await send(message)

            await self.app(scope, receive, observed_send)

    return GoldenRequestGuard
