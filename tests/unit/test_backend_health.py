from backend_health import BackendReadiness, parse_server_up, summarize

METRICS = """\
# HELP traefik_service_server_up service server is up, described by gauge value of 0 or 1.
# TYPE traefik_service_server_up gauge
traefik_service_server_up{service="mimir@file",url="http://10.0.0.10:9009"} 1
traefik_service_server_up{service="mimir@file",url="http://10.0.0.11:9009"} 0
traefik_service_server_up{service="mimir@file",url="http://[fd42::1]:9009"} 1
traefik_service_server_up{service="other@file",url="http://10.0.0.99:9009"} 1
traefik_service_requests_total{code="200",method="GET",protocol="http",service="mimir@file"} 4
"""
URLS = ["http://10.0.0.10:9009", "http://10.0.0.11:9009", "http://[fd42::1]:9009"]


def test_parse_server_up_reads_only_the_requested_service():
    assert parse_server_up(METRICS, service="mimir@file") == {
        "http://10.0.0.10:9009": True,
        "http://10.0.0.11:9009": False,
        "http://[fd42::1]:9009": True,
    }


def test_summarize_counts_ready_configured_backends():
    assert summarize(METRICS, service="mimir@file", backend_urls=URLS) == BackendReadiness(
        configured=3, ready=2
    )


def test_summarize_ignores_backends_traefik_still_reports_after_removal():
    assert summarize(METRICS, service="mimir@file", backend_urls=URLS[:1]) == BackendReadiness(
        configured=1, ready=1
    )


def test_summarize_is_unknown_until_every_configured_backend_is_reported():
    urls = [*URLS, "http://10.0.0.12:9009"]

    assert summarize(METRICS, service="mimir@file", backend_urls=urls) is None


def test_summarize_is_unknown_without_metrics_or_backends():
    assert summarize(None, service="mimir@file", backend_urls=URLS) is None
    assert summarize("", service="mimir@file", backend_urls=URLS) is None
    assert summarize(METRICS, service="mimir@file", backend_urls=[]) is None
