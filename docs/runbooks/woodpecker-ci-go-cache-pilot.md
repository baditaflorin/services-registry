# Shared Go and npm caches on one Woodpecker agent (pilot)

Every fleet Go repository runs the canonical template
(`templates/woodpecker-go-ci.yml`): a fresh `golang:<ver>` container, then
`go build ./...` and `go test ./...`. Nothing survives between runs, so each run
downloads every module and recompiles every dependency, and `go test` can never
reuse a result. This pilot makes one agent host keep three caches on disk and
mount them into every step it starts. No repository changes.

## Why this should help (evidence, not promises)

OBSERVED 2026-10-17, read from the services registry and GitHub commit statuses:

- 374 Go container repositories. In a random sample of 11 `go.mod` files, 94% of
  the `module@version` entries appear in at least 3 repositories, 40 of 61
  distinct module versions appear in all 11, and only 1 of 60 modules differs
  by version (go-common v0.102.56 vs .57). One repository's compile work is
  therefore mostly another repository's cache hit.
- 65 successful workflow runs across 12 of those repositories: median 37 s, mean
  53 s, p90 85 s. Queue wait is a median 3 s but p90 537 s (bursts, for example a
  fleet-wide dependency bump). So caching shortens the 53 s; it does not fix
  bursts. See "What this does not fix".
PREDICTED, not yet measured: how much of the 53 s is download and compile. The
benchmark and the report below exist to turn that into a number before anything
is widened.

## What "agent level" means

Woodpecker has one server (`ci.0exec.com`) that receives GitHub webhooks and
schedules work, and agents: a `woodpeckerci/woodpecker-agent` container on each
build host. The agent starts a fresh Docker container for every pipeline step on
its host's Docker daemon (through `docker.sock`). The agent's own environment is
where host-wide behaviour is set, and one setting there reaches every repository
that runs on it, with no change to any of them.

The setting is `WOODPECKER_BACKEND_DOCKER_VOLUMES`: a comma separated list of
`host:container` mounts added to every step container. Verified in the Woodpecker
source (`pipeline/backend/docker/docker.go`, `StartStep`:
`hostConfig.Binds = DeduplicateStrings(append(hostConfig.Binds, e.config.volumes...))`):
it applies to every step, with no per-repository trust check (that check only
looks at a `volumes:` key written in a workflow file). Confirm it on the live
host with step 3 below, because the agent version on the hosts is older than the
source read.

## The change

| Piece | Where | Effect |
|---|---|---|
| `templates/woodpecker-agent-ci-cache.override.yml` | compose override for ONE host | mounts `go-build`, `go-mod`, `npm` into every step |
| `templates/woodpecker-agent-ci-cache.env.example` | the agent's `.env` | cache root and caps |
| `scripts/ci-cache/install-host.sh` | pilot host | checks Docker and free disk, creates the directories, prints the next commands |
| `scripts/ci-cache/apply-agent.sh` | pilot host | switches the agent (or rolls it back) only in a real idle window, health-checked |
| `scripts/ci-cache/prune.sh` | pilot host, daily | keeps each cache under its cap |
| `scripts/ci-cache/bench.sh` | pilot host | cold, warm and warm-from-another-repo timings plus peak memory, no API needed |
| `bin/ci_cache_pilot_report.py` | anywhere with a Woodpecker token | before/after against the other agents |

The base agent template is deliberately untouched, so no other host changes. The
per-repository template is untouched too: the mounts sit at the default paths of
the official `golang` and `node` images running as root
(`/root/.cache/go-build`, `/go/pkg/mod`, `/root/.npm`), which is how the fleet's
workflows already run them.

## Procedure (one host)

Pick the host with the most free disk and enough memory for its slot count. The
runbook `woodpecker-cross-host-capacity.md` lists the schedulable agents and their
slots; do not change `WOODPECKER_MAX_WORKFLOWS` as part of this pilot.

**Recreating the agent kills every step it is running** (they exit 137 and the
workflows are reported as canceled), and a busy host is rarely idle. That is why
the switch is a held, waited, health-checked step and not a plain `docker compose
up -d`. Hosts also differ from the registry template: use the host's real compose
file, service and project names (`docker ps` shows the project in the container
name; `docker inspect` shows it as the label `com.docker.compose.project`).

1. **Before numbers.** On the host, from an existing checkout of a representative
   Go repository and a second, different one:

   ```sh
   scripts/ci-cache/bench.sh --src ~/work/go_example_a --other-src ~/work/go_example_b
   ```

   Keep the output. `cold` is today's cost, `warm` a re-run of the same commit,
   `warm-other` a repository's first run once the fleet has built the shared
   dependencies, and `peak_mem_MiB` is the container's peak memory in each case.
2. **Prepare the host** (dry run first; it validates the service name against the
   compose file and writes the override for THAT service):

   ```sh
   scripts/ci-cache/install-host.sh --compose-dir /opt/woodpecker-agent \
     --compose-file compose.yml --service woodpecker-agent --project <project>
   sudo scripts/ci-cache/install-host.sh --compose-dir ... --apply   # same flags
   ```
3. **Hold the agent** in Woodpecker (Admin > Agents > the agent > "No schedule", an
   admin action) and wait until it has no running workflow
   (`fleet-runner woodpecker queue --plane 0exec`).
