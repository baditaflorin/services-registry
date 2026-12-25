# Woodpecker cross-host execution capacity

## Per-node load limits

Version-2 nodes can set `load_thresholds` with finite normalized `stop` and
`resume` values, where `0 <= resume < stop`. This changes only that node's
load signal; other nodes retain the fleet defaults. A graded node uses the
same stop value to reduce its open slots as load rises. When the last
schedulable node is protected from a complete normal drain, graded admission
can still close excess agents while retaining its configured minimum; a single
agent can have multiple slots. A node with local load thresholds is quarantined
when required metrics are unavailable. This is
sampled admission, not a hard cap shared with other schedulers; running jobs
continue and reservations from other systems may change between samples.

## Optional physical memory gate

Version-2 controller nodes may declare a `physical_memory` object containing
`metrics_url`, `expected_nodename`, `stop_pct` and `resume_pct`. The endpoint
must be a direct per-host node exporter (not a cached relay) exposing exactly
one matching `node_uname_info` identity and one `MemAvailable` and `MemTotal`
sample each.
At or below the stop percentage, the controller immediately drains its own
mapped agents even when the guest looks healthy. Missing, malformed or
ambiguous host telemetry quarantines the node. It reopens only its own holds
after both guest and host metrics have recovered through the normal recovery
window; operator-held agents stay held. Configure the endpoint and thresholds
in the private fleet state, and verify reachability from each controller's
service user before enabling it.

This sampled gate is not an atomic limit shared with other schedulers. Running
workflows are not interrupted, and Woodpecker, fleet-job and Buildx can still
race between samples. Separate physical resource reservations are needed to
enforce a hard shared budget.

This runbook reproduces the deployed execution-plane design without storing
private addresses or credentials in Git. Each repository keeps one
authoritative Woodpecker control plane. Physical capacity is pooled by
registering stable agents from any approved site with that control plane; do
not move a repository between control planes just to choose a worker host.

## Deployed topology

As of 2026-10-14 `ci.0exec.com` has these schedulable agents
(`fleet-runner woodpecker queue --plane 0exec` shows online and schedulable
counts and capacity; the controller journal names the agents):

- `0mcp-docker-0exec-ag-from-72-r-20260929t184118` on VM 130 (one workflow
  slot and the VM 130 metrics group)
- `0own-build-agent` on 0own VM 610 (`0own-build-worker`, which also hosts a
  Forgejo Woodpecker server and agent, a Buildx builder and a mail server)
- `infer-builder-ci`
- a diagnostic registration on CT 108

`pve01-fleet-agent` (registration 100, capacity 2) was offline with a stale
heartbeat and a stopped builder VM on 2026-10-14. Registration 98 on CT 108 is
held by a manual `no_schedule`. `0docker-builder-agent-a`,
`0docker-builder-agent-b` and `0mcp-docker-exec-agent` survive only as stale
registrations.

The pve01 worker is a general fleet agent (`repo=*`, Docker backend); read its
`WOODPECKER_MAX_WORKFLOWS` from its Compose file once its VM is up. The 0own
VM 610 agent uses the general Docker backend with four workflow slots on its
10-vCPU, 32-GiB guest. It joins the
existing `ci.0exec.com` control plane; repositories do not need a new webhook
or a repo-specific builder configuration. Woodpecker assigns queued workflows
to matching agents with free workflow slots. Keep the concurrency cap at four
until host metrics and sustained resource behavior support a deliberate change.
`ci.0mcp.com` remains a separate authority for repositories intentionally
owned by the 0mcp platform (such as `mcp-site-service`). It is not a general
capacity selector. General `baditaflorin` repositories stay on their
configured authority, normally `ci.0exec.com`. The shared `ci.0exec` Docker
agents advertise `lv3=true`, so workflows requiring that capability are still
scheduled across the common pool. Keep the label in the workflow; adding the
capability to each eligible worker is the fleet-level change. The load
controller still drains pressured physical workers, and Woodpecker chooses an
eligible worker with a free slot. A worker label is a scheduling hint, not a
security boundary.

The VM 130 worker is shared infrastructure for two independent control
planes: this `ci.0exec.com` worker has one slot, while the separate
`ci.0mcp.com` worker has two. The latter's capacity is not visible to the
0exec scheduler; using it for general fleet CI requires connecting a worker to
the 0exec authority and verifying the host-level concurrency budget. Their
queues do not coordinate, so host metrics and the load controllers remain the
safety bound. The `ci.0exec` worker must be
grouped with VM 130 metrics at `127.0.0.1:19400`; the VM 120 runtime endpoint
at `127.0.0.1:19200` describes a different host. If the VM 130 metrics tunnel
fails, the `ci.0exec` agent is drained until metrics recover.

Worker attribution follows the running container's host, not names embedded
in old agent registrations. Registration 98 has a historical `pve01` name but
runs on CT 108; it belongs under `0docker`. As of 2026-10-14 it is held out of
scheduling by a manual `no_schedule` flag, which the controller does not manage
and does not tie to RAID state.

Only repositories with a Woodpecker workflow file can run a pipeline. A
workflow pinned to a site or specialized label can only use agents that match
that label. General workflows use `repo=*` Docker agents for automatic
cross-host scheduling. `site` and `lv3=true` are capability constraints within
one authority, not control-plane routing switches. Keep a repository on its
configured authority; provision the required capability across that shared
pool rather than moving the repository to a different CI server.

