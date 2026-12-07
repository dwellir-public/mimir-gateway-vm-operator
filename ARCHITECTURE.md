# Architecture

## Overview

`mimir-gateway-vm` is a Traefik-based machine charm that fronts `mimir-vm`.
The charm owns exactly one workload: a Traefik service managed through a
systemd unit. It publishes shared remote-write and Grafana datasource entry
points and load-balances requests toward the Mimir backend pool.

## Workload Boundary

The charm manages one directly downloaded Traefik binary and its rendered
configuration. Backend Mimir nodes are modeled through a Juju integration
rather than free-form host config.

## Runtime

`src/charm.py` owns Juju orchestration and relation handling. Workload
installation, config-file writes, and service lifecycle are isolated in
Juju-independent helper modules so they can be unit tested directly.

`src/rule_bridge.py` owns alert-source caches, byte-budget admission and downstream
publication. It negotiates JSON/LZMA encoding and uses the public Canonical
`cosl.LZMABase64` compressor. A small private stdlib decoder bounds untrusted
XZ dictionary memory and output, rejecting incomplete or trailing streams.
Source retention stays inside the bridge transaction; no shared adapter owner
checkout or synchronized source manifest is required.

## Integrations

- `backend`: supplies one or more Mimir backend URLs
- `receive-remote-write`: receives write consumers and publishes the shared ingress URL
- `grafana-source`: publishes the shared gateway query endpoint

## Configuration Flow

The operator may set `external-url`, `traefik-port`, and `log-level`. The charm
renders static Traefik configuration plus one shared dynamic route file,
`mimir.yml`, while at least one consumer is related. Every consumer uses the
same `/api/v1/push` and `/prometheus` paths and the same backends, so the file
holds one set of routers and one backend service. Route files named
`relation-<id>.yml` from earlier revisions are removed on the next reconcile.
Dynamic route files rely on Traefik's file provider watch support for in-place
reloads, so backend and consumer changes do not require restarting the Traefik
service. Only static config or systemd unit changes trigger a service restart.

## Backend Health Selection

The `backend` relation is discovery data: it lists the Mimir members that
exist, not the members that can serve. A failed Mimir process leaves its Juju
unit and its URL in the relation, and the affected machine may be unable to run
charm hooks at all.

Traefik therefore selects backends at runtime. It requests `/ready` on every
member every 5 seconds with a 2 second timeout and routes only to members that
answer `200`. A member that refuses connections, times out, or reports not
ready is removed from selection within about 7 seconds. Traefik keeps probing
excluded members and returns one to service after its next successful probe.
When no member is ready, the gateway answers `503` immediately.

Requests that reach a member in the window before it is excluded get no
response from it. On the query and ruler-read routes Traefik retries such a
request on another member, up to three attempts in total, so reads keep
succeeding while a member fails. Traefik retries only when no response arrived;
an HTTP error status from Mimir is returned to the client unchanged. The
remote-write route is never retried, because a write that failed in transit may
already have been accepted. Remote-write clients see `502` for requests sent to
the failed member during that window and apply their own retry policy.

Readiness also has limits: a `200` from `/ready` does not establish
writable storage, successful ingestion, or complete query results.

## Status And Observability

Traefik serves Prometheus metrics on `127.0.0.1:8082/metrics`. The listener is
loopback-only because the public listener has no authentication. The charm
reads `traefik_service_server_up` from it to report how many configured
backends Traefik currently routes to:

| Unit status | Meaning |
| -- | -- |
| `active`: `gateway ready: 3/3 backends ready` | Every configured backend is ready. |
| `active`: `gateway degraded: 2/3 backends ready` | Some backends are excluded; the rest serve. |
| `blocked`: `no ready backends: 0/3 backends ready` | No backend can serve; clients receive `503`. |
| `active`: `gateway ready: 3 configured backends` | Readiness is not known yet. |

Readiness is unknown until Traefik has probed every configured backend, which
takes up to one probe interval after a route change, and whenever no consumer is
related, because no route exists then. Unit status is only refreshed when a hook
runs, so it can lag by one `update-status` interval. Alert on the journal in
Loki, not on unit status.

