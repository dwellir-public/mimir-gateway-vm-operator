"""Gateway failover coverage against a real clustered Mimir backend."""

from __future__ import annotations

import ipaddress
import os
import pathlib
import time
from collections import Counter

import jubilant
import pytest

GATEWAY = "mimir-gateway-vm"
MIMIR = "mimir-vm"
MIMIR_UNITS = 3
SAMPLE_SIZE = 30
# One readiness interval plus one probe timeout, with margin for a loaded host.
SELECTION_BOUND = 10
# Build information is answered by the member that receives the request, so the
# status isolates gateway member selection from Mimir's own query quorum.
SELECTION_PATH = "/prometheus/api/v1/status/buildinfo"
QUERY_PATH = "/prometheus/api/v1/query?query=vector(1)"


@pytest.fixture(scope="session")
def garage_charm() -> pathlib.Path:
    """Return the Garage charm that gives clustered Mimir shared object storage."""
    configured = os.environ.get("GARAGE_CHARM_PATH")
    if not configured or not pathlib.Path(configured).exists():
        pytest.skip("Set GARAGE_CHARM_PATH to run clustered Mimir failover coverage")
    return pathlib.Path(configured)


def _statuses(juju: jubilant.Juju, path: str) -> Counter[str]:
    """Send a batch of requests through the gateway and count the status codes."""
    output = juju.ssh(
        f"{GATEWAY}/0",
        f"for i in $(seq {SAMPLE_SIZE}); do "
        "curl -s -o /dev/null --max-time 5 -w '%{http_code}\\n' "
        f"'http://127.0.0.1:80{path}'; done",
    )
    return Counter(output.split())


def _mimir_units(juju: jubilant.Juju) -> list[str]:
    return sorted(juju.status().apps[MIMIR].units)


def _set_mimir(juju: jubilant.Juju, units: list[str], action: str) -> None:
    for unit in units:
        juju.ssh(unit, "sudo", "systemctl", action, "mimir")


def _assert_stopped(juju: jubilant.Juju, units: list[str]) -> None:
    """Fail if a hook restarted Mimir, which would make the sample meaningless."""
    for unit in units:
        state = juju.ssh(unit, "systemctl is-active mimir || true").strip()
        assert state != "active", f"{unit} restarted Mimir during the failure window"


def _wait_all_ok(juju: jubilant.Juju, timeout: float = 300) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _statuses(juju, SELECTION_PATH) == {"200": SAMPLE_SIZE}:
            return
        time.sleep(5)
    raise AssertionError("gateway did not return to serving every request")


def test_gateway_routes_around_failed_mimir_members(
    charm: pathlib.Path,
    mimir_charm: pathlib.Path,
    alloy_charm: pathlib.Path,
    garage_charm: pathlib.Path,
    juju: jubilant.Juju,
):
    """Stop the leader member, then every member, and verify what clients see."""
    juju.deploy(garage_charm.resolve(), app="garage")
    juju.wait(jubilant.all_active, timeout=1200)
    garage_address = next(
        address
        for address in (
            ipaddress.ip_address(value) for value in juju.ssh("garage/0", "hostname", "-I").split()
        )
        if address.version == 4 and address.is_private
    )
    juju.config("garage", {"external-url": str(garage_address)})
    juju.deploy(
        mimir_charm.resolve(),
        app=MIMIR,
        num_units=MIMIR_UNITS,
        config={"replication-factor": MIMIR_UNITS},
    )
    juju.integrate("garage:s3", f"{MIMIR}:s3")
    juju.deploy(charm.resolve(), app=GATEWAY)
    juju.deploy(alloy_charm.resolve(), app="alloy-vm")
    juju.integrate(f"{GATEWAY}:backend", f"{MIMIR}:backend")
    juju.integrate("alloy-vm:send-remote-write", f"{GATEWAY}:receive-remote-write")
    juju.wait(jubilant.all_active, timeout=1800)

    units = _mimir_units(juju)
    assert len(units) == MIMIR_UNITS
    assert _statuses(juju, SELECTION_PATH) == {"200": SAMPLE_SIZE}
    assert _statuses(juju, QUERY_PATH) == {"200": SAMPLE_SIZE}

    # The leader published the backend URLs. Its failure must not need a hook.
    status = juju.status()
    leader = next(name for name, unit in status.apps[MIMIR].units.items() if unit.leader)
    _set_mimir(juju, [leader], "stop")
    time.sleep(SELECTION_BOUND)
    selection = _statuses(juju, SELECTION_PATH)
    queries = _statuses(juju, QUERY_PATH)
    _assert_stopped(juju, [leader])
    assert selection == {"200": SAMPLE_SIZE}
    assert queries == {"200": SAMPLE_SIZE}

    _set_mimir(juju, [leader], "start")
    _wait_all_ok(juju)

    _set_mimir(juju, units, "stop")
    time.sleep(SELECTION_BOUND)
    unavailable = _statuses(juju, SELECTION_PATH)
    _assert_stopped(juju, units)
    assert unavailable == {"503": SAMPLE_SIZE}

    _set_mimir(juju, units, "start")
    _wait_all_ok(juju)