This pool executes repository CI workflows. Production image publication and
`fleet-runner deploy` still follow the fleet deployment contract and use the
canonical deployment builder until that separate path is explicitly migrated.

As of 2026-10-14 `ci.0mcp.com` has no usable `0exec-builder-mcp-agent`
capacity: its online agents are its own VM 130 build worker and its staging
runtime worker; `fleet-runner woodpecker queue --plane 0mcp` shows the live
pool. The
control-plane hostname never determines the physical execution host; use
`bin/ci_execution_report.py` for deterministic attribution.

## Install a cross-host agent

1. Copy `templates/woodpecker-cross-host-agent.compose.yml` to a root-owned
   directory on the execution host.
2. Create one Woodpecker agent registration per worker. The API returns a
   random token; store it in Fleet Secrets with the exact consumer
   `woodpecker-agent-<registration-id>`, then write the token to a separate
   root-owned file with mode `0600`. Do not place the server's
   `WOODPECKER_GRPC_SECRET` on an agent.
3. Copy `templates/woodpecker-agent-token.path.env.example` to the Compose
   `.env` file and set the token file path plus the registration ID. The file
   contains no credential.
4. Put the remaining non-secret values below in the Compose `.env` file or
   process environment:

   ```text
   WOODPECKER_SERVER=<private-proxy-address>:9000
   WOODPECKER_AGENT_NAME=<stable-physical-agent-name>
   WOODPECKER_AGENT_SITE=<physical-site-label>
   WOODPECKER_MAX_WORKFLOWS=1
   ```

   For a general remote fleet worker, use a stable `WOODPECKER_AGENT_NAME` and
   a non-sensitive `WOODPECKER_AGENT_SITE` label. Keep `repo=*` and
   `backend=docker` in its labels. The shared fleet template also includes
   `lv3=true` so labeled workflows can route across all eligible agents on the
   `ci.0exec.com` pool. Use the worker only for repositories authorized there.

5. Validate with `docker compose config --quiet`, start the agent and confirm
   its stable name in `GET /api/agents`.

Run a rotation from the 0exec builder with its root-only Woodpecker API token
file and the Fleet Secrets/API-key admin credentials loaded into the process
environment. Replace one online worker at a time, using its exact agent ID,
Compose file, and service name:

```sh
sudo fleet-runner woodpecker agent rotate <registration-id> \
  --compose-file /opt/woodpecker/<compose-file> \
  --service <compose-service> --worker-local
```

For a worker on another host, use `--worker-ssh-target <saved-ssh-target>` and,
when needed, `--worker-ssh-bastion <saved-ssh-bastion>` instead of
`--worker-local`. The command records global queue counts and checks the
selected agent's tasks and heartbeat, creates a no-schedule replacement, writes
the random token to its registration-specific Vault consumer, pauses only the
selected agent, rechecks its assignments, installs the token through stdin,
verifies an identity-matched heartbeat, enables the replacement, and deletes
the old registration. Pending and running jobs on other agents continue. It
refuses a globally paused queue, assigned work on the selected agent, or an
offline worker. It changes only `ci.0exec.com`; do not use it for
`ci.0mcp.com`.

The `fleet-runner woodpecker agent retire` and `resume` verbs are disabled.
Finish or retire a cutover only through the exact durable reconcile journal.

If the replacement heartbeat was not verified, repair the worker's token file
or Compose connection first.

The worker receives only `WOODPECKER_AGENT_SECRET_FILE`; the control-plane JWT
signing secret remains on the server. The helper never copies secret-bearing
Compose content. If Compose validation or restart fails inside the helper, it
restores the original bytes from process memory. If the worker restarted but
its new heartbeat cannot be verified, the replacement registration and Vault
token remain unschedulable so recovery can continue forward without reviving a
shared token.

Do not use Compose replicas for controller-managed agents. Replica container
IDs are unstable, so declare explicit services or separate agent stacks with
stable `WOODPECKER_HOSTNAME` values.

## Private transport across overlapping subnets

When sites reuse private address ranges, expose only the Woodpecker gRPC port
on the control-plane site's Tailscale address. Render and install
`woodpecker-private-proxy@.socket.tmpl` and
`woodpecker-private-proxy@.service.tmpl` on that site's bastion. Instantiate
port 9000 so the agent receives gRPC without exposing it publicly; the
controller reads each worker's node-exporter through a loopback SSH tunnel to
that worker's port 9100.

If the agent VM is not itself a Tailscale node, render
`woodpecker-private-route.sh.tmpl` on its bastion and install it with
`woodpecker-private-route.service`. The rule must contain
one exact agent source address, one exact Tailscale destination and only ports
9000/9100. Port 9000 is gRPC; port 9100 is node-exporter for the controller.

Never commit the rendered templates: they contain private routing coordinates.

## Run one controller per control plane

Install the controller executable, copy
`templates/woodpecker-load-controller@.service`, and create one JSON config and
root-managed token file per control plane. Do not enable an instance yet: the
unit template starts the controller with `--apply`, so an enabled instance
changes agent `no_schedule` flags straight away. Dry-run first, as described
below.

