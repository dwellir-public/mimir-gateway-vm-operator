import pytest
import yaml

from config_builder import format_backend_url, render_dynamic_config, render_static_config


def test_render_static_config_includes_entrypoint():
    rendered = render_static_config(entrypoint_port=80)
    assert 'address: ":80"' in rendered


def test_render_static_config_serves_metrics_on_loopback_only():
    document = yaml.safe_load(render_static_config(entrypoint_port=80))

    assert document["entryPoints"] == {
        "web": {"address": ":80"},
        "metrics": {"address": "127.0.0.1:8082"},
    }
    assert document["metrics"]["prometheus"] == {
        "entryPoint": "metrics",
        "addServicesLabels": True,
    }


def test_render_static_config_writes_structured_logs_for_alert_rules():
    document = yaml.safe_load(render_static_config(entrypoint_port=80))

    assert document["log"] == {"level": "INFO", "format": "json"}


def test_render_static_config_logs_failed_requests_without_request_contents():
    access_log = yaml.safe_load(render_static_config(entrypoint_port=80))["accessLog"]

    assert access_log["format"] == "json"
    assert access_log["filters"] == {"statusCodes": ["400-599"]}
    assert access_log["fields"]["defaultMode"] == "drop"
    assert access_log["fields"]["headers"] == {"defaultMode": "drop"}
    kept = access_log["fields"]["names"]
    assert set(kept.values()) == {"keep"}
    assert {"ClientHost", "RouterName", "ServiceURL", "DownstreamStatus"} <= set(kept)
    assert not {"RequestPath", "RequestLine", "ClientUsername"} & set(kept)


def test_render_dynamic_config_includes_shared_push_query_and_read_only_ruler_routes():
    rendered = render_dynamic_config(
        route_name="shared",
        backend_urls=["http://10.0.0.10:9009"],
    )
    assert rendered.splitlines()[1:8] == [
        "  routers:",
        "    shared-push:",
        "      entryPoints:",
        "        - web",
        '      rule: "PathPrefix(`/api/v1/push`)"',
        "      service: shared",
        "    shared-query:",
    ]
    assert '      rule: "PathPrefix(`/prometheus/api/v1`)"' in rendered
    assert '      rule: "PathPrefix(`/prometheus/config/v1/rules`) && Method(`GET`)"' in rendered
    assert '      rule: "PathPrefix(`/prometheus`)"' not in rendered
    assert "X-Scope-OrgID" not in rendered


def test_render_dynamic_config_uses_shared_non_tenant_paths():
    rendered = render_dynamic_config(
        route_name="shared",
        backend_urls=["http://10.0.0.10:9009"],
    )
    assert 'rule: "PathPrefix(`/api/v1/push`)"' in rendered
    assert 'rule: "PathPrefix(`/prometheus/api/v1`)"' in rendered
    assert 'rule: "PathPrefix(`/prometheus/config/v1/rules`) && Method(`GET`)"' in rendered
    assert 'rule: "PathPrefix(`/prometheus`)"' not in rendered
    assert "/tenants/" not in rendered


def test_render_dynamic_config_does_not_render_tenant_strip_prefix():
    rendered = render_dynamic_config(
        route_name="shared",
        backend_urls=["http://10.0.0.10:9009"],
    )
    assert "stripPrefix" not in rendered


def test_render_dynamic_config_rejects_empty_backend_urls():
    with pytest.raises(ValueError, match="backend_urls"):
        render_dynamic_config(
            route_name="shared",
            backend_urls=[],
        )


def test_render_dynamic_config_rejects_blank_backend_url_entries():
    with pytest.raises(ValueError, match="backend_urls"):
        render_dynamic_config(
            route_name="shared",
            backend_urls=["http://10.0.0.10:9009", ""],
        )


def test_render_dynamic_config_renders_multiple_backends():
    rendered = render_dynamic_config(
        route_name="shared",
        backend_urls=["http://10.0.0.10:9009", "http://10.0.0.11:9009"],
    )
    assert [line for line in rendered.splitlines() if '          - url: "' in line] == [
        '          - url: "http://10.0.0.10:9009"',
        '          - url: "http://10.0.0.11:9009"',
    ]


def test_render_dynamic_config_probes_backend_readiness():
    rendered = render_dynamic_config(
        route_name="shared",
        backend_urls=["http://10.0.0.10:9009", "http://10.0.0.11:9009"],
    )
    document = yaml.safe_load(rendered)
    load_balancer = document["http"]["services"]["shared"]["loadBalancer"]
    assert load_balancer["healthCheck"] == {
        "path": "/ready",
        "status": 200,
        "interval": "5s",
        "timeout": "2s",
        "followRedirects": False,
    }
    assert load_balancer["servers"] == [
        {"url": "http://10.0.0.10:9009"},
        {"url": "http://10.0.0.11:9009"},
    ]


def test_render_dynamic_config_routes_every_path_to_the_health_checked_service():
    rendered = render_dynamic_config(
        route_name="shared",
        backend_urls=["http://10.0.0.10:9009"],
    )
    document = yaml.safe_load(rendered)
    assert set(document["http"]["services"]) == {"shared"}
    assert {router["service"] for router in document["http"]["routers"].values()} == {"shared"}


def test_render_dynamic_config_retries_transport_failures_on_read_routes_only():
    document = yaml.safe_load(
        render_dynamic_config(route_name="shared", backend_urls=["http://10.0.0.10:9009"])
    )
    routers = document["http"]["routers"]

    assert document["http"]["middlewares"] == {
        "shared-read-retry": {"retry": {"attempts": 3, "initialInterval": "100ms"}}
    }
    assert routers["shared-query"]["middlewares"] == ["shared-read-retry"]
    assert routers["shared-ruler-read"]["middlewares"] == ["shared-read-retry"]
    assert "middlewares" not in routers["shared-push"]


@pytest.mark.parametrize(
    ("field_name", "kwargs"),
    [
        ("route_name", {"route_name": 'relation-7"\n  bad:'}),
        ("backend_urls", {"backend_urls": ["http://10.0.0.10:9009\nbad"]}),
    ],
)
def test_render_dynamic_config_rejects_invalid_interpolated_values(field_name, kwargs):
    call_kwargs = {
        "route_name": "shared",
        "backend_urls": ["http://10.0.0.10:9009"],
    }
    call_kwargs.update(kwargs)
    with pytest.raises(ValueError, match=field_name):
        render_dynamic_config(**call_kwargs)


def test_format_backend_url_brackets_ipv6():
    assert (
        format_backend_url(scheme="http", host="2001:db8::1", port=9009)
        == "http://[2001:db8::1]:9009"
    )
