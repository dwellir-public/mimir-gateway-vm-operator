#!/usr/bin/env python3
# Copyright 2026 Erik Lönroth
# See LICENSE file for licensing details.

"""Charm the Mimir gateway VM workload."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import TypeGuard

import ops
from charms.dwellir_observability.v0.machine_observability import (
    MachineObservabilityPayload,
    MachineObservabilityProvider,
    MetricsEndpoint,
    SourceTopology,
)
from charms.prometheus_k8s.v1.prometheus_remote_write import PrometheusRemoteWriteConsumer

import traefik
from backend_health import summarize
from config_builder import (
    TRAEFIK_METRICS_PORT,
    format_backend_url,
    render_dynamic_config,
    render_static_config,
    render_systemd_unit,
)
from remote_write import RemoteWriteProvider
from rule_bridge import PrometheusRuleBridge

logger = logging.getLogger(__name__)
RULE_DESTINATION_WAITING_MESSAGE = "waiting for Mimir alert-rule destination"
# Every consumer shares the same paths and backends, so one route file with one
# backend service gives Traefik a single health state per Mimir member.
SHARED_ROUTE_NAME = "mimir"
SHARED_ROUTE_FILE = f"{SHARED_ROUTE_NAME}.yml"


@dataclass(frozen=True)
class BackendState:
    """Normalized backend relation data."""

    urls: list[str]


class MimirGatewayVmCharm(ops.CharmBase):
    """Machine charm for a Traefik-based Mimir gateway."""

    def __init__(self, framework: ops.Framework):
        super().__init__(framework)
        self.remote_write_provider = RemoteWriteProvider(self)
        self.remote_write_consumer = PrometheusRemoteWriteConsumer(
            self,
            relation_name="mimir-alert-rules",
            peer_relation_name="gateway-peers",
            forward_alert_rules=False,
        )
        self.rule_bridge = PrometheusRuleBridge(self)
        # The library writes the application databag on every refresh, which only
        # the leader may do, so followers get no payload factory.
        self.machine_observability = MachineObservabilityProvider(
            self,
            payload_factory=(
                self._machine_observability_payload if self.unit.is_leader() else None
            ),
            # The library annotates bound events as HookEvent.
            refresh_events=[  # pyright: ignore[reportArgumentType]
                self.on.config_changed,
                self.on.upgrade_charm,
                self.on.leader_elected,
            ],
        )
        framework.observe(self.on.install, self._on_install)
        framework.observe(self.on.start, self._on_start)
        framework.observe(self.on.config_changed, self._on_config_changed)
        framework.observe(self.on.update_status, self._on_update_status)
        framework.observe(self.on.upgrade_charm, self._on_upgrade_charm)
        framework.observe(self.on.leader_elected, self._on_leader_elected)
        framework.observe(self.on.gateway_peers_relation_changed, self._on_rule_cache_changed)
        for event in (
            self.on["mimir-alert-rules"].relation_created,
            self.on["mimir-alert-rules"].relation_joined,
            self.on["mimir-alert-rules"].relation_changed,
            self.on["mimir-alert-rules"].relation_departed,
            self.on["mimir-alert-rules"].relation_broken,
        ):
            framework.observe(event, self._on_rule_destination_changed)
        framework.observe(self.on.backend_relation_created, self._on_relation_event)
        framework.observe(self.on.backend_relation_joined, self._on_relation_event)
        framework.observe(self.on.backend_relation_changed, self._on_relation_event)
        framework.observe(self.on.backend_relation_broken, self._on_relation_event)
        framework.observe(self.on.receive_remote_write_relation_created, self._on_relation_event)
        framework.observe(self.on.receive_remote_write_relation_joined, self._on_relation_event)
        framework.observe(self.on.receive_remote_write_relation_changed, self._on_relation_event)
        framework.observe(self.on.receive_remote_write_relation_departed, self._on_relation_event)
        framework.observe(self.on.receive_remote_write_relation_broken, self._on_relation_event)
        framework.observe(self.on.grafana_source_relation_created, self._on_relation_event)
        framework.observe(self.on.grafana_source_relation_joined, self._on_relation_event)
        framework.observe(self.on.grafana_source_relation_changed, self._on_relation_event)
        framework.observe(self.on.grafana_source_relation_departed, self._on_relation_event)
        framework.observe(self.on.grafana_source_relation_broken, self._on_relation_event)
        framework.observe(
            self.on.show_gateway_routes_action,
            self._on_show_gateway_routes_action,
        )

    def _on_install(self, event: ops.InstallEvent) -> None:
        self.unit.status = ops.MaintenanceStatus("installing gateway")
        try:
            traefik.install()
        except Exception as exc:  # noqa: BLE001
            logger.exception("Failed to install Traefik")
            self.unit.status = ops.BlockedStatus(f"Install failed: {exc}")

    def _on_start(self, event: ops.StartEvent) -> None:
        try:
            backend = self._backend_state()
            self.unit.status = ops.MaintenanceStatus("starting gateway")
            backend_urls = backend.urls if backend is not None else []
            if not self._configure(backend_urls):
                return

            self._set_workload_version()
            self._publish_consumer_data()
            self._refresh_status()
        finally:
            self._reconcile_rules()

    def _on_config_changed(self, event: ops.ConfigChangedEvent) -> None:
        self._reconcile()

    def _on_update_status(self, event: ops.UpdateStatusEvent) -> None:
        self._set_workload_version()
        self._refresh_status()
        self._reconcile_rules()

    def _on_upgrade_charm(self, event: ops.UpgradeCharmEvent) -> None:
        self._reconcile()

    def _on_leader_elected(self, event: ops.LeaderElectedEvent) -> None:
        """Republish the complete rule snapshot after leadership changes."""
        self._reconcile_rules()

    def _on_rule_destination_changed(self, event: ops.RelationEvent) -> None:
        """Publish bridge state after the standard consumer finishes its relation handler."""
        excluded_destination_id = (
            event.relation.id if isinstance(event, ops.RelationBrokenEvent) else None
        )
        self._reconcile_rules(excluded_destination_id=excluded_destination_id)

    def _on_relation_event(self, event: ops.EventBase) -> None:
        if self._is_remote_write_relation_changed(event):
            self._on_remote_write_relation_changed(event)
            return
        excluded_rule_relation_id = (
            event.relation.id
            if isinstance(event, ops.RelationBrokenEvent)
            and event.relation.name == "receive-remote-write"
            else None
        )
        self._reconcile(
            excluded_rule_relation_id=excluded_rule_relation_id,
            publish_endpoints=not (
                isinstance(event, (ops.RelationDepartedEvent, ops.RelationBrokenEvent))
                and event.relation.name == "receive-remote-write"
            ),
            source_relation=(
                event.relation
                if isinstance(event, ops.RelationEvent)
                and event.relation.name == "receive-remote-write"
                and not isinstance(event, ops.RelationBrokenEvent)
                else None
            ),
        )

    def _is_remote_write_relation_changed(
        self, event: ops.EventBase
    ) -> TypeGuard[ops.RelationChangedEvent]:
        """Return whether the event is consumer data churn on remote-write."""
        return (
            isinstance(event, ops.RelationChangedEvent)
            and event.relation.name == "receive-remote-write"
        )

    def _on_remote_write_relation_changed(self, event: ops.RelationChangedEvent) -> None:
        """Log remote-write consumer data changes without changing workload status."""
        self._set_workload_version()
        app_name = event.app.name if event.app is not None else ""
        unit_name = event.unit.name if event.unit is not None else ""
        try:
            app_keys = sorted(event.relation.data[event.app]) if event.app is not None else []
            unit_keys = sorted(event.relation.data[event.unit]) if event.unit is not None else []
        except ops.ModelError as exc:
            logger.warning("Cannot inspect remote-write source %s: %s", event.relation.id, exc)
            app_keys, unit_keys = [], []
        logger.info(
            "Ignoring remote-write consumer data change for relation %s: "
            "remote_app=%s remote_unit=%s app_data_keys=%s unit_data_keys=%s",
            event.relation.id,
            app_name,
            unit_name,
            app_keys,
            unit_keys,
        )
        self._reconcile_rules(source_relation=event.relation)

    def _reconcile(
        self,
        *,
        excluded_rule_relation_id: int | None = None,
        source_relation: ops.Relation | None = None,
        publish_endpoints: bool = True,
    ) -> None:
        """Converge gateway routing, published endpoints, rules, and workload status."""
        try:
            backend = self._backend_state()
            self.unit.status = ops.MaintenanceStatus("configuring gateway")
            backend_urls = backend.urls if backend is not None else []
            if not self._configure(backend_urls):
                return
            self._set_workload_version()
            if publish_endpoints:
                if source_relation is None:
                    self._publish_consumer_data()
                else:
                    self._publish_consumer_data(source_relation=source_relation)
            self._refresh_status()
        finally:
            self._reconcile_rules(
                excluded_relation_id=excluded_rule_relation_id, source_relation=source_relation
            )

    def _on_rule_cache_changed(self, event: ops.RelationChangedEvent) -> None:
        """Recheck follower readiness when the leader commits accepted rule state."""
        self._reconcile_rules()

    def _reconcile_rules(
        self,
        *,
        excluded_relation_id: int | None = None,
        excluded_destination_id: int | None = None,
        source_relation: ops.Relation | None = None,
    ) -> None:
        """Converge bridged rules and apply their narrow status overlay."""
        result = self.rule_bridge.reconcile(
            excluded_relation_id=excluded_relation_id,
            excluded_destination_id=excluded_destination_id,
            source_relation=source_relation,
        )
        logger.info(
            "Rule delivery: received=%d accepted=%d rejected=%d pending=%s",
            result.received_sources,
            result.accepted_sources,
            len(result.errors),
            result.pending,
        )
        if result.errors or result.pending:
            if isinstance(self.unit.status, (ops.ActiveStatus, ops.WaitingStatus)):
                self.unit.status = ops.WaitingStatus(
                    "Alert rule delivery incomplete; "
                    f"rejected={len(result.errors)} sources={result.errors[:8]}; "
                    f"pending={result.pending}"
                    + (
                        f"; unavailable={result.unavailable_sources[:8]}"
                        if result.unavailable_sources
                        else ""
                    )
                )
            return
        if isinstance(self.unit.status, ops.WaitingStatus) and self.unit.status.message.startswith(
            "Alert rule delivery incomplete"
        ):
            self.unit.status = ops.ActiveStatus("Alert rule delivery recovered")
        waiting_for_destination = result.accepted_has_rules and not result.destination_present
        if waiting_for_destination and isinstance(self.unit.status, ops.ActiveStatus):
            self.unit.status = ops.WaitingStatus(RULE_DESTINATION_WAITING_MESSAGE)
        elif (
            not waiting_for_destination
            and isinstance(self.unit.status, ops.WaitingStatus)
            and self.unit.status.message == RULE_DESTINATION_WAITING_MESSAGE
        ):
            self._refresh_status()

    def _backend_state(self) -> BackendState | None:
        relation = self.model.get_relation("backend")
        if relation is None or relation.app is None:
            return None
        raw_urls = str(relation.data[relation.app].get("urls", "")).strip()
        if not raw_urls:
            return None
        try:
            urls = json.loads(raw_urls)
        except (json.JSONDecodeError, TypeError, ValueError):
            return None
        if not isinstance(urls, list) or not all(isinstance(item, str) for item in urls):
            return None
        if not urls:
            return None
        return BackendState(urls=urls)

    def _remote_write_relations(self) -> list[ops.Relation]:
        """Return live consumers, excluding relations Juju has confirmed gone."""
        return [r for r in self.model.relations.get("receive-remote-write", []) if r.active]

    def _relation_write_url(self, relation: ops.Relation) -> str:
        return f"{self._external_url_base()}/api/v1/push"

    def _relation_query_url(self, relation: ops.Relation) -> str:
        return f"{self._external_url_base()}/prometheus"

    def _on_show_gateway_routes_action(self, event: ops.ActionEvent) -> None:
        backend_state = self._backend_state()
        backend_urls = backend_state.urls if backend_state is not None else []
        mappings = []
        for relation in self._remote_write_relations():
            remote_app_name = relation.app.name if relation.app else ""
            mappings.append(
                {
                    "backend-urls": backend_urls,
                    "relation-id": relation.id,
                    "remote-app": remote_app_name,
                    "route-file": SHARED_ROUTE_FILE,
                    "route-name": SHARED_ROUTE_NAME,
                    "write-url": self._relation_write_url(relation),
                    "query-url": self._relation_query_url(relation),
                }
            )
        event.set_results(
            {"mappings": json.dumps(mappings, sort_keys=True, separators=(",", ":"))}
        )

    def _configure(self, backend_urls: list[str]) -> bool:
        """Render Traefik config and only restart for non-hot-reloadable changes."""
        try:
            traefik.ensure_directories()
            static_changed = traefik.write_static_config(render_static_config(entrypoint_port=80))
            unit_changed = traefik.write_systemd_unit(render_systemd_unit())
            rendered = self._render_dynamic_configs(backend_urls)
            traefik.prune_dynamic_configs(keep=set(rendered))
            dynamic_changed = False
            for filename, content in rendered.items():
                dynamic_changed = (
                    traefik.write_dynamic_config(filename, content) or dynamic_changed
                )
            if unit_changed:
                traefik.daemon_reload()
                traefik.enable()
            service_active = traefik.is_active()
            if service_active:
                # Traefik's file provider hot-reloads dynamic route fragments in place.
                if static_changed or unit_changed:
                    traefik.restart()
            else:
                traefik.start()
        except OSError as exc:
            logger.warning("Unable to write Traefik config in current environment")
            self.unit.status = ops.BlockedStatus(f"Config failed: {exc}")
            return False
        except Exception as exc:  # noqa: BLE001
            logger.exception("Failed to configure Traefik")
            self.unit.status = ops.BlockedStatus(f"Config failed: {exc}")
            return False
        return True

    def _render_dynamic_configs(self, backend_urls: list[str]) -> dict[str, str]:
        """Render the shared route file while at least one consumer is related."""
        if not self._remote_write_relations():
            return {}
        return {
            SHARED_ROUTE_FILE: render_dynamic_config(
                route_name=SHARED_ROUTE_NAME,
                backend_urls=backend_urls,
            )
        }

    def _publish_consumer_data(self, source_relation: ops.Relation | None = None) -> None:
        """Target steady source publication; retain full fallback for endpoint changes."""
        relations = self._remote_write_relations()
        if source_relation is not None and source_relation.id not in {r.id for r in relations}:
            source_relation = None
        if source_relation is not None:
            expected = {"url": self._relation_write_url(source_relation)}
            try:
                previous = json.loads(source_relation.data[self.unit].get("remote_write", ""))
            except (ValueError, TypeError, ops.ModelError):
                previous = None
            if previous != expected:
                source_relation = None
        relation_urls = {relation.id: self._relation_write_url(relation) for relation in relations}
        self.remote_write_provider.publish(relation_urls=relation_urls, relation=source_relation)
        query_url = self._relation_query_url(relations[0]) if relation_urls else None
        for relation in self.model.relations.get("grafana-source", []):
            if query_url is None:
                relation.data[self.unit].pop("grafana_source_host", None)
                if self.unit.is_leader():
                    relation.data[self.app].pop("grafana_source_data", None)
            else:
                relation.data[self.unit]["grafana_source_host"] = query_url
                if self.unit.is_leader():
                    relation.data[self.app]["grafana_source_data"] = json.dumps(
                        {
                            "model": self.model.name,
                            "model_uuid": self.model.uuid,
                            "application": self.app.name,
                            "type": "prometheus",
                            "extra_fields": {
                                "manageAlerts": True,
                                "prometheusType": "Mimir",
                            },
                            "secure_extra_fields": None,
                        }
                    )

    def _set_workload_version(self) -> None:
        version = traefik.get_version()
        if version:
            self.unit.set_workload_version(version)

    def _refresh_status(self) -> None:
        """Update unit status from service health and currently related routing state."""
        if not traefik.is_active():
            self.unit.status = ops.WaitingStatus("Traefik service not running")
            return
        backend = self._backend_state()
        if backend is None:
            self.unit.status = ops.WaitingStatus("waiting for backend relation data")
            return
        consumers = len(self._remote_write_relations())
        served = f"{consumers} {self._pluralize('consumer', consumers)} served"
        readiness = summarize(
            traefik.read_metrics(),
            service=f"{SHARED_ROUTE_NAME}@file",
            backend_urls=backend.urls,
        )
        if readiness is None:
            # Relation data lists members; it does not show that they can serve.
            configured = len(backend.urls)
            self.unit.status = ops.ActiveStatus(
                f"gateway ready: {configured} configured "
                f"{self._pluralize('backend', configured)}, {served}"
            )
            return
        ratio = f"{readiness.ready}/{readiness.configured} backends ready"
        if readiness.ready == 0:
            self.unit.status = ops.BlockedStatus(f"no ready backends: {ratio}, {served}")
        elif readiness.ready < readiness.configured:
            self.unit.status = ops.ActiveStatus(f"gateway degraded: {ratio}, {served}")
        else:
            self.unit.status = ops.ActiveStatus(f"gateway ready: {ratio}, {served}")

    def _machine_observability_payload(self) -> MachineObservabilityPayload:
        """Declare Traefik's metrics and journal to a machine-subordinate collector."""
        return MachineObservabilityPayload(
            schema_version=2,
            charm_name=self.meta.name,
            source_topology=SourceTopology(
                model=self.model.name or "",
                model_uuid=self.model.uuid or "",
                application=self.app.name,
                unit=self.unit.name,
                charm_name=self.meta.name,
            ),
            metrics_endpoints=[
                MetricsEndpoint(
                    targets=[f"localhost:{TRAEFIK_METRICS_PORT}"],
                    path="/metrics",
                    scheme="http",
                )
            ],
            systemd_units=[traefik.TRAEFIK_SERVICE_NAME],
        )

    def _pluralize(self, noun: str, count: int) -> str:
        """Return a singular or plural noun form using a simple count-based rule."""
        return noun if count == 1 else f"{noun}s"

    def _external_url_base(self) -> str:
        binding = self.model.get_binding("backend")
        if binding is None:
            return format_backend_url(scheme="http", host="127.0.0.1", port=80)
        network = binding.network
        if network is None:
            return format_backend_url(scheme="http", host="127.0.0.1", port=80)
        address = network.bind_address
        return format_backend_url(scheme="http", host=str(address), port=80)


if __name__ == "__main__":  # pragma: nocover
    ops.main(MimirGatewayVmCharm)