Use configuration version 2 to group one physical host with all of its
Woodpecker agent names. Agent names identify membership in a host group; the
controller tracks and updates every matching live agent ID. Names must be
unique across host groups. This avoids treating duplicate agent registrations
as one worker or counting several containers on the same host as separate
capacity.

Configure the 0exec pool as four physical node groups: `0docker-builder`,
`0mcp-docker-build`, `pve01-amd64-builder`, and `0own-build-worker`. Keep their
private metrics URLs and verified agent aliases in the live config at
`/etc/woodpecker-load-controller/ci.0exec.json`; do not put rendered private
addresses or tokens in Git. The current controller service is the
`woodpecker-load-controller@ci.0exec` instance. Keep the separate
`ci.0mcp.com` controller and queue independent. It does not change scheduling
on `ci.0exec.com`; each control plane can only drain agents registered to it.

A node may carry `expires_at` as a UTC timestamp in `YYYY-MM-DDTHH:MM:SSZ`
format. At or after the deadline the controller marks every matching agent
`no_schedule`, even if this would take that plane below its normal minimum
schedulable-node count. This gate stops new work and does not cancel workflows
already running on the worker. A malformed non-empty expiry also fails closed
and drains the node. Clearing or extending the deadline does not automatically
resume agents that the expiry gate closed; review the lease and deliberately
clear `no_schedule` after the extension is verified.

Start with `--once` and without `--apply`. Confirm every configured agent name
appears, each host's metrics URL succeeds, and the host-level observations match
the physical topology. For a host reachable only through Tailscale userspace
networking, configure the controller service with an HTTP proxy and an explicit
`NO_PROXY` list for its Woodpecker API and directly reachable metrics endpoints.
After validating the dry run and checking the schedulable-host minimum in each
config (a minimum of 0 means no minimum-capacity guard), enable the supervised,
apply-mode instance of each control plane:

```bash
systemctl enable --now woodpecker-load-controller@ci.0exec
systemctl enable --now woodpecker-load-controller@ci.0mcp
```

The default policy samples every 30 seconds, drains after
ten overloaded samples, restores after twenty healthy samples, and keeps at
least one physical host schedulable.

For a graded node, a full node drain still requires the complete configured
`resume_samples` recovery window before any controller-managed agent reopens.
After that, agents reopen one at a time using the graded admission interval.
A partially reduced node that was never fully drained continues to use the
graded interval independently. The full-drain recovery barrier is recorded
before the drain request, including when its response is lost; new pressure
restarts the recovery window. Operator-held agents are not reopened.

A resume level applies only to a signal that closed the host: it is latched
(`latched_breaches` in the state and in `node_observed`) when its breach lasts
`stop_samples` (at once for physical memory and critical backing storage) and
released at its resume level. Other signals only need to stay below their stop
level, so a disk resting between stop and resume cannot hold slots closed
forever. When slots the controller closed stay closed although headroom asks for
them for `under_target_alert_seconds` (default 900), it logs `node_under_target`
with the reason, once per period:
`journalctl -u 'woodpecker-load-controller@*' -o cat | grep node_under_target`.

### Gate guest-backed workers on hypervisor storage

Guest filesystem metrics do not describe the hypervisor filesystem that stores
their virtual disks. For each guest whose writes can exhaust shared host
storage, add an optional backing_storage object to that v2 node entry or v1
agent entry. It requires a separate node-exporter metrics URL, the exact
filesystem_mountpoint and filesystem_device labels, disk_stop_pct,
disk_resume_pct, and a positive minimum_free_bytes floor. See
templates/woodpecker-load-controller.example.json for a placeholder example.
The selector accepts exactly one matching available/size metric pair; absent,
ambiguous, malformed, or mismatched telemetry is treated as unsafe.

The backing filesystem is critical when its available percentage is at or below
the stop threshold OR its free bytes are at or below the floor. Either condition
immediately drains the configured v2 node group or v1 agent-name group, even
when doing so leaves fewer agents schedulable than the configured minimum.
Missing guest or backing metrics also immediately drains that gated group.
These urgent actions are limited to the explicitly configured group; normal
guest CPU, memory, and disk drains retain the minimum-capacity guard. Nodes or
agents without this gate keep the existing guest-only behavior.

Recovery requires the guest CPU, memory, and filesystem metrics to meet their
resume thresholds and the backing filesystem to meet both its resume percentage
and absolute free-byte floor for the complete configured resume_samples
window. The controller restores only registration IDs it recorded as drained.
An ID already held with no_schedule by an operator remains held. The
controller records an ID, and writes its state file, before it sends the
pause. Every replacement checkpoint syncs its file and parent directory, so
later routine snapshots also retain the recovery record across a power loss.
A pause whose response is lost (a read timeout after Woodpecker
applied it) is still restored, and a pause that never landed is forgotten on
the next cycle because the agent is still schedulable. Such a request logs
`agent_drain_unconfirmed` with the agent ID. For v1,
duplicate live registrations with one configured name are evaluated as a
single group, but only controller-managed IDs are restored. Drain only stops
new scheduling; it does not terminate workflows already assigned to those
agents.

For an operational incident requiring a node to remain closed to new work,
set `admission_hold: true` on that v2 node. The controller records and drains
any schedulable agents, keeps its managed holds closed, and does not claim
agents already held by an operator. Removing the hold permits recovery only
after the full healthy sample window, followed by gradual reopening where
configured. The hold does not cancel work already assigned to the node.

