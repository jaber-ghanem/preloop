"""Extract the deployment facts the gateway's operators depend on.

A drop-in Rust gateway ships in the same chart and the same Compose file, so
what those render for the gateway is part of the contract: probe paths,
grace periods, the environment it is given, how the proxies in front of it
treat a stream. The extractors keep fields by allowlist. Chart labels,
checksum annotations and the image reference change with every release and
say nothing about behaviour, so they are left out; values of variables whose
names mark them as credentials are reduced to ``<secret>``.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]

from tests.helm.chart_helpers import CHART_DIR, helm_template

REPO_ROOT = Path(__file__).resolve().parents[3]
COMPOSE_FILE = REPO_ROOT / "docker-compose.yml"
DOCKER_NGINX_TEMPLATE = REPO_ROOT / "frontend" / "docker" / "nginx.conf.template"
GATEWAY_LOCATIONS = ("/openai/", "/anthropic/", "/gemini/")

#: Credential-named variables, whose literal values are reduced to
#: ``<secret>``. A token *lifetime* or a key *path* is configuration, not a
#: credential, so names ending in a unit or ``_FILE`` stay visible.
_SECRET_NAME_RE = re.compile(
    r"(SECRET|PASSWORD|TOKEN|_KEY$|API_KEY|PRIVATE)"
    r"(?!.*_(MINUTES|SECONDS|HOURS|DAYS|FILE|PATH)$)"
)


def _env_value(entry: dict[str, Any]) -> Any:
    """One container env entry as data: a literal, or where it comes from."""
    name = str(entry.get("name", ""))
    if "valueFrom" in entry:
        source = entry["valueFrom"]
        if "secretKeyRef" in source:
            ref = source["secretKeyRef"]
            return {"secretKeyRef": {"name": ref.get("name"), "key": ref.get("key")}}
        if "fieldRef" in source:
            return {"fieldRef": source["fieldRef"].get("fieldPath")}
        if "configMapKeyRef" in source:
            ref = source["configMapKeyRef"]
            return {"configMapKeyRef": {"name": ref.get("name"), "key": ref.get("key")}}
        return {"valueFrom": sorted(source)}
    value = entry.get("value")
    if value is not None and _SECRET_NAME_RE.search(name):
        return "<secret>"
    return value


def _documents(rendered: str) -> list[dict[str, Any]]:
    return [doc for doc in yaml.safe_load_all(rendered) if isinstance(doc, dict)]


def _container_facts(container: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": container.get("name"),
        "ports": container.get("ports"),
        "env": {
            str(entry["name"]): _env_value(entry) for entry in container.get("env", [])
        },
        "env_from": container.get("envFrom"),
        "resources": container.get("resources"),
        "liveness_probe": container.get("livenessProbe"),
        "readiness_probe": container.get("readinessProbe"),
        "startup_probe": container.get("startupProbe"),
        "lifecycle": container.get("lifecycle"),
        "security_context": container.get("securityContext"),
        "command": container.get("command"),
        "args": container.get("args"),
    }


def _deployment_facts(document: dict[str, Any]) -> dict[str, Any]:
    spec = document["spec"]
    pod = spec["template"]["spec"]
    return {
        "name": document["metadata"]["name"],
        "replicas": spec.get("replicas"),
        "strategy": spec.get("strategy"),
        "termination_grace_period_seconds": pod.get("terminationGracePeriodSeconds"),
        "pod_security_context": pod.get("securityContext"),
        "containers": [_container_facts(item) for item in pod.get("containers", [])],
        "init_containers": [
            item.get("name") for item in pod.get("initContainers", []) or []
        ],
    }


def _render(template: str, overrides: Iterable[str] = ()) -> list[dict[str, Any]]:
    return _documents(helm_template(template, list(overrides)))


def helm_gateway() -> dict[str, Any]:
    """The gateway Deployment, Service and HPA at default values, and with
    autoscaling and the chart's Ingress switched on."""
    deployment = _render("templates/gateway-deployment.yaml")[0]
    service = _render("templates/gateway-service.yaml")[0]
    scaled = _render("templates/gateway-hpa.yaml", ["gateway.autoscaling.enabled=true"])
    scaled_deployment = _render(
        "templates/gateway-deployment.yaml", ["gateway.autoscaling.enabled=true"]
    )[0]
    ingress = _render("templates/ingress.yaml", ["ingress.enabled=true"])
    gateway_paths: list[dict[str, Any]] = []
    for document in ingress:
        for rule in document.get("spec", {}).get("rules", []):
            for path in rule.get("http", {}).get("paths", []):
                backend = path.get("backend", {}).get("service", {})
                if str(backend.get("name", "")).endswith("-gateway"):
                    gateway_paths.append(
                        {
                            "path": path.get("path"),
                            "path_type": path.get("pathType"),
                            "service": backend.get("name"),
                            "port": backend.get("port"),
                        }
                    )
    return {
        "deployment": _deployment_facts(deployment),
        "service": {
            "name": service["metadata"]["name"],
            "type": service["spec"].get("type"),
            "ports": service["spec"].get("ports"),
        },
        "autoscaling_enabled": {
            "deployment_replicas": scaled_deployment["spec"].get("replicas"),
            "hpa": [
                {
                    "min_replicas": doc["spec"].get("minReplicas"),
                    "max_replicas": doc["spec"].get("maxReplicas"),
                    "metrics": doc["spec"].get("metrics"),
                    "behavior": doc["spec"].get("behavior"),
                }
                for doc in scaled
            ],
        },
        "ingress_gateway_paths": gateway_paths,
    }


