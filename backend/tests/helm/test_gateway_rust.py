"""Guards for the Rust gateway topology in the gateway pod (gateway.rust)."""

from __future__ import annotations

from typing import Any, Dict, List

import yaml

from tests.helm.chart_helpers import helm_template, helm_template_all, load_values

TEMPLATE = "templates/gateway-deployment.yaml"
RUST_ON = ["gateway.rust.enabled=true"]


def _pod(rendered: str) -> Dict[str, Any]:
    docs = [doc for doc in yaml.safe_load_all(rendered) if doc]
    assert len(docs) == 1
    pod: Dict[str, Any] = docs[0]["spec"]["template"]["spec"]
    return pod


def _env(container: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {item["name"]: item for item in container["env"]}


def _ports(container: Dict[str, Any]) -> List[int]:
    return [port["containerPort"] for port in container.get("ports") or []]


def test_rust_is_off_by_default() -> None:
    assert load_values()["gateway"]["rust"]["enabled"] is False
    pod = _pod(helm_template(TEMPLATE))
    assert "initContainers" not in pod
    (python,) = pod["containers"]
    env = _env(python)
    assert env["HOST"]["value"] == "0.0.0.0"
    assert env["PORT"]["value"] == "8000"
    assert "PRELOOP_GATEWAY_BACKEND_URL" not in env
    assert "command" not in python
    assert _ports(python) == [8000]
    assert python["lifecycle"]["preStop"]["exec"]["command"] == ["sleep", "10"]
    assert python["livenessProbe"]["httpGet"]["port"] == 8000
    assert python["readinessProbe"]["httpGet"]["port"] == 8000


def test_python_runs_as_a_loopback_native_sidecar() -> None:
    pod = _pod(helm_template(TEMPLATE, RUST_ON))
    (python,) = pod["initContainers"]
    assert python["restartPolicy"] == "Always"
    env = _env(python)
    assert env["HOST"]["value"] == "127.0.0.1"
    assert env["PORT"]["value"] == "8001"
    assert "PRELOOP_GATEWAY_BACKEND_URL" not in env
    # Nothing outside the pod can reach the Python port.
    assert _ports(python) == []
    # Rust starts only once Python answers; Python is not delayed on stop.
    assert python["startupProbe"]["httpGet"] == {"path": "/api/v1/ping", "port": 8001}
    assert python["readinessProbe"]["httpGet"]["port"] == 8001
    assert python["livenessProbe"]["httpGet"]["port"] == 8001
    assert "lifecycle" not in python
    assert python["resources"] == load_values()["gateway"]["resources"]


def test_rust_takes_the_gateway_port_probes_and_drain() -> None:
    pod = _pod(helm_template(TEMPLATE, RUST_ON))
    (rust,) = pod["containers"]
    (python,) = pod["initContainers"]
    assert rust["name"] == "gateway"
    assert rust["command"] == ["/usr/local/bin/preloop-gateway"]
    assert rust["image"] == python["image"]
    assert _ports(rust) == [8000]
    env = _env(rust)
    assert env["HOST"]["value"] == "0.0.0.0"
    assert env["PORT"]["value"] == "8000"
    assert env["PRELOOP_GATEWAY_BACKEND_URL"]["value"] == "http://127.0.0.1:8001"
    assert rust["lifecycle"]["preStop"]["exec"]["command"] == ["sleep", "10"]
    assert rust["livenessProbe"]["httpGet"] == {"path": "/api/v1/ping", "port": 8000}
    assert rust["readinessProbe"]["httpGet"] == {
        "path": "/api/v1/health",
        "port": 8000,
    }
    assert rust["resources"] == load_values()["gateway"]["rust"]["resources"]


def test_both_containers_get_the_same_settings() -> None:
    """The internal key is an HMAC of SECRET_KEY: both sides must read one value."""
    overrides = RUST_ON + [
        "extraEnv[0].name=FORWARDED_ALLOW_IPS",
        "extraEnv[0].value=10.0.0.0/8",
        "extraEnvFrom[0].secretRef.name=gateway-extra",
    ]
    pod = _pod(helm_template(TEMPLATE, overrides))
    (rust,) = pod["containers"]
    (python,) = pod["initContainers"]
    rust_env, python_env = _env(rust), _env(python)
    differ = {
        "HOST",
        "PORT",
        "PRELOOP_GATEWAY_BACKEND_URL",
        "PRELOOP_GATEWAY_NATIVE_ROUTES",
    }
    assert set(rust_env) - differ == set(python_env) - differ
    for name in set(python_env) - differ:
        assert rust_env[name] == python_env[name], name
    assert rust_env["SECRET_KEY"]["valueFrom"]["secretKeyRef"]["key"] == "jwt-secret"
    assert rust_env["FORWARDED_ALLOW_IPS"]["value"] == "10.0.0.0/8"
    assert rust["envFrom"] == python["envFrom"]


def test_backend_port_is_configurable() -> None:
    pod = _pod(helm_template(TEMPLATE, RUST_ON + ["gateway.rust.backendPort=9100"]))
    (rust,) = pod["containers"]
    (python,) = pod["initContainers"]
    assert _env(python)["PORT"]["value"] == "9100"
    assert python["startupProbe"]["httpGet"]["port"] == 9100
    assert _env(rust)["PRELOOP_GATEWAY_BACKEND_URL"]["value"] == "http://127.0.0.1:9100"


def test_native_routes_are_off_unless_named() -> None:
    """Rust forwards everything until an operator names route groups."""
    assert load_values()["gateway"]["rust"]["nativeRoutes"] == ""
    (rust,) = _pod(helm_template(TEMPLATE, RUST_ON))["containers"]
    assert "PRELOOP_GATEWAY_NATIVE_ROUTES" not in _env(rust)
    pod = _pod(helm_template(TEMPLATE, RUST_ON + ["gateway.rust.nativeRoutes=models"]))
    (rust,) = pod["containers"]
    (python,) = pod["initContainers"]
    assert _env(rust)["PRELOOP_GATEWAY_NATIVE_ROUTES"]["value"] == "models"
    assert "PRELOOP_GATEWAY_NATIVE_ROUTES" not in _env(python)


def test_service_still_targets_the_gateway_port() -> None:
    docs = [doc for doc in yaml.safe_load_all(helm_template_all(RUST_ON)) if doc]
    service = next(
        doc
        for doc in docs
        if doc["kind"] == "Service" and doc["metadata"]["name"].endswith("-gateway")
    )
    assert [port["targetPort"] for port in service["spec"]["ports"]] == [8000]
    rendered = yaml.safe_dump_all(
        [doc for doc in docs if doc["kind"] in ("Service", "Ingress")]
    )
    assert "8001" not in rendered


def test_ci_previews_run_rust() -> None:
    pod = _pod(helm_template(TEMPLATE, values_files=["values-ci.yaml"]))
    assert [c["name"] for c in pod["containers"]] == ["gateway"]
    assert pod["initContainers"][0]["restartPolicy"] == "Always"