The v2 `physical_memory` gate can also use a Prometheus instant query through
an explicitly configured loopback HTTP proxy. Configure a tailnet Prometheus
query URL, exact job, host, instance, fleet and role labels, the expected
physical node name, and bounded age and clock-skew limits. The controller
requests values and original scrape timestamps in one pinned-time query,
requires exactly one fresh series for each value and timestamp from the same
scrape, and treats transport errors, timeouts, redirects, oversized or
ambiguous responses and failed identity checks as unsafe. See the example
configuration. An active `admission_hold` intentionally skips metric polling;
observe the source separately while the hold is in place. This gate does not
replace an aggregate memory limit across concurrent jobs.

Choose mount/device labels and thresholds from the hypervisor's actual node
exporter output and expected peak write bursts. Run a dry-run and verify the
exact labels and observed free bytes before enabling apply. During rollback,
keep the gated agent group unschedulable until backing storage meets both
recovery thresholds; do not let an older guest-only controller restore it
while host storage is still low.

## End-to-end verification

1. Confirm the queue has no unrelated active workflows.
2. Stop the relevant controller briefly.
3. Set `no_schedule=true` only on local agents.
4. Rerun a safe test-only pipeline and verify its workflow `agent_id` resolves
   to the remote agent.
5. Restore the local agents in a `finally`/trap path and restart the controller.
6. On Builder LXC 108, run
   `ci-execution-report --config /etc/ci-execution-report/config.json --limit 100 --include-active`.
   The report classifies pipelines by physical host. Unknown agent IDs remain
   `unattributed`; do not assume they ran on 0docker.
   When registering a worker, add its exact Woodpecker agent name and physical
   host to `ci-execution-report.json`'s `agent_hosts` map and its registration
   ID to `agent_id_hosts`. Keep the ID mapping after rotation or retirement so
   historical runs remain attributable after Woodpecker removes the agent from
   `/api/agents`; remove the name mapping only after that registration stops
   running workflows.

The 2026-08-28 deployment proof reran `services-registry` pipeline 20 on
`0mcp-docker-exec-agent`; it passed. Both local agents were restored afterward.

## Rollback

Stop the new controller instance, set the remote agent to `no_schedule=true`,
and stop its Compose stack. Keep the repository webhook and authoritative
control plane unchanged. Remove the private proxy/NAT service only after the
agent has disconnected and no workflow is running there.

## Graded admission: slots follow headroom (a node's optional `graded` block)

By default the controller is on/off per host: it drains every agent of a host that stays
over a stop threshold and restores them together. That wastes the host in between (it
sat at 12% CPU with work pending because its slots were fixed) and overloads it at the
edge. A node with a `graded` block instead gets a **share of its slots**, 0 to 1, from its
live headroom, and opens or closes ONE agent per step to match it.

```json
{
  "name": "infer-builder-ci",
  "agent_names": ["infer-builder-ci", "infer-builder-ci-slot-2", "infer-builder-ci-slot-3"],
  "metrics_url": "http://<node-exporter>:9100/metrics",
  "graded": {"min_open_slots": 1, "load_per_cpu_full": 0.5, "memory_full_pct": 50,
             "open_samples": 6, "close_samples": 2}
}
```

- Each signal is linear between its *full* level (all slots open) and the node's stop
  threshold (none): normalized load (or CPU %), available memory %, and I/O pressure when the
  node has `io_pressure_*` limits. The scarcest signal decides; an unknown signal never
  limits (same rule as the hard drain). Defaults for the full levels are the resume
  thresholds.
- Slots are the agents' `capacity` (an agent with capacity 3 is 3 slots). Use several
  one-slot registrations on a host to get fine steps. Agents are used in `agent_names` order:
  the first listed closes last. Agents without a fresh heartbeat are not counted.
- `close_samples` consecutive cycles over share close the last open agent;
  `open_samples` consecutive cycles under it (and no hard breach) reopen the first agent the
  controller closed. At least `min_open_slots` stay open. Only agent IDs the controller closed
  are reopened, so an operator's `no_schedule` hold survives.
- The hard path is unchanged and wins: a sustained breach (memory, disk, I/O stop, load stop)
  still drains the whole host, and the recovery then reopens it one agent at a time instead of
  all at once. Running workflows are never killed.
- A node without `graded` behaves exactly as before. Log events: `node_graded`,
  `agent_graded_closed`, `agent_graded_opened`.

### Optional independent CPU busy guard

For version 2 nodes, `cpu_busy` can be configured alongside `load_thresholds`.
It is disabled unless explicitly set; no thresholds are activated by this code.
This example illustrates the schema, not recommended fleet settings:

```json
"cpu_busy": {"stop_pct": 80, "resume_pct": 60, "max_sample_age_seconds": 90}
```

