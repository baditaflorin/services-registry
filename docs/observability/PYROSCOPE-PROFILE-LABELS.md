# Pyroscope profile labels: one server, or all of them

Go services push continuous profiles to Grafana Pyroscope through
`go-common/profiling` (`PYROSCOPE_SERVER_ADDRESS`, receiver
`https://openobserve.0own.com/pyroscope`). A service that runs on several
servers pushes one profile per replica. Without a label that tells the replicas
apart, Pyroscope merges them into one flame graph.

## The labels

`go-common` >= 0.141.10 adds these tags to every profile, each only when its
value is known:

| label | comes from | meaning |
|---|---|---|
| `service_name` | the service id | unchanged |
| `host` | `FLEET_NODE` | the logical host (VM) the replica runs on |
| `version` | `APP_VERSION`, else the service's own `Config.Version` | the release; compare before and after a deploy |
| `environment` | `APP_ENVIRONMENT` | unchanged |
| `instance` | `PROFILING_INSTANCE` | optional stable name for one container; set it only when a service runs two copies on one host. Never the container id (it changes on every redeploy and would make a new series each time) |

There is no second host variable. `FLEET_NODE` is the one identity the fleet
already gives a replica: `fleet-runner deploy-pool` adds `FLEET_NODE=<logical
host>` to every replica of a pooled service (the default host included, since
go_fleet_runner v0.7.628), and the Fleet Graph writer sends it as
`X-Fleet-Node`. A service with no `FLEET_NODE` is profiled as before and has no
`host` label.

Logical hosts, as `host-placement-policy.json` names them:

| `host` label | server |
|---|---|
| `dockerhost` | 0docker |
| `0mcp-runtime-general` | 0mcp (cluster `lv3`) |
| `infer-runtime` | 0infer |
| `0own-runtime` | 0own |
| `0pipe-runtime` | 0pipe |
| `domainscope-runtime` | domainscope |

## Queries

Selectors work in the Pyroscope UI and in the API. Profile types are
`process_cpu:cpu:nanoseconds:cpu:nanoseconds`,
`memory:alloc_space:bytes:space:bytes`,
`memory:inuse_space:bytes:space:bytes` and
`goroutines:goroutine:count:goroutine:count`.

| want | label selector |
|---|---|
| one server | `{service_name="customer-logos",host="infer-runtime"}` |
| every server, summed | `{service_name="customer-logos"}` |
| one server, every service (where its CPU goes) | `{host="dockerhost"}` |

API (Connect JSON, no base path on the VM; behind Caddy the same paths are under `/pyroscope` with basic auth):

```bash
# which hosts report
POST /querier.v1.QuerierService/LabelValues
{"name":"host","start":<ms>,"end":<ms>}

# the label sets of one service
POST /querier.v1.QuerierService/Series
{"matchers":["{service_name=\"customer-logos\"}"],"labelNames":["service_name","host","version"],"start":<ms>,"end":<ms>}

# one server vs all: same call, two selectors
POST /querier.v1.QuerierService/SelectMergeStacktraces
{"profileTypeID":"memory:alloc_space:bytes:space:bytes","labelSelector":"{service_name=\"customer-logos\",host=\"infer-runtime\"}","start":<ms>,"end":<ms>}
```

## State on 2026-12-08

- go-common v0.141.10 is released. `customer-logos` (3.8.17, replicas on
  `dockerhost`, `infer-runtime`, `0mcp-runtime-general`) is the canary. Pyroscope
  shows `host=infer-runtime` and `host=0mcp-runtime-general`, each with
  `version=3.8.17`. The merged `{service_name="customer-logos"}` profile is the sum.
- Every other service gets the labels when its image is rebuilt on go-common
  >= 0.141.10 (`fleet-runner update-dep` then `deploy-pool`). 357 services import
  `go-common/server`. Nothing else was bumped.
- `FLEET_NODE` is already in the environment of every pooled replica (measured
  283 containers on 0docker, 275 on 0infer, 69 on 0mcp). Single-host services
  that are not in `service-pools.json` (27 Pyroscope-enabled containers on 0docker,
  for example `go-apikey-service`, `go-fleet-lock`, `go-cas`) have no
  `FLEET_NODE`, so no `host` label. Giving them one means `render-compose` adding
  `FLEET_NODE` for the cluster it renders; that was left out on purpose
  (see `pool_node_env.go` in go_fleet_runner: it would show as drift on every
  service).
- The `dockerhost` replica of `customer-logos` pushes, but nothing arrives:
  inside 0docker containers `openobserve.0own.com` resolves through the Docker
  daemon's first resolver, which still answers the address of the previous 0own
  server (no longer listening), while public DNS answers the current one. Every
  container on 0docker that profiles is affected until that record is
  corrected, so no `{host="dockerhost"}` profile exists yet. Compare
  `docker exec <container> getent hosts openobserve.0own.com` with the same
  command on the host.
