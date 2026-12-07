"""Backend readiness as observed by Traefik's own health checks."""

from __future__ import annotations

import re
from dataclasses import dataclass

_SERVER_UP_PATTERN = re.compile(
    r"^traefik_service_server_up\{(?P<labels>[^}]*)\}\s+(?P<value>\S+)\s*$", re.MULTILINE
)
_LABEL_PATTERN = re.compile(r'(?P<name>[A-Za-z_][A-Za-z0-9_]*)="(?P<value>(?:[^"\\]|\\.)*)"')


@dataclass(frozen=True)
class BackendReadiness:
    """How many configured backends Traefik currently routes to."""

    configured: int
    ready: int


def parse_server_up(metrics_text: str, *, service: str) -> dict[str, bool]:
    """Return each backend URL's readiness for one Traefik service."""
    readiness: dict[str, bool] = {}
    for match in _SERVER_UP_PATTERN.finditer(metrics_text):
        labels = {
            label["name"]: label["value"] for label in _LABEL_PATTERN.finditer(match["labels"])
        }
        if labels.get("service") != service or "url" not in labels:
            continue
        try:
            readiness[labels["url"]] = float(match["value"]) == 1
        except ValueError:
            continue
    return readiness


def summarize(
    metrics_text: str | None, *, service: str, backend_urls: list[str]
) -> BackendReadiness | None:
    """Count ready backends, or return None when Traefik has not reported them all.

    Traefik reports a backend only after it has loaded the route file and probed
    the backend, so a just-changed backend list is unknown, not unhealthy.
    """
    if metrics_text is None:
        return None
    readiness = parse_server_up(metrics_text, service=service)
    if not backend_urls or any(url not in readiness for url in backend_urls):
        return None
    return BackendReadiness(
        configured=len(backend_urls),
        ready=sum(readiness[url] for url in backend_urls),
    )