Busy is the increase in CPU time excluding both idle and iowait, divided by the
increase in total non-guest CPU time, summed across cores between two exporter
scrapes. It measures the whole observed node, not just CI, and is not the same
as load per core or PSI. `metrics_url` must address the observed node's direct
node-exporter endpoint, not a caching relay: the wall-clock timestamp records
when the controller received the scrape, not when a relay obtained the data.
It measures the exporter host's CPU only: for example, the current 0pipe-build
exporter runs in VM 100, so this is guest CPU, not CPU of the 0pipe hypervisor.
Other VMs and hypervisor workloads can consume physical CPU independently;
this guest signal alone cannot protect the entire physical server.
Counters must be complete, nonnegative and monotonic,
with unchanged cores/modes and a plausible rate. The interval must be between
one second and `max_sample_age_seconds`; the max age must cover the controller
interval. The first sample, invalid telemetry, a counter reset or a gap longer
than ten times `max_sample_age_seconds` causes fail-closed quarantine; a valid
sample becomes the next baseline. A baseline between one and ten times the max
age means the controller itself was late (slow API calls, aborted cycles): the
average since that sample can still close slots, reopens none and keeps a
`cpu_busy` latch, and `cpu_baseline_late` is logged. Before 2026-12-24 such a
late cycle quarantined every guarded node at once, so a slow ci.0exec closed
about 40 slots while 230 to 300 workflows waited. Existing
workflows continue running. Recovery requires all configured signals to stay
healthy for the full configured recovery window. On graded nodes CPU busy also
limits the share, interpolated between resume and stop; it can reduce capacity
to zero even when load alone looks healthy. Sustained CPU stop closes all
agents after `stop_samples`, overriding the last-node availability floor.
Manual holds are preserved. Enabling this may extend CI queues or quarantine a
node after controller startup or telemetry problems; monitor first and choose
thresholds from actual workload data. Separate controllers, Buildx and
fleet-job do not share an atomic resource reservation with this controller.
The sample is checked immediately before and after each opening response; a
late or ambiguous response triggers a best-effort re-close. A PATCH can still
be applied after the pre-check and before the response returns, and the
re-close can fail or be delayed. Neither instantaneous closure nor an atomic
admission bound can be guaranteed over the API; an ambiguous delayed open may
even arrive after the attempted re-close.

### Deployed with graded admission (2026-10-26)

`ci.0exec.com` now runs the controller with `graded` blocks on two hosts; their extra
agents are one-slot registrations that start paused (`no_schedule`) and are handed to the
controller by listing their IDs in the node's `managed_agent_ids` in the controller state file
while the controller is stopped (a paused agent the controller did not close is treated as an
operator hold and is never reopened).

| Node | Agents (open order) | Slots | Graded limits |
|---|---|---:|---|
| `infer-builder-ci` | `infer-builder-ci` (1 since 2026-10-28, was 3), `-slot-2`, `-slot-3`, `-slot-4` (agent IDs 109-111) | 4 | min 2 open, load full 0.7/CPU, memory full 40%; 5 GiB step cap on all four agents since 2026-10-28 |
| `0mcp-docker-build` (VM 130) | the registered 0exec agent (1), `0mcp-docker-0exec-slot-2`, `-slot-3` (IDs 114, 115) | 3 | min 1 open, load full 0.7/CPU, memory full 55% |
| `0own-build-worker` (VM 610) | `0own-build-agent` (99, now 1 slot), `0own-build-agent-slot-2`, `-3`, `-4` (IDs 116-118) | 4 | min 1 open, load full 0.7/CPU, memory full 50%, I/O full 8%; node I/O stop 45% / resume 25%; 5 GiB step cap on all four agents since 2026-10-28 |

The slot agents run from `/opt/woodpecker-agent-slots` (infer) and
`/opt/woodpecker-ci-0exec-slots` (VM 130), one compose project each, with their tokens in
`/opt/woodpecker-agent-tokens/agent-<id>.token` and in the vault as
`woodpecker_agent_<id>_token`. VM 130 slots keep the 5 GiB per-step memory cap. CT 108 runs no schedulable agent.

Traps met while rolling this out: the controller reaches the tailnet metrics only through the
`HTTP_PROXY` its unit sets, so a hand-run `--once` from a shell times out on `infer-builder-ci`;
a dry run (`--once` without `--apply`) never reaches the graded step, so it proves only that the config loads;
a `concurrency_limit` group on a workflow (the `domainscope-go-integration` group of
go-url-categorizer-api allows one at a time) leaves workflows pending for hours with free slots, which is the
workflow's own limit and not missing capacity.

0own was split on 2026-10-26 (agent 99 paused, drained of its 3 running jobs, recreated with
`WOODPECKER_MAX_WORKFLOWS=1`; its compose project is `own-woodpecker-agent`, so a bare
`docker compose -f ...` in `/opt/woodpecker-agent` starts a SECOND container with the same token
under project `woodpecker-agent`: always pass `-p own-woodpecker-agent`). Its two spinning disks run at 55-67% I/O
pressure from the guests alone (VMs 610, 660, 630), so with the 45% stop limit its slots stay closed
until the disks calm down; that is the intended behaviour, and it shows 0own is not a CI baseline host.

## Failure breaker: an agent that cannot run workflows stops taking them (top-level `failure_breaker`, version 2)

The load signals read a quiet host when an agent fails every workflow within seconds, and Woodpecker agents
pull work, so that agent is first to ask for the next one. On 2026-12-15 two infer slots were re-limited
with a memory setting the Docker daemon rejects (`Minimum memoryswap limit should be larger than memory
limit`): in one hour they failed 592 workflows in under 90 s each and pulled 706 of the plane's 824
workflows, every one a red pull request that had to be re-run. Nothing in the controller could notice.

