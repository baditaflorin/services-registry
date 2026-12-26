# fleet-selftest-poll

Polls `GET /selftest` of every fleet container service and exports the result as Prometheus metrics through the
node_exporter textfile collector. Same plumbing as [fleet-edge-probe](fleet-edge-probe.README.md): systemd timer ->
textfile -> Prometheus -> Alertmanager -> ntfy.

## Why it exists

Every service ships `/selftest` (ADR-0015) and `SelftestCheckFailing` (`fleet_selftest_check_pass == 0`) was written
for it, but no series ever existed, so the alert could not fire:

- go-common reports a selftest to Prometheus only when a service passes `selftest.WithObserver(...)`; none do;
- `go-fleet-selftest-aggregator` polls `/selftest` but exports no selftest series, and production runs it in the
  one-service graph-pilot mode (`POLL_SERVICE_ALLOWLIST=fleet-preflight`), so even its board covers one service.

## Where it probes

| service kind | route | why |
|---|---|---|
| compose (0docker) with a registry `host_port` | `http://<docker host>:<host_port>/selftest`, hosts tried in order (`10.10.10.20` dockerhost, `10.10.10.30` docker-prod) | the gateway puts an API-key `auth_request` in front of the service; `/selftest` itself is public on the container, so the LAN route needs no credential |
| coolify (0mcp) and anything without a LAN route | public edge `https://<host>/selftest` | open on the edge |

A compose service that answers on none of the docker hosts is `unreachable`: the container is down, or the registry
names a host/port it no longer uses. Retired (`lifecycle: sunset`), `external` and `lan-internal` services are skipped.

### A backend reachable only from the gateway

Keep a backend's existing access restrictions. The gateway already reaches its upstream and is scraped by the fleet
Prometheus with labels `job="node",host="gateway"`. A single fixed read-only gateway relay can publish its real
`/selftest` evidence under `fleet_selftest_relay_*`, outside the ordinary alert and accounting families.

Install the reviewed poller script and the two `fleet-selftest-gateway` systemd units on the gateway. Configure
`/etc/fleet-selftest-gateway/services.json` with the selected service entry from the current registry, and set
`SELFTEST_GATEWAY_SERVICE` and `SELFTEST_GATEWAY_UPSTREAM` in `/etc/default/fleet-selftest-gateway`. The latter
is the already-authorized upstream host for the registry's `host_port`. Validate that upstream against the live
gateway config before installing and after any move. Start the relay and check the new metric namespace through
the central Prometheus before enabling its consumption.

In CT108's existing `/etc/default/fleet-selftest-poll`, set `SELFTEST_POLL_GATEWAY_SERVICES` to the selected service
and `SELFTEST_POLL_GATEWAY_PROMETHEUS` to the existing private Prometheus base URL. Install the same reviewed poller
script there. The next central poll uses the gateway metrics only for configured services. It requires a unique
producer timestamp at most 15 minutes old, a unique current state and consistent named checks. Missing,
stale, invalid, gated, skipped or unreachable evidence is `unreachable` centrally. The central output and its
existing consecutive-failure alerts remain the sole alerting source.

On rollback remove the CT108 settings and restore the previous script, then stop the relay. The original central
LAN probe resumes on its next timer tick. No keys, gateways, firewall policy, or public routes are modified.

## Metrics

| metric | meaning |
|---|---|
| `fleet_selftest_check_pass{service,check}` | 1/0 per named check (`_overall` if the body has none) |
| `fleet_selftest_service_state{service,state}` | `pass` `fail` `unreachable` `skip` (404) `gated` (401/403) |
| `fleet_selftest_consecutive_failures{service}` | polls in a row that were `fail`/`unreachable` |
| `fleet_selftest_services{state}` | tally per state |
| `fleet_selftest_poll_*` | targets, last run timestamp, duration, up |

Alert rules live in go-fleet-metrics-hub `prometheus/rules/selftest-alerts.yml`. They wait for two failing polls in a
row (one hour), so a single flaky poll never pages; `skip` and `gated` never alert.

## Deploy (Builder CT108)

```sh
sh bin/fleet-selftest-poll.deploy/install.sh     # idempotent; config in /etc/default/fleet-selftest-poll
```

Run by hand: `fleet-selftest-poll --services /var/lib/fleet-selftest-poll/services.json --direct-hosts 10.10.10.20,10.10.10.30 --json`.
Tests: `python3 -m unittest bin/test_fleet_selftest_poll.py`.
