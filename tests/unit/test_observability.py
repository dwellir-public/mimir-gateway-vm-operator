import json

from charms.dwellir_observability.v0.machine_observability import decode_artifact

from observability import LOKI_RULES_PATH, build_alert_artifacts


def _rules() -> dict[str, dict]:
    (artifact,) = build_alert_artifacts()
    document = json.loads(decode_artifact(artifact))
    return {rule["alert"]: rule for group in document["groups"] for rule in group["rules"]}


def test_artifact_is_the_bundled_loki_rule_file_and_deterministic():
    (artifact,) = build_alert_artifacts()

    assert artifact.artifact_type == "loki_alert_rules"
    assert artifact.artifact_id == "mimir-gateway-logs"
    assert json.loads(decode_artifact(artifact)) == json.loads(LOKI_RULES_PATH.read_text())
    assert build_alert_artifacts() == [artifact]


def test_rules_cover_excluded_member_total_outage_and_server_errors():
    rules = _rules()

    assert set(rules) == {
        "MimirGatewayBackendNotReady",
        "MimirGatewayNoReadyBackends",
        "MimirGatewayServerErrors",
    }
    assert rules["MimirGatewayBackendNotReady"]["labels"] == {"severity": "warning"}
    assert rules["MimirGatewayNoReadyBackends"]["labels"] == {"severity": "critical"}
    assert "targetURL" in rules["MimirGatewayBackendNotReady"]["expr"]


def test_every_rule_is_scoped_to_the_gateway_and_explains_itself():
    for rule in _rules().values():
        assert "{%%juju_topology%%}" in rule["expr"]
        assert set(rule) == {"alert", "expr", "for", "labels", "annotations"}
        assert rule["annotations"]["summary"].startswith("[GRA-0027] ")
        assert rule["annotations"]["description"]
        assert rule["annotations"]["runbook_url"] == (
            "https://docs.internal.dwellir.com/docs/operations/grafana_alert_runbooks/"
            "gra_0027_mimir_gateway_backend_health"
        )