The breaker reads the one field that separates an agent that cannot run workflows from a test that fails:
the workflow's own `error`, set when the backend could not start or keep the workflow and never for a
step's exit code. Over 7 days that field was non-empty for 599 of 28,013 workflows, 592 of them in that one
hour; the other seven were single Docker daemon errors on seven different agents.

```json
"failure_breaker": {}
```

An empty object turns it on with these defaults; any key may be set, all are positive integers except
`enabled` (`false` switches it off while leaving the block in the file):

| key | default | meaning |
| --- | --- | --- |
| `window_seconds` | 600 | errors older than this are forgotten |
| `max_errors` | 5 | errored workflows of one agent inside the window that close it |
| `probation_max_errors` | 2 | the same for an agent that was closed before and has not been clean for `forgive_after_seconds` |
| `hold_seconds` | 900 | first hold; every further trip doubles it |
| `max_hold_seconds` | 7200 | upper bound of the doubling |
| `forgive_after_seconds` | 3600 | a clean stretch after the last trip forgets the agent |
| `max_pipeline_reads` | 60 | pipeline records read per cycle (see below) |
| `max_read_seconds` | 15 | no new pipeline read starts after this; the rest wait for the next cycle (`breaker_read_budget_spent`) |

What it does, each cycle, before the nodes are read:

1. Reads the API's user feed (the 50 latest pipelines, about an hour of traffic) and, for every pipeline
   that failed, errored, was killed or still runs, its record. A finished pipeline is read once, a running
   one every cycle, at most `max_pipeline_reads` per cycle. Each errored workflow is counted once by id.
2. An open agent of a configured node with `max_errors` errored workflows in the window is closed
   (`no_schedule`) and logged as `agent_drained` with `reason: failure_breaker` (so the hold report sees it),
   with the error text, count, trips and hold length.
3. The agent is **not** added to `managed_agent_ids`, so neither the graded step nor the restore path can
   reopen it before the hold ends. It is the same record-first rule as a drain: the hold is saved before the
   PATCH, and a close whose response was lost is retried each cycle until it lands.
4. When the hold ends the agent is handed to the normal admission (added to `managed_agent_ids`, event
   `agent_breaker_released`) and reopens under its node's own gates. From then on `probation_max_errors`
   errors close it again for twice as long, so a still-broken agent costs about two failed workflows per
   round instead of hundreds.
5. An operator who opens a held agent by hand wins: the hold is dropped (`agent_breaker_hold_overridden`)
   and the controller does not close it again. An operator's own `no_schedule` hold is never touched.

It only ever closes agents that a configured node lists, never the last-open check of
`minimum_schedulable_nodes`: a plane whose every agent fails is better queued than red. Detection fails
open: if the feed cannot be read the controller logs `breaker_feed_error` and keeps enforcing the holds it
has, and a defect inside the breaker is logged as `breaker_error` and cannot stop admission. Dry-run
(without `--apply`) logs `agent_breaker_would_trip` and changes nothing. State lives under the top-level
`breaker` key of the state file (`errors`: workflow id to agent id, time and text; `agents`: trips, last
trip, `held_until`, `confirmed`). Version 1 configs cannot use it (validation refuses the key).

To see it work without waiting for an incident, read `breaker_agent_errors` lines (one per agent with any
error inside the window) from `journalctl -u woodpecker-load-controller@ci.0exec -o cat`.

Rollback: delete the `failure_breaker` block (or set `"enabled": false`) and restart the instance; a closed
agent is then an operator hold, so reopen it with `PATCH /api/agents/<id>` or by seeding it into
`managed_agent_ids` the way the 0pipe3 slots were reopened.

## Memory budget per builder (measured 2026-10-28)

Slots are not the only thing that limits a builder: its RAM is. Every CI builder VM has about 12 GiB
(`0mcp-builder` 11.9, `0own-build-worker` 11.4, `infer-builder-ci` 11.9, CT 108 11) with 20, 10, 30 and 8 cores, so
cores say nothing about how many builds fit.

**What a build costs.** From the build sampler over 24 h: the median build peaks at 0.4 to 0.6 GiB, the 95th percentile at
4.5 GiB, about 90 builds a day go above 4 GiB, about 15 above 5 GiB and 2 above 6 GiB, nearly all of them in
`go-url-categorizer-api` and `hub_scrapetheworld_org`. One `node` step grew to 10 GB (killed 34 times on infer and 13 on 0own in
24 h). A few heavy builds at once exhaust a VM, and a whole-VM OOM is far worse than the build it kills: load 265, ssh and
node_exporter time out, the controller's `fail_closed_on_metrics_error` drains the host, and innocent steps die with it.