_DB_POOL_ENV = re.compile(r"^(DATABASE_|DB_)")


def helm_db_pool() -> dict[str, Any]:
    """The database pool environment the chart gives the gateway pods."""
    deployment = _render("templates/gateway-deployment.yaml")[0]
    containers = deployment["spec"]["template"]["spec"]["containers"]
    env = {
        str(entry["name"]): _env_value(entry)
        for container in containers
        for entry in container.get("env", [])
        if _DB_POOL_ENV.match(str(entry.get("name", "")))
    }
    return {"gateway_env": env}


def _location_blocks(config: str, locations: Iterable[str]) -> dict[str, list[str]]:
    """Each ``location ^~ <prefix>`` block's directives, one per line."""
    blocks: dict[str, list[str]] = {}
    for location in locations:
        match = re.search(rf"location\s+(?:\^~\s+)?{re.escape(location)}\s*\{{", config)
        if match is None:
            blocks[location] = []
            continue
        depth = 0
        start = match.end() - 1
        for index in range(start, len(config)):
            if config[index] == "{":
                depth += 1
            elif config[index] == "}":
                depth -= 1
                if depth == 0:
                    body = config[start + 1 : index]
                    break
        else:  # pragma: no cover - malformed config
            raise AssertionError(f"unterminated location {location}")
        directives = [
            " ".join(line.split())
            for line in body.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        blocks[location] = directives
    return blocks


def nginx_gateway() -> dict[str, Any]:
    """The console nginx routes to the gateway, from the chart and Compose."""
    configmap = _render("templates/configmap-nginx.yaml")[0]
    chart_config = str(configmap["data"]["default.conf.template"])
    compose_config = DOCKER_NGINX_TEMPLATE.read_text(encoding="utf-8")
    return {
        "helm_configmap": _location_blocks(chart_config, GATEWAY_LOCATIONS),
        "compose_template": _location_blocks(compose_config, GATEWAY_LOCATIONS),
    }


def compose_gateway() -> dict[str, Any]:
    """The ``gateway`` service of the development Compose file."""
    services = yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))["services"]
    service = services["gateway"]
    environment = service.get("environment", {})
    if isinstance(environment, list):
        environment = dict(item.split("=", 1) for item in environment)
    return {
        "image": service.get("image"),
        "command": service.get("command"),
        "ports": service.get("ports"),
        "depends_on": service.get("depends_on"),
        "healthcheck": service.get("healthcheck"),
        "stop_grace_period": service.get("stop_grace_period"),
        "environment": {
            str(name): (
                "<secret>"
                if value is not None and _SECRET_NAME_RE.search(str(name))
                else value
            )
            for name, value in sorted(environment.items())
        },
    }


EXTRACTORS: dict[str, Callable[[], dict[str, Any]]] = {
    "helm_gateway": helm_gateway,
    "helm_db_pool": helm_db_pool,
    "nginx_gateway": nginx_gateway,
    "compose_gateway": compose_gateway,
}

#: Extractors that need the ``helm`` binary.
NEEDS_HELM = frozenset({"helm_gateway", "helm_db_pool", "nginx_gateway"})


def extract(name: str) -> dict[str, Any]:
    """Run one extractor by name."""
    assert CHART_DIR.exists(), f"chart not found at {CHART_DIR}"
    return EXTRACTORS[name]()
