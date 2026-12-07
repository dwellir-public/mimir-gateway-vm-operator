"""Prove readiness-aware backend selection with a real Traefik binary.

These tests run the Traefik release the charm installs against loopback mock
Mimir members, using the configuration the charm renders. They need no Juju
model. Set ``TRAEFIK_BINARY`` to the path of the binary to run them.
"""

from __future__ import annotations

import json
import os
import pathlib
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import traefik
from backend_health import BackendReadiness, summarize
from config_builder import (
    BACKEND_READINESS_INTERVAL,
    BACKEND_READINESS_TIMEOUT,
    TRAEFIK_DYNAMIC_DIR,
    render_dynamic_config,
    render_static_config,
)

QUERY_PATH = "/prometheus/api/v1/query?query=vector(1)"
SAMPLE_SIZE = 30
# One probe can start just before a member fails, so exclusion takes at most one
# interval plus one probe timeout. The margin covers scheduling on a busy host.
PROBE_INTERVAL = int(BACKEND_READINESS_INTERVAL.removesuffix("s"))
PROBE_TIMEOUT = int(BACKEND_READINESS_TIMEOUT.removesuffix("s"))
SELECTION_BOUND = PROBE_INTERVAL + PROBE_TIMEOUT + 2
LEGACY_ROUTE = """http:
  routers:
    relation-7-query:
      entryPoints:
        - web
      rule: "PathPrefix(`/prometheus/api/v1`)"
      service: relation-7

  services:
    relation-7:
      loadBalancer:
        passHostHeader: true
        servers:
{servers}
"""


class MockMimirMember:
    """A loopback HTTP server that answers like one Mimir member."""

    def __init__(self, name: str):
        self.name = name
        self.ready = True
        self.ready_delay = 0.0
        self.failing = False
        self.served = 0
        self.port = _free_port()
        self._server: ThreadingHTTPServer | None = None
        self.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        """Listen on the member's fixed port, as a restarted Mimir process would."""
        member = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                if self.path == "/ready":
                    time.sleep(member.ready_delay)
                    self._reply(200 if member.ready else 503, "ready")
                    return
                member.served += 1
                self._reply(500 if member.failing else 200, member.name)

            def do_POST(self):  # noqa: N802
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                member.served += 1
                self._reply(500 if member.failing else 200, member.name)

            def _reply(self, status: int, body: str) -> None:
                payload = body.encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        """Close the listener so connections are refused, as with a failed process."""
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