**What happened on 2026-10-28.** The main agent of `infer-builder-ci` was raised from 3 to 7 workflows at 01:24Z (the backup
`compose.yaml.bak-pre-cap7-20261028T0124Z` on the VM), most likely to work off a backlog. Kernel OOM kills there went from 2 in
the six hours before to about 35 a day (37 whole-VM kills in 24 h; 0mcp-builder 24 whole-VM plus 31 kills of containers that hit
their own 5 GiB cap; 0own-build-worker 14; CT 108 none), up to 12 builds ran at once, and the queue grew from 46 to 154
pending: kills mean retries, retries mean a longer queue. A 7-slot agent is also a coarse unit for the graded controller:
`min_open_slots: 2` is met by opening the whole 7-slot agent, so seven builds arrive together. The slot agents crash-looped
(exit 137, about once a minute, 100+ restarts) and every crash left a workflow as `running` in the server database
(agent 109, capacity 1, showed 7; agent 101 had 50 rows 12 days old), so **the `running` count in the database is not load**:
count the step containers on the VM (`docker ps --filter name=wp_`).

**The rule.**

1. One-slot agents, and at most **4 builds at once per 12 GiB VM counting every agent on it**, whichever Woodpecker server it
   belongs to (the 0mcp VM also runs the ci.0mcp agent; the 0own VM also runs a Forgejo agent).
2. Every agent sets `WOODPECKER_BACKEND_DOCKER_LIMIT_MEM` and `WOODPECKER_BACKEND_DOCKER_LIMIT_MEM_SWAP` to `5368709120`
   (5 GiB, the cap VM 130 already had), so a runaway step dies alone and fast instead of thrashing the VM.
3. Do not raise `WOODPECKER_MAX_WORKFLOWS` to chew a backlog: capacity beyond the budget makes OOM kills, which make retries.
4. Watch the OOM panels on CI Operations (`node_vmstat_oom_kill{role="ci-builder"}`) and tell the two kinds apart in the VM's
   kernel log: `CONSTRAINT_NONE` is the VM running out of memory, `CONSTRAINT_MEMCG` is a capped container.

Why 4 and 5 GiB, as a model rather than a measurement (about one build in ten is heavy at about 5 GiB, the rest about
0.5 GiB, independent): the chance that two or more heavy builds run at once is 1% with 2 busy slots, 2.8% with 3, 5.2% with 4,
11% with 6 and 34% with 12, and two heavy builds plus the VM's own 1.5 to 2 GiB already fill 12 GiB. With 4 slots and the cap a
whole-VM OOM needs three heavy builds at once (0.4% when all four slots are busy); without the cap a single runaway is enough.

**Changing a builder's slots or cap (worked on infer: about 22 minutes from drain to reopen, almost all of it waiting for builds to finish).** Drain the open agents of that VM through
the API (`PATCH /api/agents/<id>` with `{"no_schedule": true}`, the controller's own token; the controller never reopens an
agent it did not close, so reopen them yourself afterwards); wait until the VM's step containers are down to its own leftovers;
back up the compose file (`compose.yaml.bak-pre-<change>-<UTC>`), edit it, and recreate with the project the container really
belongs to (read it from the container's `com.docker.compose.project*` labels: a bare `docker compose` in the wrong directory
starts a second container with the same token). Projects: infer `infer-builder-ci` (`/opt/woodpecker-agent`) and
`woodpecker-slots` (`/opt/woodpecker-agent-slots`); 0own `own-woodpecker-agent` (`compose.yml` and
`woodpecker-agent-ci-cache.override.yml`) and `woodpecker-0own-slots`; 0mcp `woodpecker-0exec-agent`
(`/opt/woodpecker-ci-0exec-agent`), `woodpecker-0exec-slots` (`/opt/woodpecker-ci-0exec-slots`) and the ci.0mcp agent
`woodpecker` (`/opt/woodpecker`). Check the environment of each agent, exactly one container per agent, restarts staying 0 and
the kernel's `oom_kill` counter (`/proc/vmstat`) not moving. Result on infer: the crash loop stopped (restarts 0/0/0/0 over four
minutes), load fell from 22 to 6, `MemAvailable` held at about 9 GiB, new step containers carry the 5 GiB limit, no OOM kill.
Then 0own, the cap only (every agent there was already one slot): 8 minutes, every step container carried the limit, available
memory dipped to 4.5 GiB under a heavy build without an OOM kill, restarts 0, `oom_kill` delta 0 over four minutes. That is a
short window: the OOM panels on CI Operations show whether it holds over a day.

**More RAM, not fewer slots (2026-10-28, evening).** The 12 GiB budget above is what forces few slots, so the better answer to a
long queue is more memory, and two of the three builders had it unused. `qm config` showed `0own-build-worker` (VM 610)
configured for 32 GB but held at 12 GB by its balloon floor, and `docker-build-lv3` (VM 130) configured for 16 GB but
running at 12.9; both hypervisors had about 12 GB free. Raised live, no reboot: VM 610 to 18 GB (`qm set 610 --balloon 18432`,
then `echo "balloon 18432" | qm monitor 610`), VM 130 to 20 GB (`qm set 130 --memory 20480 --balloon 20480` hot-adds the
memory, the monitor line sets the running target), and VM 702 (infer-builder-ci) from 12 to 15 GB (hotplug), after taking 8 GB
back from the page cache of `infer-pg-primary` (VM 701: Postgres itself uses about 25 GB shared plus 5 GB anonymous, 20 GB
of its 58 was reclaimable cache; balloon floor 59392 to 51200, memory pressure stayed 0). The guests put hot-added memory
online by themselves (`/sys/devices/system/memory/auto_online_blocks` is `online`, check it before relying on it).