Traefik writes a JSON access log entry to the journal for each request that
ends in a `4xx` or `5xx` status. An entry holds the start time, client address,
method, router, selected backend URL, downstream and backend status, and
duration. Traefik 3.6 reports no retry count in access logs or metrics, so a
read that succeeded on retry leaves no entry; the failed member appears in
Traefik's `Health check failed` log lines and in `traefik_service_server_up`. Request paths, query strings, headers, and
bodies are never logged, so PromQL expressions and remote-write contents do not
reach the logs. Successful requests are not logged.

The `machine-observability` relation declares the `traefik.service` journal to
a machine-subordinate collector such as `alloy-sub`, which ships it to Loki.
Only the leader publishes the declaration. The journal holds the access log
entries above and a `Health check failed` line for every failed probe of a
member, so Loki rules can alert on failed requests and excluded members.

Traefik logs in JSON so that rules can read fields such as the failing member's
`targetURL`. The relation also carries the Loki alert rules in
`src/loki_alert_rules/mimir_gateway.rules`. The collector scopes them to this
unit and delivers them to Loki's ruler:

| Alert | Severity | Fires when |
| -- | -- | -- |
| `MimirGatewayBackendNotReady` | warning | Readiness probes of one member have failed for 5 minutes. Labelled with the member's `targetURL`. |
| `MimirGatewayNoReadyBackends` | critical | The gateway has answered requests with `503` for 2 minutes because no member is ready. |
| `MimirGatewayServerErrors` | warning | More than 30 requests per 5 minutes on one route have ended in `5xx` for 10 minutes. |

These rules read the journal, so they cannot fire when the gateway machine or
Traefik itself is down, or when Loki or its collector is unavailable. That case
needs a probe from outside this stack. `MimirGatewayNoReadyBackends` relies on
clients sending requests, which remote-write consumers do continuously. The
rules link to runbook GRA-0027 in the internal docs.

The relation deliberately declares no metrics endpoint. Scraped gateway metrics
would be written to Mimir through this gateway, so they would stop arriving in
exactly the outage they should report. Logs travel to Loki on a separate path.
For the same reason, do not relate the gateway's collector to the gateway's own
`receive-remote-write` endpoint. The loopback metrics listener remains for unit
status and for inspection on the machine.

Adding the metrics listener and access log changes Traefik's static
configuration, so upgrading from a revision without them restarts Traefik once.

## Upgrade And Recovery

The workload distribution class is direct artifact download. Charm upgrades may
update orchestration logic independently of the installed Traefik version.
Workload upgrade and recovery behavior will be implemented through explicit
download, render, and restart flows.


Follower rule readiness uses the leader-owned peer cache. A follower waits when
its current source candidate differs from the committed cache, and considers a
matching cache ready without attempting a write. Downstream publication remains
the leader's responsibility: Ops does not allow followers to read their own
application databag on non-peer relations. Follower readiness therefore does not
independently prove delivery to the ruler.

### Publication during source events

Source events advertise rule encodings only on the active source relation, while
rule admission still reads every source and reconciles the full accepted snapshot.
Endpoint publication can target an existing source when its published unit URL
already matches the current frontend. A missing or changed URL uses global
publication, as do configuration, backend/ingress and upgrade recovery paths.
Leadership still republishes capabilities and accepted rules globally. This
conservative fallback avoids adding frontend state; newly joined sources may
still require a full endpoint publication pass. Followers publish only their own
unit endpoints; application data remains leader-owned.

### Source removal and temporarily unavailable data

Remote-write departed and broken events reconcile routing and rules without
republishing frontend endpoints. A unit departure retains the application's
rules while the integration remains; a broken or confirmed inactive integration
withdraws that source's rule ownership.

Juju may still list a cross-model integration after its application data becomes
inaccessible. Each source read and capability publication handles Juju model
errors independently, so other consumers can continue updating. An unreadable
source retains its last accepted rules until it becomes readable or is confirmed
removed. The gateway reports waiting with the unavailable integration IDs and
logs the access error, rather than treating unavailable data as an empty rule
document. An invalid cache and incomplete source data leave downstream rules
unchanged until ownership can be reconstructed.