class Gateway:
    """A running Traefik process using charm-rendered configuration."""

    def __init__(self, binary: pathlib.Path, root: pathlib.Path, members: list[MockMimirMember]):
        self.members = members
        self.port = _free_port()
        self.metrics_port = _free_port()
        self.log_path = root / "traefik.log"
        self.dynamic_dir = root / "dynamic"
        self.dynamic_dir.mkdir()
        static_config = root / "traefik.yml"
        static_config.write_text(
            render_static_config(
                entrypoint_port=self.port, metrics_port=self.metrics_port
            ).replace(str(TRAEFIK_DYNAMIC_DIR), str(self.dynamic_dir)),
            encoding="utf-8",
        )
        self._log = self.log_path.open("w", encoding="utf-8")
        self.process = subprocess.Popen(
            [str(binary), f"--configFile={static_config}"],
            stdout=self._log,
            stderr=subprocess.STDOUT,
        )

    def write_shared_route(self) -> None:
        """Converge route files the way the charm does on every reconcile."""
        traefik.prune_dynamic_configs(keep={"mimir.yml"})
        traefik.write_dynamic_config(
            "mimir.yml",
            render_dynamic_config(
                route_name="mimir",
                backend_urls=[member.url for member in self.members],
            ),
        )

    def request(self, path: str = QUERY_PATH, data: bytes | None = None) -> tuple[int, str, float]:
        """Send one request (a POST when it has a body) and return status, body, duration."""
        started = time.monotonic()
        try:
            with urllib.request.urlopen(
                urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data),
                timeout=10,
            ) as response:
                status, body = response.status, response.read().decode()
        except urllib.error.HTTPError as error:
            status, body = error.code, error.read().decode()
        return status, body, time.monotonic() - started

    def sample(
        self, path: str = QUERY_PATH, body: bytes | None = None
    ) -> tuple[Counter[int], Counter[str]]:
        """Count response statuses and the members that answered successfully."""
        statuses: Counter[int] = Counter()
        answered_by: Counter[str] = Counter()
        for _ in range(SAMPLE_SIZE):
            status, body_text, _duration = self.request(path, body)
            statuses[status] += 1
            if status == 200:
                answered_by[body_text] += 1
        return statuses, answered_by

    def metrics(self) -> str:
        """Read Traefik's Prometheus metrics from the loopback metrics listener."""
        with urllib.request.urlopen(
            f"http://127.0.0.1:{self.metrics_port}/metrics", timeout=5
        ) as response:
            return response.read().decode()

    def readiness(self):
        """Summarize member readiness from the metrics the charm reads for status."""
        return summarize(
            self.metrics(),
            service="mimir@file",
            backend_urls=[member.url for member in self.members],
        )

    def access_log(self) -> list[dict]:
        """Return the JSON access log entries Traefik has written so far."""
        entries = []
        for line in self.log_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("{"):
                entry = json.loads(line)
                # Traefik's own log lines are JSON as well; requests carry a status.
                if "DownstreamStatus" in entry:
                    entries.append(entry)
        return entries

    def wait_until_serving(self) -> None:
        """Wait for Traefik to load the route file and answer a query."""
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                if self.request()[0] == 200:
                    return
            except (urllib.error.URLError, ConnectionError):
                pass
            time.sleep(0.2)
        raise AssertionError("Traefik did not start serving the rendered routes")

    def close(self) -> None:
        self.process.terminate()
        self.process.wait(timeout=10)
        self._log.close()


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def members():
    """Start three healthy mock Mimir members."""
    running = [MockMimirMember(name) for name in ("member-a", "member-b", "member-c")]
    yield running
    for member in running:
        member.stop()


@pytest.fixture
def gateway(tmp_path, monkeypatch, members):
    """Run Traefik against the mock members; route files are written by each test."""
    configured = os.environ.get("TRAEFIK_BINARY")
    if not configured:
        pytest.skip(f"Set TRAEFIK_BINARY to a Traefik {traefik.TRAEFIK_VERSION} binary")
    running = Gateway(pathlib.Path(configured), tmp_path, members)
    monkeypatch.setattr(traefik, "TRAEFIK_DYNAMIC_DIR", running.dynamic_dir)
    yield running
    running.close()


@pytest.fixture
def serving_gateway(gateway):
    """Return a gateway that already serves the charm's shared route."""
    gateway.write_shared_route()
    gateway.wait_until_serving()
    return gateway


def test_all_ready_members_receive_queries(serving_gateway):
    statuses, answered_by = serving_gateway.sample()

    assert statuses == {200: SAMPLE_SIZE}
    assert set(answered_by) == {"member-a", "member-b", "member-c"}


def test_stopped_member_is_excluded_and_reintegrated(serving_gateway, members):
    members[0].stop()
    time.sleep(SELECTION_BOUND)

    statuses, answered_by = serving_gateway.sample()
    assert statuses == {200: SAMPLE_SIZE}
    assert set(answered_by) == {"member-b", "member-c"}

    members[0].start()
    time.sleep(SELECTION_BOUND)

    statuses, answered_by = serving_gateway.sample()
    assert statuses == {200: SAMPLE_SIZE}
    assert set(answered_by) == {"member-a", "member-b", "member-c"}


def test_listening_but_unready_member_receives_no_queries(serving_gateway, members):
    members[0].ready = False
    time.sleep(SELECTION_BOUND)
    served_before = members[0].served

    statuses, answered_by = serving_gateway.sample()

    assert statuses == {200: SAMPLE_SIZE}
    assert set(answered_by) == {"member-b", "member-c"}
    assert members[0].served == served_before


def test_member_with_slow_readiness_is_excluded(serving_gateway, members):
    members[0].ready_delay = PROBE_TIMEOUT + 2
    time.sleep(SELECTION_BOUND + members[0].ready_delay)

    statuses, answered_by = serving_gateway.sample()

    assert statuses == {200: SAMPLE_SIZE}
    assert set(answered_by) == {"member-b", "member-c"}