4. **Switch it:**

   ```sh
   scripts/ci-cache/apply-agent.sh --compose-dir /opt/woodpecker-agent \
     --compose-file compose.yml --service woodpecker-agent --project <project>
   ```

   It waits for a real idle window (no container with the label `wp_uuid`), changes
   nothing if none comes, recreates only the agent and rolls back by itself if the
   agent is not healthy. Then release the hold and note the cutover time it wrote
   (`.ci-cache-cutover`, UTC).
5. **Prove the mounts reached the steps.** A step container started after the
   switch must list the three binds:

   ```sh
   docker inspect "$(docker ps -q --filter label=wp_uuid | head -1)" \
     --format '{{range .HostConfig.Binds}}{{println .}}{{end}}'
   ```
6. **Existing schedule.** The deployed pilot currently runs daily:
   `scripts/ci-cache/prune.sh --root /var/cache/woodpecker-ci`, for example with the
   systemd timer in `templates/woodpecker-ci-cache-prune.{service,timer}` (install
   steps in the service file's header; 03:15 UTC, low priority). Go also trims its
   own build cache entries that were unused for 5 days; this is the hard cap. A cache
   still over its cap after the prune makes the script exit 3 (the unit shows as failed),
   and `--prom FILE` writes the sizes for `templates/prometheus-ci-cache-prune.rules.yml`
   (see "Switching the cap alert on" below). The script can overlap active builds;
   do not add or increase scheduled runs without the barrier in the safety note below.
7. **Measure after 3 days** (so enough runs land on the pilot):

   ```sh
   python3 bin/ci_cache_pilot_report.py --plane ci.0exec.com \
     --pilot-agent <agent name> --cutover <cutover UTC> --repos-file go-sample-repos.txt
   ```

   Without a Woodpecker API token, the same method runs through `fleet-runner`'s read-only
   verb for one repository, and adds a per-step table:

   ```sh
   python3 bin/ci_cache_pilot_fleet_runner_report.py --repo owner/name \
     --first <first pipeline number> --last <last> --pilot-agent-id <id> --cutover <cutover UTC>
   ```

## Current safety and monitoring limitations (2026-11-25)

**0own BuildKit cleanup trial (2026-11-25):** A six-hour timer for native
BuildKit cache pruning was briefly installed but disabled after its first real
run. Host I/O full-stall PSI was 3.5% and guest PSI 0.3% before the run; during
the run guest full-stall PSI rose to 57%. The prune was interrupted and the
timer disabled. No Woodpecker step containers were observed at the time. The
initial host and guest PSI gates did not bound the I/O generated by the prune
itself. The host's BuildKit was already near the documented default 100 GB
maximum. Do not re-enable a periodic prune on this shared HDD host until an
ongoing I/O bound has been demonstrated and verified against live workloads.
The interrupted trial removed some cache, but the amount was not established.

The script on 0pipe-build was copied byte-for-byte to the separate reference
`scripts/ci-cache/variants/0pipe-prune.sh` after it was found to differ from the
generic `scripts/ci-cache/prune.sh` (SHA-256
`cb5ee642cff9aa2882c53b0066dbde9a33e966d9ba9c9594369499db33e37ea8`).
The generic version is used by the existing service template and matches the
observed 0own-build-worker script (SHA-256 `9150b2335c7bbc558f4f3961658a4497154f999f723561264c452eb517a40a22`).
On 2026-11-25, the deployed scripts on infer-builder-ci and docker-build-lv3
matched the 0pipe variant's SHA-256 as well; their unit flags differ.
This reference does not deploy or select the 0pipe variant anywhere, and does
not establish which version unexamined hosts run. The live 0pipe unit still ran
once per day when this was written (2026-11-25); the 0pipe3 build VM that replaced it
is covered in "2026-12-18: six-hourly prune and Go caches in Docker volumes" below.

**Pruning can overlap builds.** No shared admission barrier currently prevents
Woodpecker, fleet-job, Buildx or other clients from using a cache during a prune.
The Go module cache is pruned by modification age, which does not establish that
a module is unused. The build and npm cache file checks likewise do not lock out
readers. The script has no lock against other invocations. A one-time process
check or a lock held only by the prune process does not close these races. This
paragraph was written on 2026-11-25 and asked for an exclusion protocol before
any prune ran more often; see "2026-12-18: six-hourly prune and Go caches in
Docker volumes" below for what was tested since and why the go-build and npm
trims now run every six hours on 0pipe3. The module cache part of the warning
still stands.

The `ci_cache_prune_size_bytes` and `ci_cache_prune_over_cap` series report the
sizes *after* the last completed run; between runs they do not measure the growing
cache or show an intermediate cap breach. Monitor root filesystem free space
independently, including the daily low point. On 2026-11-25 0pipe-build's last
seven days had a minimum of about 127 GiB available; after its 03:17 UTC prune
completed at 03:41 UTC, it had about 263 GiB available. A linear forecast across
the daily cleanup cycle is not a guaranteed exhaustion date.

## 2026-12-18: six-hourly prune and Go caches in Docker volumes

**What happened.** The 0pipe3 build VM filled its root file system on 2026-12-15 and
again on 2026-12-16 (7.8 % free at 22:48 UTC), and the load controller drained all of
its Woodpecker slots at its 10 % stop line. A drained node does no work, so the disk
stayed at 9-14 % until the next 03:15 prune. Three causes:

- The 0pipe3 build VM ran only the base timer (daily 03:15). The old 0pipe host had
  run the same prune every six hours (`fleet-state` `hosts/0pipe/ci-cache`), and that
  drop-in was not carried over in the 2026-12-14 migration.
- 28 slots write 6-8 GB an hour into `/var/cache/woodpecker-ci/go-build` under a full
  queue: 24 GB after one prune, 164 GB 18 hours later. The scheduled runs on
  2026-12-17 and 2026-12-18 trimmed 114 GiB and 141 GiB.
- Two more Go build caches live in Docker volumes that no prune touched:
  `fleet-job-cache-gucapi-gocache` (82 GB on 12-16, 20-40 GB a day at peak) and
  `ci-replay-gocache` (19-22 GB).

**What changed.**

- `variants/0pipe-prune.sh` (the script 0pipe3 runs at
  `/root/ci-cache-pilot/scripts/prune.sh`) takes `--extra-go-cache NAME=DIR:MAXMB`,
  repeatable. The directory must hold the README that Go writes into every build
  cache; any other directory is refused and never touched. The extra caches are
  trimmed like go-build, reported as `cache="extra-NAME"` in the textfile and count
  for exit status 3.
- The same script no longer removes the 256 shard directories (`00`..`ff`) of a Go
  build cache when a trim empties them. Go creates them once, in
  `cmd/go/internal/cache.Open`, when a build starts and never again, so a build that
  is already running would fail its next write into a removed one. The earlier script
  removed 7 of the 256 in the test below.
- 0pipe3: timer `00,06,12,18:15` (hostconf file
  `woodpecker-ci-cache-prune-timer-six-hour`), caps `go-build` 28 GB, gucapi 30 GB,
  ci-replay 12 GB (`woodpecker-ci-cache-prune-caps`), start timeout one hour
  (`woodpecker-ci-cache-prune-timeout`). Worst case between runs is the cap plus six
  hours of growth (28 GB + 48 GB for go-build, so about 76 GB) instead of 164 GB.
- The script is deployed by copying it to the host; its SHA-256 is
  `93738fb8f0ad12959aaec6b2c93a315d69c216bb95bac3981a12732f56968b8b`.

**Tested against running builds.** Two containers (`golang:1.26`) shared one
`GOCACHE` and ran `go build std cmd/go` without `-a`, so each reads what the other
wrote, six times each, while the script trimmed the same directory every two seconds
down to a 20 MB cap (anything older than 30 seconds is eligible; production caps are
1000 times larger). The earlier script (sha `cb5ee642cff9`): 12 builds, 0 failures,
103 trim runs, 249 of the 256 shard directories left at the end. The new script: 12
builds, 0 failures, 104 trim runs, all 256 shard directories left. Both ran on
2026-12-18 on the 0pipe3 build VM next to production load.

The earlier script had 0 failures although it removed 7 shard directories, because
every `go build` re-creates all 256 when it opens the cache (`cache.Open`). A build
that is already running does not: `copyFile` opens its target with `O_CREATE` and no
`MkdirAll`, so a write into a removed shard directory fails with ENOENT and fails the
build. The 20-second test builds did not hit that window, which is why the change
above keeps the directories instead of relying on the test. The test does not prove
that a deletion can never hit an entry a build is about to read, only that none did in
24 builds and that Go treats a missing entry as a miss.

**What is still open.**

- The module cache (`go-mod`) is still pruned by directory age only (14 days) and only
  above its cap (5.6 of 6.1 GB on 2026-12-18). A faster schedule detects the crossing
  earlier; it does not make a deletion of a module a running build reads any safer.
- A new Go cache volume (any `fleet-job-cache-*-gocache`, `ci-replay-gocache`
  neighbours) is not capped until it is added to the unit's command line. A volume
  with another layout (`fleet-job-cache-hubrf-go` holds `build/` and `mod/`) has no
  README at its root and is refused by design.
- I/O cost of a six-hourly run. The trial note above ("do not re-enable a periodic
  prune ... on this shared HDD host") is about the old 0pipe host. 0pipe3's guest sees a
  non-rotational virtual disk (what backs it on the hypervisor is not established
  here); its manual run of 2026-12-15 deleted 144 GB in 22 minutes and its scheduled
  runs of 2026-12-17 and 12-18 completed under the unit's `nice 19` and idle I/O class.
  The first six-hourly runs are watched (guest I/O pressure, controller state) and the
  result is added here.
- Other build hosts were not looked at. Over 60 hours the lowest free space was 5.2 %
  on both 0mcp build nodes, 4.9 % on the Kamatera node and 10.0 % on infer-builder-ci.
- Rollback on 0pipe3: restore the previous `caps.conf` ExecStart line, remove the
  timer drop-in, `systemctl daemon-reload`; the old script still runs with the old
  command line (backup `prune.sh.before-extra-go-cache-20261218`).

## What the first run on a real host showed

OBSERVED on the pilot host, 2026-10-17 (one run each, host busy):

| Case (fleet Go service, `golang:1.25`, `go build ./... && go test ./...`) | Seconds | Peak memory |
|---|---|---|
| cold: empty caches, today's cost | 67 | 1221 MiB |
| warm: same commit again | 12 | 218 MiB |
| warm-other: first run after a different service warmed the caches | 26 | 432 MiB |

A warm cache cut a run by 61% to 82% and its peak memory by 65% to 82%. These are
single runs on a busy host; repeat before quoting them.

Second switch, with `apply-agent.sh`, OBSERVED the same day: it waited for a real
idle window (the whole CI plane happened to be quiet), recreated only the agent, and
cancelled no pipeline. Every one of the first 12 step containers started afterwards
(clone plugin, `golang`, `node`, `postgres` and `pgvector` service containers)
carried all three cache mounts, the caches reached about 2 GB in the first ten
minutes, host memory stayed flat, and no pipeline failed or was cancelled in the
following ten minutes. Steps started before the switch had none of the mounts,
which is the control. This verifies the mechanism; the speedup on real pipelines
is what `ci_cache_pilot_report.py` still has to show after a few days.

A same-host A/B on the real pipeline path (OBSERVED, three runs): a throwaway
workflow pinned to the pilot agent built and tested the public `go-common` with the
mounted caches bypassed, then with them on, in one pipeline.

| Run | cache bypassed | cache on, first | cache on, re-run | peak memory (bypassed / on / re-run) |
|---|---|---|---|---|
| 1 | 44 s | 18 s (-59%) | 1 s | 1331 / 475 / 132 MiB |
| 2 | 33 s | 3 s | 1 s | 1445 / 128 / 127 MiB |
| 3 | 31 s | 1 s | 1 s | 1553 / 143 / 141 MiB |

Only run 1 is a true "first run" (runs 2 and 3 re-ran the same commit, so their
cache-on rows are warm re-runs). Cache bypassed is today's cost: 31 to 44 s and about
1.3 to 1.6 GB. All steps built and tested successfully. This meets the "at least 25%
faster" and "no memory regression" criteria for this workload; it is one small public
module, so the percentages, not the seconds, are what carries over to other repos.

The same session corrected the procedure, which is why this runbook has the
hold-and-wait step: the first switch used a plain recreate and an idle check on the
wrong container label, and killed pipelines that were running (a long Go job and
two frontend workflows). Also, a pull request whose clone step failed in the same
minutes turned out to be an unrelated merge conflict, so check a failure's cause
before blaming the change.

## What production showed after the first days (2026-10-19)

Method: the token-free report above on one busy repository, 842 pipelines (numbers 8450 to
9570; numbers that answer HTTP 404 do not exist and are not read errors), 4,757 successful
workflow runs, cutover 2026-10-17T10:50:47Z, the pilot agent against the five other agents.
The pilot agent was idle for long stretches (no work on a Sunday and overnight, plus a short
Woodpecker server outage that made it restart), so only 140 workflow runs fall after the cutover.

| Measure | Result |
| --- | --- |
| difference-in-differences effect, all workflows (7 to 8 pairs) | **0.84 to 0.94**: 6 to 16 % faster than the other agents, against the 25 % bar |
| `go` workflow, pilot, after the cutover | median 464 s over 8 runs; the other agents 354 s (before the cutover: 413 s against 275 s) |
| `main-health-go` (build and vet only, the cleanest Go step) | 1 run on the pilot agent so far: 155 s; the others 128 s |

**Reading: inconclusive, and not a pass.** The cache effect cannot be seen because the pilot
host is slower than the other agents at everything, before the cutover as well as after, and
that dwarfs the compile time the cache removes. Median step times after the cutover, pilot
agent against the others: the repository clone 32 s against 11 s; `docs-refs` 29 s against 2 s;
`large-files` 16 s against 4 s; `changelog-format` 31 s against 6 s. These are steps that run for
a few seconds anywhere else, so the cost is per container, not per compile.

Cause found on the host (OBSERVED 2026-10-19): starting a container from a cached image took
6.5 to 10 s (well under a second is normal); the CPU was idle (load 0.75 on 10 cores) while
tasks were stalled on disk I/O 34 % of the time; a synchronous 4 KB write took **35 ms**,
against 1.2 ms and 0.5 ms on two other agents. The host's virtual disk is backed by spinning
disks without a fast log device, so every `fsync` of a container layer, a clone or a cache
file waits for them. Fixing that comes before judging this pilot: re-measure after it.
Synthetic runs on the same host (the "first run" and A/B sections above) are unaffected, they
time only the compile.

### Same day: why the pilot agent gets so little work, and the disk change

**The load controller holds the pilot agent most of the time (OBSERVED).** The load-aware
admission controller stops sending work to an agent whose host has had high I/O pressure for a
while, and resumes it only after about ten minutes in a row with low pressure. A held agent still
shows as online and healthy. From the controller's own journal over 26 hours, the pilot host was
**held 82 % of the time** (2,567 samples about 30 s apart), with a mean I/O pressure between 17 and
79 % an hour. Identical small probe workflows pinned by site label finished in about 6 s on three
other sites while the one pinned to the pilot host waited more than 50 minutes and ran nowhere.
That, more than anything about caching, explains the thin traffic behind the numbers above. An
image builder on the same host (about 750 MB written in 30 s while the agent was held) keeps the
pressure above the resume line.

**Change applied 2026-10-19 20:13:52 UTC:** synchronous-write handling of that VM's disk was set
to "disabled" on the hypervisor (a crash or power loss can lose the last ~5 s of writes; the VM
has a nightly backup; revert with `zfs inherit sync <the VM's disk dataset>`). Same tests before and
after, under similar load:

| Test on the pilot host | Before | After |
| --- | --- | --- |
| synchronous 4 KB write | 47 and 62 ms | 0.4 to 1.8 ms |
| `docker run alpine true`, image cached (median) | 1.9 s | 0.65 s |
| same moment, other agents, same test | 0.3 to 0.4 s | 0.3 to 0.4 s |

The gap to the other agents shrank from about 10-20 times to about 1.6 times. Occasional
multi-second stalls remain (the pool is shared and made of spinning disks); a fast log device in
that pool is the lasting fix.

**Does the hold shrink?** For the first hour after the change the pilot host was still held
(112 samples), which proves nothing. The evening results below are encouraging but short. To judge
the fix over a working day with the controller's own log, run on the controller host:

```sh
journalctl -u woodpecker-load-controller@ci.0exec --since -26h --no-pager -o cat \
  | python3 bin/woodpecker_controller_hold_report.py --node <pilot node> --split 2026-10-19T20:13:52Z
```

and then the token-free pilot report from step 7. If the hold stays near 80 %, the controller's
resume rule (many calm samples in a row) is the next thing to look at, not the cache.

**Measured the same evening, under load (2026-10-19, 2.5 to 3 hours after the change):**

- *Released:* the controller put the pilot agent back in service 68 minutes after the change and
  held it 0 % of the next hour (mean I/O pressure 9 %). The same quiet night hours before the
  change were 100 % held at 29 to 79 % pressure.
- *Under full load:* nine workflows on a scratch branch, six pinned to the pilot host (cold build and
  test of a small public module, four rounds each) and one per other site, with all six slots busy.
  About 45 controller samples: I/O pressure 3 to 82 %, CPU load per core up to 4.9, the breach counter
  peaked at 6 (it needs 10 in a row, and resets on any calmer sample): **never held, no stop proposed.**
- *Per job:* a single run took 69, 79 and 71 s on the other sites. On the pilot host, five at once took
  143 to 262 s each (aggregate throughput only about 1.5 jobs' worth, so still disk-bound under load);
  the run that happened to have the host to itself took 68, 68, 95 and 72 s, the same as elsewhere.
  Two of 24 rounds failed their tests under load (`go build` printed nothing, so it was `go test`;
  the probe discarded the test output, so the failing test is unknown, and 28 later runs with the
  output kept all passed). Two fake-clock tests in `go-common/chromeguard` took 12 s and 4 s in single
  runs under load against 0.1 s normally, which points at disk stalls; other tests in that package wait
  up to 5 s, so they are the suspects. Not proven.
- *Real pipelines after the change* (token-free report, only 9 pilot runs): one comparable workflow
  pair, `large-files`: pilot host 81 s to 32 s while the control agents went 19 s to 21 s (effect 0.36).
  That workflow does no Go work, so it measures the disk fix, not the cache. No Go workflow has two
  runs after the change on the pilot host yet.

Limits: one evening, one load shape, no image builds or nightly backup in the window. The working-day
check above is still the real test.

### The first two working days (2026-10-20, 2026-10-21): better, not fixed

Held share of the pilot host over 07:00-16:00 UTC, from the controller's own log (OBSERVED):

| Day | Held | Note |
| --- | --- | --- |
| 10-19, before the change | 67 % | I/O pressure 25 % |
| 10-20 | 13 % | one held stretch, 07:51-09:09 UTC |
| 10-21 | 42 % | 985 samples, mean I/O pressure 26.5 % |
| 10-22 | 18 % | 1,002 samples, mean 21.1 %; backup-server schedule changed at about 07:50 UTC (below), one old-schedule verify job still ran 07:00-08:00 |
| 10-23 | 0 % | 1,005 samples, mean 14.5 %, no backup-server task inside the window |
| 10-26 | 0 % | 986 samples, mean 12.3 %, 232 backup-server task minutes inside the window (one large VM backup from another site, shifted one hour later in UTC by the clock change) |
| 10-27 | 0 % | 997 samples, mean 7.7 %, no backup-server task inside the window |

Two cautions on reading this table. First, the nightly backup of the pilot VM itself became a weekly
Sunday backup on 10-19, the same day as the disk change (the backup job's own comment says so), so
part of the drop from 67 % may come from that and the data cannot separate the two. Second, the check
is a held share of 15 % or less on three working days in a row, and the backup-server schedule change
below only started on 10-22; the result of that check is stated after the "Applied" paragraph.

So the disk change helped, but one good day was not a trend. What still holds the agent is the
backup server that shares the same two spinning disks (a VM on the same hypervisor, datastore on the
same pool). In a 20 s sample at 07:05 UTC on 2026-10-22 it read 18.5 MB/s, more than all other VMs
together; the build VM wrote 2.7 MB/s. Controller samples from 10-21 00:58 to 10-22 07:07 UTC (3,198),
split by whether a backup-server task (backup, verify, garbage collection or reader) was running:

| | Samples | Held | Mean I/O pressure |
| --- | --- | --- | --- |
| backup server busy | 1,571 | 66 % | 36 % |
| backup server idle | 1,627 | 22 % | 18 % |
| 07-16 UTC, busy | 629 | 63 % | 31 % |
| 07-16 UTC, idle | 370 | 7 % | 21 % |

Long held stretches end where those jobs end (10-21 11:30-12:41 against a verify job that ran
07:00-12:40; 22:18-23:40 against garbage collection 22:00-23:33). Inside working hours the backup
server runs a daily pull-sync to another site at 08:00 UTC (six readers of 10-45 minutes) and weekly
verify slices of 4.5 to 5.7 hours starting 07:00 or 10:00 UTC on Tuesday to Friday; a large VM backup
from another site ran 04:31-11:20 UTC on 10-20. This is a correlation of two logs, not an experiment:
the control is the idle row, where the same host in the same hours was held 7 % of the time.

The lasting remedies are on the storage side (a log device or a special vdev in that pool, or
moving verify, sync and the biggest backups out of 07-16 UTC); neither is part of this change.

**Applied on 2026-10-22 at about 07:50 UTC (by the owner of the backup servers, not by this change):**
the five weekly verify slices moved to the weekend and the five daily pull-syncs moved from 08:00 to
17:00 UTC; both servers were read back afterwards and show the new times. Backup-server task minutes
inside 07-16 UTC went from 464 (10-21) to 60 (10-22) and 0 (10-23). Nightly backups run in local time,
so after the clock change on Sunday 10-25 they run one hour later in UTC (a VM backup from another site on that
Sunday ended at 07:06 UTC, six minutes into the window). A check of 10-26 and 10-27 with the same
target decides.

**Result of the three-day check (2026-10-27, OBSERVED):** the held share over 07-16 UTC was 0 % on
10-23, 10-26 and 10-27 (1,005, 986 and 997 samples), three working days in a row, against the target of
15 % or less and the 42 % of 10-21. Each figure was written to a log by a scheduled read-only run at
17:30 UTC on its own day, from the controller's journal, so it does not depend on a later re-derivation.
What this does and does not show:

- It shows the hold in working hours is gone while the backup schedule stays as changed on 10-22. It
  does not show which of the two changes (the pilot VM's backup going weekly on 10-19, or the verify and
  sync jobs leaving 07-16 UTC) or the disk setting did the work; the data cannot separate them.
- Backup writes alone do not hold the agent: on 10-26 a VM backup from another site ran 232 minutes inside
  the window and the held share was 0 %. The verify slices and the 08:00 readers of the daily pull-sync
  are the likelier drivers (PREDICTED from the earlier busy/idle table; not tested by putting them back).
- The result is for the backup schedule as it is today. If a verify job or the daily sync is moved back
  into 07-16 UTC, re-run the check above before assuming it still holds.
- This closes the held-share check only. The five acceptance criteria below are separate.

Judge any of them by the number, on the controller host:

```sh
journalctl -u woodpecker-load-controller@ci.0exec --since -30h --no-pager -o cat \
  | python3 bin/woodpecker_controller_hold_report.py --node <pilot node> --daily-window 07-16
```

Target: held share at or under 15 % on three working days in a row. The controller's journal keeps
only about 30 hours, so save each day's figure.

## Acceptance criteria

All five must hold before the setting is applied to a second host:

1. **Faster.** `effect` below 0.75 (at least 25% faster than the other agents over
   the same window) over at least 10 (repository, workflow) pairs.
2. **Not less reliable.** Failed-pipeline share on the pilot after the cutover is
   no higher than on the other agents (check in Woodpecker for the same window).
   A failure that mentions a cache, checksum or "file exists" error counts as a
   failed pilot immediately.
3. **Bounded disk.** The three directories each stay under their caps (`prune.sh` flags;
   defaults 28 GB for go-build, 6 GB for go-mod, 3 GB for npm): the prune journal ends
   every night with `done` and no `still ... cap` line (the one-liner is below), or, once
   the alert is on, `ci_cache_prune_over_cap` is 0 for all three caches and `CiCacheOverCap`
   never fired; or `du -sh /var/cache/woodpecker-ci/*` at the end of day 1, 2 and 3.
4. **No memory regression.** The host's lowest available memory during the pilot is
   no lower than in the three days before (fleet metrics hub), and the `bench.sh`
   peak memory of `warm` is not above `cold`.
5. **Reversible and harmless to switch.** `apply-agent.sh --rollback` is exercised
   once, and neither the switch nor the rollback cancels a pipeline (both are done
   behind a hold).

### Where the five criteria stand (2026-11-06)

Only criterion 3 has a fresh measurement; the others are open, so the setting is not ready for a
second host.

| # | Criterion | State on 2026-11-06 |
|---|---|---|
| 1 | Faster (`effect` below 0.75) | **Open.** The only production figure (0.84 to 0.94, 7 to 8 pairs) was taken before the disk fix and was inconclusive. The difference-in-differences cutover cannot separate the cache from the disk change on the same day; a controlled A/B on the pilot host (cache on versus off in the same hours) would. On a quiet host the cache itself is measured: cold 78 s, re-run 6 s. |
| 2 | Not less reliable | **Not measured** since the hold went away. |
| 3 | Bounded disk (each directory under its cap) | **Was not met until the cap was raised; met on every nightly run measured since (11-02 to 11-06, five runs).** `go-build` ended every daily prune above its 8,192 MB cap from 10-21 to 11-01 (OBSERVED in the prune journal on the pilot host): 18.8, 18.8, 21.6, 27.2, 18.8, 18.0, 23.1, 17.4, 21.4, 14.3, 16.0 and 18.3 GB, against 8.1 and 7.1 GB on 10-19 and 10-20; it stood at 32.8 GB before the 11-01 prune. On 11-01 at 22:02 UTC, on the owner's go, the cap was raised to 28 GB (a drop-in on the prune unit); a run right after read `go-build 21489 MB <= 28672 MB, nothing to do`. `go-mod` (5.1 of 6.1 GB) and `npm` (0.35 of 3.1) were inside their caps throughout. Measured since (OBSERVED in the prune journal, the 11-04 to 11-06 runs read by hand on 2026-11-06, and in Prometheus): the 11-02 prune read `go-build` 25,221 MB; the 11-03 prune, which started at 03:24 UTC after Monday's builds, found it at 42,265 MB, deleted everything older than 1 day (the 0-day step was not needed) and ended at 24,951 MB, 3.7 GB under the cap, with `go-mod` 5,080 and `npm` 358 MB and result success; the 11-04 prune (03:21 UTC) found 27,623 MB, 1,049 MB under the cap, and deleted nothing; the 11-05 prune (03:25 to 03:34 UTC) found 29,932 MB, over the cap, deleted nothing at the 30, 14, 7 and 3-day steps, got under the cap only at the 1-day step (21,066 MB deleted at once) and ended at 8,866 MB; the 11-06 prune ended at 11,088 MB and deleted nothing. All of these runs ended with result success (exit 0), and in Prometheus `ci_cache_prune_over_cap` is 0 for all three caches in every textfile it has read since 11-03 19:00 UTC. Not proven: that is five working days. The cache grows by about 2.2 to 2.3 GB a day (11-04 to 11-05 and 11-05 to 11-06) and the prune deletes nothing until the cap is crossed, so it climbs to the cap and then falls by about 21 GB in one night (11-05); the next day's builds then meet a cold cache, which matters for criterion 1 and has not been measured. At that growth the next crossing is about a week away (PREDICTED). A day whose files of the last day alone exceed 28 GB would end above the cap: the unit then exits 3 and, since 2026-11-06, `CiCacheOverCap` is loaded on the monitoring VM (see "Switching the cap alert on"). No alert has fired on real data yet. |
| 4 | No memory regression | **Not measured.** |
| 5 | Reversible | **Not exercised** (the rollback was never run). |

Why it failed: the historical `prune.sh` deleted by modification age. Modification age did not establish whether a running job was using a file. It logged `still N MB after deleting everything older than 0 days; cap M MB` and exited normally, so nothing alerted. The files used in one working day come to 14 to 27 GB, so a cap of 8 GB could not be reached by age alone. The caps were also never read from the env file that this runbook and the template named: `prune.sh` takes them as flags, so editing the env file would have changed nothing. Fixed here: the `go-build` default is now 28 GB, the template says where the caps really are, and the host got the same value through a drop-in. Built here so that it cannot go quiet again: `prune.sh` now exits 3 with an `ALERT` line when a cache is still over its cap after deleting everything it may (a dry run never does), and `--prom FILE` writes a node_exporter textfile (size, cap and over-cap flag per cache, and the time of the run). `templates/prometheus-ci-cache-prune.rules.yml` turns that into `CiCacheOverCap` and `CiCachePruneStale` (no finished run for 36 hours). Tests run the real script on throw-away directories; `promtool` was not available when this was written, so the two expressions were read, not run by Prometheus. Switched on 2026-11-06 (below). Read the journal with:

```sh
journalctl -u woodpecker-ci-cache-prune.service --since -14d --no-pager -o short-iso \
  | grep -E 'prune.sh: (done|ALERT|.*still)'
```

### Switching the cap alert on

State on 2026-11-06 (OBSERVED on the monitoring VM, 20:39 to 20:41 UTC): step 4 is done. `proxmox_florin_server` PR 660 was merged at 18:41 UTC (merge commit `907bd7bc`). The file was then copied by hand, because it is in the `monitoring_vm` role's adopted list and a rebuild puts the same file back, to `/etc/prometheus/rules/fleet-ci-cache-prune.yml` (mode 0640 root:prometheus; sha256 identical to the file on `main`; `promtool check rules` and `promtool check config` both passed first). Prometheus runs without its lifecycle API, so it was reloaded with a SIGHUP (`systemctl kill -s HUP --kill-whom=main 0mcp-prometheus.service`): same process, `prometheus_config_last_reload_successful` 1, rule groups 72 to 73, rules 571 to 574, unhealthy 0 before and after, and the three new rules evaluated within seconds. All three are `inactive` for the right reason, checked by running their expressions through the query API: `ci_cache_prune_over_cap` is 0 for `go-build`, `go-mod` and `npm`, the last run is 17.3 hours old against the 36 hour threshold, and the series exist. Not proven: no alert has ever fired on real data (the promtool unit tests in `proxmox_florin_server` cover firing). Before this reload nothing alerted, and an overrun showed only as a failed unit (exit 3).

State on 2026-11-03: steps 1 to 3 were done on the pilot host between 18:52 and 18:56 UTC, after the 11-03 prune had been read and on the owner's go. The old script and drop-in are kept in `/root/ci-cache-pilot/backup-20261103/` there. One real run of the unit ended with result success: `go-build` 30,028 MB before the 1-day step and 27,562 MB after it (cap 28,672 MB), `go-mod` 5,087, `npm` 359. Seen (OBSERVED, same minute): the textfile at mode 0644 with all four metrics, the exporter on port 9101 serving them, and Prometheus holding them with `host="0own-build-worker"` and a `cache` label; the three alert expressions, run through Prometheus's query API, returned nothing as written (no false alert) and the expected labels when loosened on purpose. Step 4 was not done yet that day: no rule was loaded on Prometheus (done 2026-11-06, see the paragraph above). The steps in order, for a second host or a rebuild:

1. Copy the new `prune.sh` over the old one on the pilot host. Check it with `prune.sh --root /var/cache/woodpecker-ci --dry-run`, which deletes nothing and writes no textfile. (A dry run walks the whole tree and takes a long time on a full cache.)
2. Add ` --prom /var/lib/prometheus/node-exporter/ci-cache-prune.prom` to the `ExecStart=` line of the drop-in `caps.conf` (the directory is the one the host's dedicated exporter on port 9101 reads, next to `woodpecker-build-resources.prom`), then `systemctl daemon-reload`.
3. After the next nightly run, or one `systemctl start woodpecker-ci-cache-prune.service`: the file exists, mode 0644, and `curl -s http://100.88.44.116:9101/metrics | grep ci_cache_prune` shows the four metrics. (Prometheus on the monitoring VM already scrapes that exporter through its Scanopy `file_sd` list, with `host="0own-build-worker"`, OBSERVED 2026-11-02.)
4. Ship the rules through `proxmox_florin_server`, not by copying a file onto the monitoring VM: `config/prometheus/rules/fleet-ci-cache-prune.yml` (this template, grouped by `host`) plus a promtool test in `tests/promtool/`, and a section in its `docs/runbooks/fleet-observability.md`. The fleet's `monitoring_vm` role puts only the files on its adopted list on the VM, so a file that is not on that list and was copied by hand would be lost on a rebuild; this one is on the list. The deployed file has a third rule beside the template's two: `CiCachePruneMissing`, which fires when no `ci_cache_prune_*` series exists for 3 days. After the load confirm the alerts show as inactive for `host="0own-build-worker"` (done 2026-11-06). Before that the exit status was the only signal.

To go back: remove `--prom` from the drop-in, delete the textfile, remove the rule file from `/etc/prometheus/rules/` on the monitoring VM and send Prometheus the same SIGHUP. The old script still works with the same flags (on the pilot host a copy of it and of the old `caps.conf` is in `/root/ci-cache-pilot/backup-20261103/`).

## Memory and disk

The caches live on disk, not in RAM. The kernel's page cache may use free memory
to speed them up and gives it back under pressure. The memory risk in a Go CI step
is the compiler, and a warm cache makes that smaller, because less is compiled.
The existing `GOFLAGS=-p=2` and the agent's slot count stay as they are.

Cache sizes were PREDICTED to be a few GB per Go version; measured on 10-21 to 11-01, one working
day of go-build is 14 to 27 GB. The caps (`prune.sh` flags, not the env file)
are targets enforced by `prune.sh` when it runs; the script does not coordinate with running jobs (see the current safety note above).

## Rollback

Hold the agent, then `scripts/ci-cache/apply-agent.sh ... --rollback` (same flags);
delete the cache root when convenient. The next pipelines are cold runs, as before.

## Risks and limits

- **One trust domain per host.** Anything that runs in a CI step on this host can
  write to the shared caches, and later steps of any repository on that host read
  them, so one compromised step could affect the others. Enable this only on hosts
  whose CI runs code from this organisation's own members and automation, never on
  a host that also builds third-party or fork pull requests. Deployed images are
  built on the separate builder pool, not from these caches; these caches only
  speed up and influence CI verification. A remote cache that only trusted builds
  may write would remove the shared-write assumption, but a remote cache was
  measured and not pursued (see "Why not a shared cache server" below).
- **Host-side tooling treats the cache as untrusted input.** `prune.sh` runs as
  root over a tree that containers can write to, so it refuses symlinked cache
  directories, skips symlinks inside them, and only ever deletes inside the
  configured root.
- **`bench.sh` runs the repository's own tests** on the host: point it only at
  repositories you trust.
- **Per host, not fleet wide.** Five hosts means five caches, so a job landing on a
  cold host is cold. A shared cache server (Go's `GOCACHEPROG`) was tried to fix
  that and lost, see the next section; the answer is more hosts with a cache
  directory, sized to their disks, not a server.
- **Do not set `GOCACHEPROG` in a step on a host that mounts these directories.**
  It replaces `GOCACHE`, so that step stops using the mounted cache.
- **Assumes root steps and the default paths** of the official images. A step image
  that runs as another user or sets its own `GOCACHE` or `GOMODCACHE` simply
  misses the cache; it does not break.
- **Needs cgroup v2 for the peak memory column** of `bench.sh` on older kernels it
  prints `na`.

## Why not a shared cache server

Tried 2026-10-18 and 2026-10-19 and dropped. A `GOCACHEPROG` server that all agents share
(an HTTP service, fail-open client with timeouts and a circuit breaker) was run on the pilot
host and used from the agents on the other sites. Build plus test of go-common (65 s with no
cache), fresh container, same commit, `GOFLAGS=-p=2`:

| Where the cache lives | Re-run |
| --- | --- |
| mounted directories on the same host (this pilot) | **6 s** |
| the server, on the same host | 7 s; 52 s when its circuit breaker interrupted the first fill |
| the server, 17 ms away | 72 s (102 s with the slow-response guard off, every lookup a hit) |
| the server, 21 ms away | 68 s |
| the server, 38 ms away | 66 s |

Every cache lookup is one HTTP round trip and a build plus test makes about 5,800 of them
(effectively one at a time at `-p=2`), so the server only pays when it is next door, and then
a plain directory does the same without a breaker. Cold hosts stay cold; the remedy is a cache
directory on each agent that has the disk for one.

## What this does not fix

- **Queue bursts.** Median queue wait is 3 s but p90 is 537 s: a fleet-wide
  dependency bump queues hundreds of pipelines at once. Caching makes each faster
  but does not change the arrival burst. That needs rollout throttling or more
  slots, and is a separate change.
- **Docker image builds.** `docker buildx` cache mounts live on the build pool
  workers, which are chosen per build, so they are cold more often than they need
  to be. Also separate.