What to know before doing it again:

* In Proxmox `balloon` is the **minimum**, not the target. Raising it does not make a running guest grow while its host is
  above the 80% auto-balloon threshold: set the target through the QEMU monitor (`balloon <MiB>`) as well.
* Keep at least 4 GiB of `MemAvailable` on the hypervisor. VM 610's host had 12 GB free and VM 130's 13 GB before; both
  held at 7.5 GB after.
* On the 0infer host the memory taken from VM 701 did **not** show up as free: 14 to 17 GiB of its memory is neither VM,
  page cache nor slab, it grew by about 3 GiB while the VMs shrank, and it has direct reclaim running. Do not give VM 702
  more than the 3 GiB already added until that is understood, and do not re-inflate VM 701 (the host might not have the
  RAM to give back). 0infer is 94% allocated: its other VMs have little slack (`infer-runtime` really uses about 18 of 28 GB,
  `infer-tier0` has no balloon).
* CPU is not what the builders lack where it matters: `infer-builder-ci` has 30 vCPUs at a load of about 6; the 0mcp
  hypervisor (24 cores) runs at a load of about 30 and the 0own one (16 cores) at 12 to 15, so there is no CPU to give there.

With the RAM, slot counts went up in proportion (about one slot per 3 GiB, the 5 GiB cap kept): the ci.0exec main agent of
VM 130 from 1 to 3 (5 slots in all), of `infer-builder-ci` from 1 to 2 (5 in all); 0own's agent 99 had a long job and was left at 1
(4 slots, I/O-bound anyway). The `ci_0exec` queue went from 173 pending and 9 running to 106 pending and 21 running within
twenty minutes of the change.

**Where VM 130's Woodpecker agents are configured.** Not by the `woodpecker_runtime` role of `proxmox_florin_server` (that
role manages a server-plus-agent stack). VM 130's host-local configuration is mirrored in git in
`proxmox_florin_server/config/0mcp/docker-build-lv3/` (`files/` is a byte-for-byte copy of the live files, `verify-live.sh`
lists the differences) and `/opt/woodpecker/docker-compose.yml` there is the ci.0mcp agent's compose. Its
`WOODPECKER_MAX_WORKFLOWS=2` is not in that file: it comes from `/opt/woodpecker/openbao/runtime.env.ctmpl`, an OpenBao
template that is not tracked and was changed by hand on 2026-09-01 (backup `runtime.env.ctmpl.bak-pre-workflow-capacity-...`);
an `environment:` entry in the tracked compose overrides it, which is where to set a cap or a different capacity. The
guest inventory in `inventory/host_vars/proxmox-host.yml` says 12 cores and 12288 MB for this VM (live: 20 cores, now
20 GB), so a `provision-guests` run would shrink it: keep that file in step with `qm config`.

**Not done yet.** The ci.0mcp agent on VM 130 has no step cap (`WOODPECKER_MAX_WORKFLOWS=2`, set in the template above): put the two
`WOODPECKER_BACKEND_DOCKER_LIMIT_MEM*` keys in the tracked compose. Routing the heavy repositories to dedicated agents by label
(a workflow that asks for `memory=heavy` runs only on agents that carry it, so one heavy build per VM) needs a `labels:` entry
in `go-url-categorizer-api` and `hub_scrapetheworld_org`.

## Agent records: names and labels must survive (2026-10-29)

`PATCH /api/agents/{id}` stores `name` and `no_schedule` from the body (Woodpecker 3.17); a body with only `no_schedule` stores an **empty name**
(custom labels survive: tested 2026-10-30). The agent keeps running, but the load controller finds agents by name, so it logs `node_missing` for the
node and stops managing its slots (on 2026-10-28 eight infer, 0own and 0mcp agents were invisible for about a day this way). Every script that
PATCHes an agent must send `name` and `no_schedule` (the controller also sends `custom_labels`, as a safeguard). fleet-runner's `UpdateAgent`
already sends the name.

**Self-heal (2026-10-30).** The service runs the check with `--repair --state /var/lib/woodpecker-agent-names/state.json`: it remembers each agent's
name by id and, when a record's name is empty, PATCHes the remembered name back (with the record's own `no_schedule` and labels, so a caller's
drain stays). A wipe is undone within a minute. `woodpecker_agent_names_repaired_total` counts restores: a rise means some caller still PATCHes
without a name (found 2026-10-30 in the nginx access log on VM104: `curl/8.5.0` calls from inside CT108 that pause and unpause agents around
docker or slot changes, with a body that has no `name`). An agent whose name was never seen stays unnamed and alerts.

`bin/woodpecker_agent_names_check.py` (install: `templates/woodpecker-agent-names-check.{service,timer}`, one run a minute on the controller host)
writes `woodpecker_agents_unnamed`, `woodpecker_agents_without_labels`, `woodpecker_load_controller_missing_agents{node}` and
`woodpecker_agent_names_check_up` per plane to the node-exporter textfile directory. The alerts are in proxmox_florin_server
(`fleet-woodpecker-agent-records.yml`). Repair of an emptied name: restart the idle agent (it re-registers `WOODPECKER_HOSTNAME`; check
`GET /api/agents/<id>/tasks` is empty first). A stale entry in a controller config (agent gone for good) is removed from the config, with a backup.