def test_all_members_unavailable_returns_prompt_503(serving_gateway, members):
    for member in members:
        member.stop()
    time.sleep(SELECTION_BOUND)

    responses = [serving_gateway.request() for _ in range(SAMPLE_SIZE)]

    assert Counter(status for status, _body, _duration in responses) == {503: SAMPLE_SIZE}
    assert max(duration for _status, _body, duration in responses) < 2


def test_upgrade_from_unchecked_relation_routes_excludes_failed_member(gateway, members):
    servers = "\n".join(f'          - url: "{member.url}"' for member in members)
    traefik.write_dynamic_config("relation-7.yml", LEGACY_ROUTE.format(servers=servers))
    gateway.wait_until_serving()
    members[0].stop()

    statuses, _answered_by = gateway.sample()
    assert statuses[502] > 0, "the pre-upgrade route shape should reproduce the incident"

    gateway.write_shared_route()
    time.sleep(SELECTION_BOUND)

    statuses, answered_by = gateway.sample()
    assert statuses == {200: SAMPLE_SIZE}
    assert set(answered_by) == {"member-b", "member-c"}
    assert not (gateway.dynamic_dir / "relation-7.yml").exists()
    assert gateway.process.poll() is None, "route changes must hot reload without a restart"


def test_metrics_report_ready_members_on_loopback_metrics_port_only(serving_gateway, members):
    # Traefik reports a member only after its first probe, so readiness is unknown
    # for up to one interval after a route change.
    time.sleep(SELECTION_BOUND)
    assert serving_gateway.readiness() == BackendReadiness(configured=3, ready=3)

    members[0].stop()
    time.sleep(SELECTION_BOUND)
    assert serving_gateway.readiness() == BackendReadiness(configured=3, ready=2)

    for member in members[1:]:
        member.stop()
    time.sleep(SELECTION_BOUND)
    assert serving_gateway.readiness() == BackendReadiness(configured=3, ready=0)

    with pytest.raises(urllib.error.HTTPError) as public_metrics:
        urllib.request.urlopen(f"http://127.0.0.1:{serving_gateway.port}/metrics", timeout=5)
    assert public_metrics.value.code == 404


def test_access_log_identifies_failing_backend_without_query_contents(serving_gateway, members):
    serving_gateway.sample()
    assert serving_gateway.access_log() == [], "successful requests must not be logged"

    members[0].failing = True
    statuses, _answered_by = serving_gateway.sample()
    assert statuses[500] > 0
    time.sleep(1)

    entries = serving_gateway.access_log()
    assert len(entries) == statuses[500]
    assert {entry["ServiceURL"] for entry in entries} == {members[0].url}
    assert {entry["DownstreamStatus"] for entry in entries} == {500}
    assert {entry["RouterName"] for entry in entries} == {"mimir-query@file"}
    assert {entry["ClientHost"] for entry in entries} == {"127.0.0.1"}
    assert "vector" not in serving_gateway.log_path.read_text(encoding="utf-8")
    assert not {"RequestPath", "RequestLine"} & set().union(*entries)


def test_reads_survive_a_member_failing_between_probes(serving_gateway, members):
    members[0].stop()

    get_statuses, _answered_by = serving_gateway.sample()
    post_statuses, _answered_by = serving_gateway.sample(
        "/prometheus/api/v1/query", b"query=vector(1)"
    )

    assert get_statuses == {200: SAMPLE_SIZE}
    assert post_statuses == {200: SAMPLE_SIZE}


def test_remote_write_is_not_retried_when_a_member_fails_between_probes(serving_gateway, members):
    members[0].stop()

    statuses, _answered_by = serving_gateway.sample("/api/v1/push", b"samples")

    assert statuses[502] > 0
    assert statuses[200] + statuses[502] == SAMPLE_SIZE


def test_error_responses_are_returned_without_retry(serving_gateway, members):
    for member in members:
        member.failing = True
    served_before = sum(member.served for member in members)

    statuses, _answered_by = serving_gateway.sample()

    assert statuses == {500: SAMPLE_SIZE}
    assert sum(member.served for member in members) - served_before == SAMPLE_SIZE
