"""Build the alert rules the gateway ships to its log collector."""

from __future__ import annotations

import json
from pathlib import Path

from charms.dwellir_observability.v0.machine_observability import (
    ObservabilityArtifact,
    encode_artifact,
)

LOKI_RULES_PATH = Path(__file__).parent / "loki_alert_rules" / "mimir_gateway.rules"
LOKI_RULES_ARTIFACT_ID = "mimir-gateway-logs"


def build_alert_artifacts() -> list[ObservabilityArtifact]:
    """Return the bundled Loki alert rules as one deterministic artifact.

    The rules are Loki rules because gateway metrics stored in Mimir would be
    unreachable in the outages these alerts report.
    """
    document = json.loads(LOKI_RULES_PATH.read_text(encoding="utf-8"))
    content = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
    return [
        encode_artifact(
            artifact_type="loki_alert_rules",
            artifact_id=LOKI_RULES_ARTIFACT_ID,
            content=content,
        )
    ]
