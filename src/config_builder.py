"""Traefik configuration rendering helpers for the Mimir gateway charm."""

import re
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlparse

TRAEFIK_CONFIG_DIR = Path("/etc/traefik")
TRAEFIK_DYNAMIC_DIR = TRAEFIK_CONFIG_DIR / "dynamic"
TRAEFIK_STATIC_CONFIG_PATH = TRAEFIK_CONFIG_DIR / "traefik.yml"
TRAEFIK_SYSTEMD_UNIT_PATH = Path("/etc/systemd/system/traefik.service")
_ROUTE_NAME_PATTERN = re.compile(r"^[0-9A-Za-z-]+$")

# Juju relation data only says which members exist. Traefik probes each member's
# Mimir readiness endpoint and routes to the ones that currently answer 200, so a
# failed member stops receiving traffic without any charm hook having to run.
BACKEND_READINESS_PATH = "/ready"
BACKEND_READINESS_INTERVAL = "5s"
BACKEND_READINESS_TIMEOUT = "2s"


def render_static_config(*, entrypoint_port: int) -> str:
    """Render the static Traefik configuration."""
    return "\n".join(
        [
            "entryPoints:",
            "  web:",
            f'    address: ":{entrypoint_port}"',
            "",
            "providers:",
            "  file:",
            f"    directory: {TRAEFIK_DYNAMIC_DIR}",
            "    watch: true",
            "",
            "api:",
            "  dashboard: false",
            "",
            "log:",
            "  level: INFO",
            "",
        ]
    )


def _validate_route_name(route_name: str) -> str:
    if not _ROUTE_NAME_PATTERN.fullmatch(route_name):
        raise ValueError("route_name must contain only letters, digits, and hyphens")
    return route_name


def _validate_backend_urls(backend_urls: list[str]) -> list[str]:
    if not backend_urls:
        raise ValueError("backend_urls must not be empty")

    validated_urls = []
    for backend_url in backend_urls:
        if not backend_url or backend_url != backend_url.strip():
            raise ValueError("backend_urls must contain non-empty absolute URLs")
        if any(char in backend_url for char in {'"', "'", "\n", "\r", "\t", " "}):
            raise ValueError("backend_urls must contain non-empty absolute URLs")

        parsed = urlparse(backend_url)
        try:
            port = parsed.port
        except ValueError as exc:
            raise ValueError("backend_urls must contain non-empty absolute URLs") from exc
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or port is None
            or parsed.username is not None
            or parsed.password is not None
            or parsed.params
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
        ):
            raise ValueError("backend_urls must contain non-empty absolute URLs")
        validated_urls.append(backend_url)
    return validated_urls


def render_dynamic_config(
    *,
    route_name: str,
    backend_urls: list[str],
) -> str:
    """Render the dynamic Traefik routes and their readiness-checked backend service."""
    route_name = _validate_route_name(route_name)
    backend_urls = _validate_backend_urls(backend_urls)

    lines = [
        "http:",
        "  routers:",
        f"    {route_name}-push:",
        "      entryPoints:",
        "        - web",
        '      rule: "PathPrefix(`/api/v1/push`)"',
        f"      service: {route_name}",
        f"    {route_name}-query:",
        "      entryPoints:",
        "        - web",
        '      rule: "PathPrefix(`/prometheus/api/v1`)"',
        f"      service: {route_name}",
        f"    {route_name}-ruler-read:",
        "      entryPoints:",
        "        - web",
        '      rule: "PathPrefix(`/prometheus/config/v1/rules`) && Method(`GET`)"',
        f"      service: {route_name}",
        "",
        "  services:",
        f"    {route_name}:",
        "      loadBalancer:",
        "        passHostHeader: true",
        "        healthCheck:",
        f"          path: {BACKEND_READINESS_PATH}",
        "          status: 200",
        f"          interval: {BACKEND_READINESS_INTERVAL}",
        f"          timeout: {BACKEND_READINESS_TIMEOUT}",
        "          followRedirects: false",
        "        servers:",
    ]
    for url in backend_urls:
        lines.append(f'          - url: "{url}"')
    lines.append("")
    return "\n".join(lines)


def format_backend_url(*, scheme: str, host: str, port: int) -> str:
    """Build a backend URL, bracketing IPv6 literals when needed."""
    try:
        ip = ip_address(host)
    except ValueError:
        netloc = f"{host}:{port}"
    else:
        if ip.version == 6:
            netloc = f"[{ip.compressed}]:{port}"
        else:
            netloc = f"{ip.compressed}:{port}"
    return f"{scheme}://{netloc}"


def render_systemd_unit() -> str:
    """Render the Traefik systemd unit file."""
    return "\n".join(
        [
            "[Unit]",
            "Description=Traefik",
            "Documentation=https://doc.traefik.io/traefik/",
            "After=network-online.target",
            "Wants=network-online.target",
            "",
            "[Service]",
            "Type=simple",
            f"ExecStart=/usr/local/bin/traefik --configFile={TRAEFIK_STATIC_CONFIG_PATH}",
            "Restart=always",
            "RestartSec=2",
            "",
            "[Install]",
            "WantedBy=multi-user.target",
            "",
        ]
    )
