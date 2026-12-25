#!/usr/bin/env python3
"""Drain and restore Woodpecker agents using node-exporter pressure signals.

The controller is dry-run by default. In apply mode it only restores agents
that it previously drained itself; an operator's manual no_schedule setting is
never cleared. State is persisted so hysteresis survives process restarts.

Signals: CPU busy share, available memory, free disk space and, when thresholds
for it are configured, disk I/O pressure (PSI "some" from node-exporter's
node_pressure_io_waiting_seconds_total). A node on slow disks can have idle CPU,
free memory and free space while every fsync takes hundreds of milliseconds; its
agent then looks healthy to the other signals and keeps taking pipelines that
run several times slower than on a quiet node.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable


LABEL_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:\\.|[^"\\])*)"')

PROM_LABELS = ("job", "host", "instance", "fleet", "role")
PROM_METRICS = {"up": "up", "identity": "node_uname_info", "available": "node_memory_MemAvailable_bytes", "total": "node_memory_MemTotal_bytes"}
PROM_MAX_BYTES = 128 * 1024
PROM_FETCH_CHILD = """import sys,urllib.request
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None
opener = urllib.request.build_opener(NoRedirect())
with opener.open(sys.argv[1],timeout=3) as r:
    sys.stdout.buffer.write(r.read(131073))
"""


def unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def reject_json_constant(value: str) -> None:
    raise ValueError("non-finite JSON constant")


def validate_prometheus_source(source: dict[str, Any]) -> None:
    keys = {"url", "proxy_url", *PROM_LABELS, "max_age_seconds", "max_skew_seconds"}
    if not isinstance(source, dict) or set(source) != keys:
        raise ValueError("prometheus physical source must declare URL, proxy, identity labels, and age/skew limits")
    try:
        url = urllib.parse.urlsplit(source["url"])
        proxy = urllib.parse.urlsplit(source["proxy_url"])
        address = ipaddress.ip_address(url.hostname or "")
        valid = (url.scheme == "http" and address in ipaddress.ip_network("100.64.0.0/10")
                 and url.port == 9090 and url.path == "/api/v1/query" and not url.query and not url.fragment
                 and url.username is None and url.password is None
                 and proxy.scheme == "http" and proxy.hostname == "127.0.0.1" and proxy.port is not None and proxy.port > 0
                 and proxy.path in ("", "/") and not proxy.query and not proxy.fragment
                 and proxy.username is None and proxy.password is None)
    except (TypeError, ValueError):
        valid = False
    if not valid:
        raise ValueError("prometheus physical source requires a tailnet URL and explicit loopback HTTP proxy")
    for label in PROM_LABELS:
        value = source[label]
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]+", value):
            raise ValueError("invalid prometheus identity label")
    for key, cap in (("max_age_seconds", 300), ("max_skew_seconds", 10)):
        value = source[key]
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= cap:
            raise ValueError("invalid prometheus age or skew")


def prometheus_physical_pct(source: dict[str, Any], expected_nodename: str) -> float:
    """Read values plus original scrape times in one pinned, bounded query."""
    validate_prometheus_source(source)
    evaluation = int(time.time())
    selector = "{" + ",".join('%s="%s"' % (k, source[k]) for k in PROM_LABELS) + "}"
    expressions = []
    for kind, metric in PROM_METRICS.items():
        for suffix in ("", "_timestamp"):
            expression = metric + selector
            if suffix:
                expression = "timestamp(" + expression + ")"
            expressions.append('label_replace(%s,"probe_kind","%s","instance",".*")' % (expression, kind + suffix))
    params = urllib.parse.urlencode({"query": " or ".join(expressions), "time": str(evaluation), "timeout": "3s"})
    env = {"HTTP_PROXY": source["proxy_url"], "http_proxy": source["proxy_url"], "NO_PROXY": "", "no_proxy": ""}
    try:
        result = subprocess.run([sys.executable, "-c", PROM_FETCH_CHILD, source["url"] + "?" + params],
                                env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=4, check=True)
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError, OSError) as exc:
        raise ValueError("physical Prometheus transport failed or timed out") from exc
    if len(result.stdout) > PROM_MAX_BYTES:
        raise ValueError("physical Prometheus response too large")
    try:
        response = json.loads(result.stdout, object_pairs_hook=unique_json_object, parse_constant=reject_json_constant)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("malformed physical Prometheus response") from exc
    return parse_prometheus_physical(response, source, expected_nodename, evaluation, time.time())


def parse_prometheus_physical(response: Any, source: dict[str, Any], expected_nodename: str,
                              evaluation: int, now: float) -> float:
    if not math.isfinite(now) or abs(now - evaluation) > source["max_skew_seconds"]:
        raise ValueError("physical Prometheus evaluation clock skew")
    if not isinstance(response, dict) or response.get("status") != "success" or response.get("warnings") or response.get("infos"):
        raise ValueError("physical Prometheus query failed")
    data = response.get("data")
    if not isinstance(data, dict) or data.get("resultType") != "vector":
        raise ValueError("physical Prometheus result is not a vector")
    rows = data.get("result")
    if not isinstance(rows, list) or len(rows) != 8:
        raise ValueError("physical Prometheus result is missing or ambiguous")
    samples = {}
    kinds = {n + s for n in PROM_METRICS for s in ("", "_timestamp")}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("metric"), dict):
            raise ValueError("malformed physical Prometheus series")
        labels = row["metric"]
        kind = labels.get("probe_kind")
        if any(labels.get(k) != source[k] for k in PROM_LABELS) or kind not in kinds or kind in samples:
            raise ValueError("physical Prometheus series identity is invalid or ambiguous")
        if kind.startswith("identity") and labels.get("nodename") != expected_nodename:
            raise ValueError("physical Prometheus node identity is invalid")
        value = row.get("value")
        if (not isinstance(value, list) or len(value) != 2 or isinstance(value[0], bool)
                or not isinstance(value[0], (int, float)) or not isinstance(value[1], str)
                or not re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", value[1])):
            raise ValueError("malformed physical Prometheus sample")
        stamp, number = float(value[0]), float(value[1])
        if not math.isfinite(stamp) or not math.isfinite(number) or abs(stamp - evaluation) > 0.001:
            raise ValueError("invalid physical Prometheus sample")
        samples[kind] = number
    if samples["up"] != 1 or samples["identity"] != 1:
        raise ValueError("physical Prometheus target is down or identity is invalid")
    stamps = [samples[n + "_timestamp"] for n in PROM_METRICS]
    if any(t > now + source["max_skew_seconds"] or now - t > source["max_age_seconds"] for t in stamps):
        raise ValueError("physical Prometheus scrape is stale or in the future")
    if max(stamps) - min(stamps) > 0.001:
        raise ValueError("physical Prometheus samples are from different scrapes")
    if samples["total"] <= 0 or not 0 <= samples["available"] <= samples["total"]:
        raise ValueError("physical Prometheus memory values are invalid")
    return 100 * samples["available"] / samples["total"]


@dataclass(frozen=True)
class NodeSnapshot:
    cpu_idle_seconds: float
    cpu_total_seconds: float
    memory_available_pct: float
    disk_available_pct: float
    disk_available_bytes: int | None = None
    load_per_cpu: float | None = None
    # Cumulative seconds tasks spent stalled on disk (node_pressure_io_waiting_seconds_total)
    # and the wall-clock time of the scrape; None when the node does not export pressure.
    io_waiting_seconds: float | None = None
    taken_at: float | None = None


@dataclass(frozen=True)
class FilesystemSnapshot:
    available_bytes: int
    size_bytes: int
    available_pct: float


@dataclass(frozen=True)
class Pressure:
    cpu_pct: float | None
    memory_available_pct: float
    disk_available_pct: float
    breaches: tuple[str, ...]
    recovered: bool
    critical_storage_breach: bool = False
    backing_storage_available_pct: float | None = None
    backing_storage_available_bytes: int | None = None
    io_pressure_pct: float | None = None
    physical_memory_available_pct: float | None = None
    # Signals not (yet) at their resume level, named like the breaches. Between a
    # signal's stop and resume level it is listed here but not in `breaches`.
    unrecovered: tuple[str, ...] = ()


def physical_memory_pct(text: str, expected_nodename: str) -> float:
    """Read one host's physical memory, refusing ambiguous/malformed telemetry."""
    available = []
    total = []
    identities = []
    for name, labels, value in prometheus_samples(text):
        if name == "node_memory_MemAvailable_bytes":
            available.append(value)
        elif name == "node_memory_MemTotal_bytes":
            total.append(value)
        elif name == "node_uname_info" and value == 1:
            identities.append(labels.get("nodename"))
    if identities != [expected_nodename]:
        raise ValueError("physical exporter identity is missing, ambiguous or mismatched")
    if len(available) != 1 or len(total) != 1:
        raise ValueError("physical memory metrics are missing or ambiguous")
    if not math.isfinite(available[0]) or not math.isfinite(total[0]) or total[0] <= 0 or not 0 <= available[0] <= total[0]:
        raise ValueError("physical memory metrics are invalid")
    return 100.0 * available[0] / total[0]


def physical_memory_pressure(pressure: Pressure, available: float, policy: dict[str, Any]) -> Pressure:
    """Combine independent host and guest admission; both must recover."""
    breaches = pressure.breaches
    if available <= policy["stop_pct"]:
        breaches = (*breaches, "physical_memory")
    return replace(pressure, breaches=breaches,
                   recovered=pressure.recovered and available >= policy["resume_pct"],
                   unrecovered=pressure.unrecovered if available >= policy["resume_pct"]
                   else (*pressure.unrecovered, "physical_memory"),
                   physical_memory_available_pct=available)


def apply_hysteresis_latch(
    node_state: dict[str, Any],
    pressure: Pressure,
    stop_samples: int,
) -> Pressure:
    """Require a resume level only from the signals that actually closed the host.

    A signal is latched when its breach leads to a drain (stop_samples in a row, or at once for
    physical memory and critical storage) and unlatched once it reaches its resume level. A signal
    that never drained the host only has to stay below its stop level. Without this, any signal
    resting between stop and resume (disk at 14 % with stop 10 / resume 15) kept every closed slot
    closed forever, although it could never have closed one."""
    latched = set(node_state.get("latched_breaches", [])) & set(pressure.unrecovered)
    sustained = bool(pressure.breaches) and int(node_state.get("overload_samples", 0)) + 1 >= stop_samples
    for name in pressure.breaches:
        if sustained or name == "physical_memory" or (name == "backing_storage" and pressure.critical_storage_breach):
            latched.add(name)
    node_state["latched_breaches"] = sorted(latched)
    # An unmeasured CPU share (first scrape) still counts as not recovered.
    recovered = not pressure.breaches and not latched and "cpu_unknown" not in pressure.unrecovered
    return replace(pressure, recovered=recovered)


def parse_labels(raw: str) -> dict[str, str]:
    return {
        key: bytes(value, "utf-8").decode("unicode_escape")
        for key, value in LABEL_RE.findall(raw)
    }


def prometheus_samples(text: str) -> list[tuple[str, dict[str, str], float]]:
    samples = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            lhs, raw_value = line.rsplit(None, 1)
            value = float(raw_value)
        except (ValueError, TypeError):
            continue
        if "{" in lhs and lhs.endswith("}"):
            name, raw_labels = lhs[:-1].split("{", 1)
            labels = parse_labels(raw_labels)
        else:
            name, labels = lhs, {}
        samples.append((name, labels, value))
    return samples


CPU_LATE_BASELINE_FACTOR = 10


def cpu_guard_sample(text: str, taken_at: float) -> dict[str, Any]:
    """Strict per-core counters for the optional independent CPU admission guard."""
    counters: dict[str, dict[str, float]] = {}
    for line in text.splitlines():
        if not line.startswith("node_cpu_seconds_total"):
            continue
        match = re.fullmatch(r'node_cpu_seconds_total\{(cpu="[^"\\]+",mode="[^"\\]+"|mode="[^"\\]+",cpu="[^"\\]+")\}\s+(\S+)', line)
        if match is None:
            raise ValueError("malformed CPU counter")
        labels = parse_labels(match.group(1))
        try:
            value = float(match.group(2))
        except ValueError as exc:
            raise ValueError("invalid CPU counter") from exc
        if not math.isfinite(value) or value < 0:
            raise ValueError("invalid CPU counter")
        cpu, mode = labels["cpu"], labels["mode"]
        if mode in {"guest", "guest_nice"}:
            continue
        modes = counters.setdefault(cpu, {})
        if mode in modes:
            raise ValueError("duplicate CPU counter")
        modes[mode] = value
    if not counters:
        raise ValueError("missing CPU counters")
    mode_sets = [set(modes) for modes in counters.values()]
    if not {"idle", "user", "system"}.issubset(mode_sets[0]) or any(modes != mode_sets[0] for modes in mode_sets):
        raise ValueError("incomplete CPU counters")
    return {"taken_at": taken_at, "counters": counters}


def cpu_guard_pct(current: dict[str, Any], previous: Any, max_age: float) -> float:
    """Compute busy share between complete scrapes; idle and iowait are not busy."""
    try:
        wall = current["taken_at"] - previous["taken_at"]
        old = previous["counters"]
        new = current["counters"]
        if not math.isfinite(wall) or not 1 <= wall <= max_age or set(old) != set(new):
            raise ValueError("CPU baseline is missing, stale or has changed cores")
        busy = total = 0.0
        for cpu, modes in new.items():
            if set(modes) != set(old[cpu]):
                raise ValueError("CPU counter modes changed")
            for mode, value in modes.items():
                delta = value - old[cpu][mode]
                if not math.isfinite(delta) or delta < 0:
                    raise ValueError("CPU counter reset or invalid baseline")
                total += delta
                if mode not in {"idle", "iowait"}:
                    busy += delta
        expected = wall * len(new)
        if not math.isfinite(total) or not math.isfinite(busy) or not 0.5 * expected <= total <= 1.5 * expected:
            raise ValueError("CPU counter advance is inconsistent with elapsed time")
        return 100.0 * busy / total
    except (TypeError, KeyError, AttributeError) as exc:
        raise ValueError("CPU baseline is missing or invalid") from exc


def cpu_guard_fresh(entry: dict[str, Any], state: dict[str, Any]) -> bool:
    guard = entry.get("cpu_busy")
    if guard is None:
        return True
    try:
        age = time.time() - state["cpu_guard_baseline"]["taken_at"]
        return math.isfinite(age) and 0 <= age <= guard["max_sample_age_seconds"]
    except (TypeError, KeyError, AttributeError):
        return False


def node_snapshot(text: str, mountpoint: str = "/", taken_at: float | None = None) -> NodeSnapshot:
    cpu_idle = 0.0
    cpu_total = 0.0
    memory_available = memory_total = None
    disk_available = disk_total = None
    load1 = None
    cpu_ids = set()
    io_waiting = None
    for name, labels, value in prometheus_samples(text):
        if name == "node_pressure_io_waiting_seconds_total":
            if math.isfinite(value) and value >= 0:
                io_waiting = value
        elif name == "node_cpu_seconds_total":
            if labels.get("cpu") is not None:
                cpu_ids.add(labels["cpu"])
            mode = labels.get("mode")
            if mode in {"guest", "guest_nice"}:
                continue
            cpu_total += value
            if mode in {"idle", "iowait"}:
                cpu_idle += value
        elif name == "node_memory_MemAvailable_bytes":
            memory_available = value
        elif name == "node_memory_MemTotal_bytes":
            memory_total = value
        elif name == "node_filesystem_avail_bytes" and labels.get("mountpoint") == mountpoint:
            disk_available = value
        elif name == "node_filesystem_size_bytes" and labels.get("mountpoint") == mountpoint:
            disk_total = value
        elif name == "node_load1":
            load1 = value
    if cpu_total <= 0 or memory_total in {None, 0} or disk_total in {None, 0}:
        raise ValueError("node-exporter response is missing CPU, memory, or filesystem metrics")
    if memory_available is None or disk_available is None:
        raise ValueError("node-exporter response is missing available memory or filesystem metrics")
    if load1 is not None and (not math.isfinite(load1) or load1 < 0):
        raise ValueError("node-exporter response has invalid 1-minute load value")
    if (
        not math.isfinite(memory_available)
        or not math.isfinite(memory_total)
        or not math.isfinite(disk_available)
        or not math.isfinite(disk_total)
        or memory_available < 0
        or memory_available > memory_total
        or disk_available < 0
        or disk_available > disk_total
    ):
        raise ValueError("node-exporter response has invalid memory or filesystem capacity values")
    return NodeSnapshot(
        cpu_idle,
        cpu_total,
        100.0 * memory_available / memory_total,
        100.0 * disk_available / disk_total,
        int(disk_available),
        load1 / len(cpu_ids) if load1 is not None and cpu_ids else None,
        io_waiting,
        time.time() if taken_at is None else taken_at,
    )


def filesystem_snapshot(
    text: str,
    mountpoint: str,
    device: str,
) -> FilesystemSnapshot:
    """Read one exact filesystem series; ambiguity is an invalid safety signal."""
    matched: dict[str, list[float]] = {
        "node_filesystem_avail_bytes": [],
        "node_filesystem_size_bytes": [],
    }
    for name, labels, value in prometheus_samples(text):
        if (
            name in matched
            and labels.get("mountpoint") == mountpoint
            and labels.get("device") == device
        ):
            matched[name].append(value)

    available = matched["node_filesystem_avail_bytes"]
    size = matched["node_filesystem_size_bytes"]
    if len(available) != 1 or len(size) != 1:
        raise ValueError("node-exporter response is missing or ambiguous for the configured filesystem")
    if (
        not math.isfinite(available[0])
        or not math.isfinite(size[0])
        or available[0] < 0
        or size[0] <= 0
        or available[0] > size[0]
    ):
        raise ValueError("node-exporter response has invalid filesystem capacity values")
    available_bytes = int(available[0])
    size_bytes = int(size[0])
    return FilesystemSnapshot(
        available_bytes=available_bytes,
        size_bytes=size_bytes,
        available_pct=100.0 * available_bytes / size_bytes,
    )


def evaluate_pressure(
    current: NodeSnapshot,
    previous: NodeSnapshot | None,
    thresholds: dict[str, float],
    backing_storage: dict[str, Any] | None = None,
    backing_snapshot: FilesystemSnapshot | None = None,
) -> Pressure:
    cpu_pct = None
    if previous is not None:
        total_delta = current.cpu_total_seconds - previous.cpu_total_seconds
        idle_delta = current.cpu_idle_seconds - previous.cpu_idle_seconds
        if total_delta > 0 and 0 <= idle_delta <= total_delta:
            cpu_pct = 100.0 * (1.0 - idle_delta / total_delta)

    # I/O pressure is the share of wall time tasks spent stalled on disk between the two
    # scrapes. It needs both scrapes to carry the counter; a counter reset (exporter
    # restart) or a node without pressure metrics leaves it unknown, which never drains
    # and never blocks a restore (an unknown signal must not hold an agent out forever).
    io_pct = None
    if (
        previous is not None
        and previous.io_waiting_seconds is not None
        and previous.taken_at is not None
        and current.io_waiting_seconds is not None
        and current.taken_at is not None
    ):
        wall = current.taken_at - previous.taken_at
        waited = current.io_waiting_seconds - previous.io_waiting_seconds
        if wall >= 1.0 and waited >= 0:
            io_pct = min(100.0, 100.0 * waited / wall)
    io_stop = thresholds.get("io_pressure_stop_pct")
    io_resume = thresholds.get("io_pressure_resume_pct")

    breaches = []
    load_stop = thresholds.get("load_per_cpu_stop")
    load_resume = thresholds.get("load_per_cpu_resume")
    if load_stop is not None:
        if current.load_per_cpu is None:
            raise ValueError("node-exporter response is missing normalized load metrics")
        if current.load_per_cpu >= load_stop:
            breaches.append("cpu_load")
        cpu_recovered = current.load_per_cpu <= load_resume
    else:
        if cpu_pct is not None and cpu_pct >= thresholds["cpu_stop_pct"]:
            breaches.append("cpu")
        cpu_recovered = cpu_pct is not None and cpu_pct <= thresholds["cpu_resume_pct"]
    if io_stop is not None and io_pct is not None and io_pct >= io_stop:
        breaches.append("io")
    if current.memory_available_pct <= thresholds["memory_stop_pct"]:
        breaches.append("memory")
    if current.disk_available_pct <= thresholds["disk_stop_pct"]:
        breaches.append("disk")

    critical_storage_breach = False
    backing_available_pct = None
    backing_available_bytes = None
    backing_recovered = True
    if backing_storage is not None:
        if backing_snapshot is None:
            raise ValueError("required backing-storage metrics are unavailable")
        backing_available_pct = backing_snapshot.available_pct
        backing_available_bytes = backing_snapshot.available_bytes
        minimum_free_bytes = backing_storage.get("minimum_free_bytes")
        minimum_bytes_breached = False
        minimum_bytes_recovered = True
        if minimum_free_bytes is not None:
            if backing_available_bytes is None:
                raise ValueError("required backing-storage byte metrics are unavailable")
            minimum_bytes_breached = backing_available_bytes <= int(minimum_free_bytes)
            minimum_bytes_recovered = backing_available_bytes >= int(minimum_free_bytes)
        critical_storage_breach = (
            backing_available_pct <= float(backing_storage["disk_stop_pct"])
            or minimum_bytes_breached
        )
        if critical_storage_breach:
            breaches.append("backing_storage")
        backing_recovered = (
            backing_available_pct >= float(backing_storage["disk_resume_pct"])
            and minimum_bytes_recovered
        )

    unrecovered = []
    if not cpu_recovered:
        if load_stop is not None:
            unrecovered.append("cpu_load")
        else:
            unrecovered.append("cpu_unknown" if cpu_pct is None else "cpu")
    if current.memory_available_pct < thresholds["memory_resume_pct"]:
        unrecovered.append("memory")
    if current.disk_available_pct < thresholds["disk_resume_pct"]:
        unrecovered.append("disk")
    if io_resume is not None and io_pct is not None and io_pct > io_resume:
        unrecovered.append("io")
    if not backing_recovered:
        unrecovered.append("backing_storage")
    recovered = not unrecovered
    return Pressure(
        cpu_pct,
        current.memory_available_pct,
        current.disk_available_pct,
        tuple(breaches),
        recovered,
        critical_storage_breach,
        backing_available_pct,
        backing_available_bytes,
        io_pct,
        unrecovered=tuple(unrecovered),
    )


def validate_graded(node: dict[str, Any], thresholds: dict[str, Any]) -> None:
    """A node's optional graded admission: its "full" levels must sit on the healthy side of the
    stop thresholds, or the linear share between them would be undefined."""
    where = f"node {node.get('name')!r} graded"
    graded = node["graded"]
    if not isinstance(graded, dict):
        raise ValueError(f"{where} must be an object")
    unknown = set(graded) - GRADED_KEYS
    if unknown:
        raise ValueError(f"{where} has unknown keys: {sorted(unknown)}")
    for key in ("min_open_slots", "open_samples", "close_samples"):
        if key in graded:
            value = graded[key]
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{where} {key} must be a positive integer")
    for key in ("load_per_cpu_full", "memory_full_pct", "io_full_pct"):
        if key in graded:
            value = graded[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise ValueError(f"{where} {key} must be a non-negative number")
    effective = thresholds_for_node(thresholds, node)
    load_stop = effective.get("load_per_cpu_stop")
    if load_stop is not None and float(graded.get("load_per_cpu_full", effective["load_per_cpu_resume"])) >= load_stop:
        raise ValueError(f"{where} load_per_cpu_full must be lower than load_per_cpu_stop")
    if float(graded.get("memory_full_pct", effective["memory_resume_pct"])) <= effective["memory_stop_pct"]:
        raise ValueError(f"{where} memory_full_pct must be higher than memory_stop_pct")
    io_stop = effective.get("io_pressure_stop_pct")
    if io_stop is not None and float(graded.get("io_full_pct", effective.get("io_pressure_resume_pct", 0))) >= io_stop:
        raise ValueError(f"{where} io_full_pct must be lower than io_pressure_stop_pct")


IO_THRESHOLD_KEYS = ("io_pressure_stop_pct", "io_pressure_resume_pct")


def thresholds_for_node(
    thresholds: dict[str, float],
    node: dict[str, Any],
) -> dict[str, float]:
    """The global thresholds with one node's (or v1 agent's) own limits on top: an optional
    disk-space pair, a normalized load pair and an optional I/O pressure pair."""
    effective = dict(thresholds)
    disk_thresholds = node.get("disk_thresholds")
    if disk_thresholds is not None:
        effective["disk_stop_pct"] = float(disk_thresholds["stop_pct"])
        effective["disk_resume_pct"] = float(disk_thresholds["resume_pct"])
    load_thresholds = node.get("load_thresholds")
    if load_thresholds is not None:
        effective["load_per_cpu_stop"] = float(load_thresholds["stop"])
        effective["load_per_cpu_resume"] = float(load_thresholds["resume"])
    if node.get("cpu_busy") is not None:
        effective["cpu_busy_stop_pct"] = node["cpu_busy"]["stop_pct"]
        effective["cpu_busy_resume_pct"] = node["cpu_busy"]["resume_pct"]
    for key in IO_THRESHOLD_KEYS:
        if key in node:
            effective[key] = node[key]
    return effective


def update_hysteresis(
    agent_state: dict[str, Any],
    pressure: Pressure,
    no_schedule: bool,
    stop_samples: int,
    resume_samples: int,
) -> str | None:
    if pressure.breaches:
        agent_state["overload_samples"] = int(agent_state.get("overload_samples", 0)) + 1
        agent_state["recovery_samples"] = 0
    elif pressure.recovered:
        agent_state["overload_samples"] = 0
        agent_state["recovery_samples"] = int(agent_state.get("recovery_samples", 0)) + 1
    else:
        agent_state["overload_samples"] = 0
        agent_state["recovery_samples"] = 0

    if not no_schedule and agent_state["overload_samples"] >= stop_samples:
        return "drain"
    if (
        no_schedule
        and agent_state.get("managed_no_schedule") is True
        and agent_state["recovery_samples"] >= resume_samples
    ):
        return "restore"
    return None


def drain_allowed(schedulable_agents: int, minimum_schedulable_agents: int) -> bool:
    """Keep a last-resort agent eligible when every node reports pressure."""
    return schedulable_agents > minimum_schedulable_agents


def drain_priority(pressure: Pressure) -> tuple[int, float, float, float]:
    """Sort the most resource-constrained agents out of admission first."""
    return (
        len(pressure.breaches),
        pressure.cpu_pct if pressure.cpu_pct is not None else -1.0,
        -pressure.memory_available_pct,
        -pressure.disk_available_pct,
    )


GRADED_KEYS = {
    "min_open_slots",
    "load_per_cpu_full",
    "memory_full_pct",
    "io_full_pct",
    "open_samples",
    "close_samples",
}


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def graded_headroom(
    current: NodeSnapshot,
    pressure: Pressure,
    thresholds: dict[str, float],
    graded: dict[str, Any],
) -> float:
    """How much of a host's slots may be open, 0.0 (none) to 1.0 (all).

    Each signal is linear between its "full" level (everything open) and the node's stop
    threshold (nothing open); the scarcest signal decides. A signal that is unknown or has no
    threshold does not limit the host, the same rule the hard drain follows.
    """
    shares = []
    load_stop = thresholds.get("load_per_cpu_stop")
    if load_stop is not None and current.load_per_cpu is not None:
        full = float(graded.get("load_per_cpu_full", thresholds["load_per_cpu_resume"]))
        shares.append(_clamp01((load_stop - current.load_per_cpu) / (load_stop - full)))
    elif pressure.cpu_pct is not None:
        stop = thresholds["cpu_stop_pct"]
        full = float(graded.get("cpu_full_pct", thresholds["cpu_resume_pct"]))
        shares.append(_clamp01((stop - pressure.cpu_pct) / (stop - full)))
    if "cpu_busy_stop_pct" in thresholds and pressure.cpu_pct is not None:
        stop = thresholds["cpu_busy_stop_pct"]
        full = thresholds["cpu_busy_resume_pct"]
        shares.append(_clamp01((stop - pressure.cpu_pct) / (stop - full)))
    memory_stop = thresholds["memory_stop_pct"]
    memory_full = float(graded.get("memory_full_pct", thresholds["memory_resume_pct"]))
    shares.append(_clamp01((pressure.memory_available_pct - memory_stop) / (memory_full - memory_stop)))
    io_stop = thresholds.get("io_pressure_stop_pct")
    if io_stop is not None and pressure.io_pressure_pct is not None:
        io_full = float(graded.get("io_full_pct", thresholds.get("io_pressure_resume_pct", 0)))
        shares.append(_clamp01((io_stop - pressure.io_pressure_pct) / (io_stop - io_full)))
    return min(shares)


def agent_slots(agent: dict[str, Any]) -> int:
    capacity = agent.get("capacity")
    if isinstance(capacity, bool) or not isinstance(capacity, int) or capacity < 1:
        return 1
    return capacity


def graded_step(
    node_state: dict[str, Any],
    ordered_agents: list[dict[str, Any]],
    fresh_ids: set[str],
    managed_ids: set[str],
    headroom: float,
    graded: dict[str, Any],
    hard_breach: bool,
) -> tuple[str | None, dict[str, Any] | None, dict[str, Any]]:
    """Decide at most one admission step for a graded host: close its last open agent when it is
    over its share, or reopen the first agent this controller closed when it has room.

    Closing needs close_samples consecutive cycles over share, opening needs open_samples under
    it (and no hard breach), so a host near a boundary does not flap. Agents are used in config
    order: the first listed is the last to close. Only IDs the controller closed are reopened,
    so an operator's manual hold survives. Returns (action, agent, facts for the log)."""
    min_open = int(graded.get("min_open_slots", 1))
    usable = [agent for agent in ordered_agents if str(agent.get("id")) in fresh_ids]
    total = sum(agent_slots(agent) for agent in usable)
    desired = min(total, max(min_open, int(round(headroom * total))))
    open_agents = [agent for agent in usable if not bool(agent.get("no_schedule"))]
    open_slots = sum(agent_slots(agent) for agent in open_agents)
    facts = {"headroom": round(headroom, 3), "desired_slots": desired, "open_slots": open_slots, "total_slots": total}

    close_candidate = open_agents[-1] if len(open_agents) > 1 else None
    open_candidate = next(
        (
            agent
            for agent in usable
            if bool(agent.get("no_schedule")) and str(agent.get("id")) in managed_ids
        ),
        None,
    )
    want_close = (
        close_candidate is not None
        and open_slots - agent_slots(close_candidate) >= min_open
        and open_slots - agent_slots(close_candidate) / 2 >= desired
    )
    want_open = (
        not want_close
        and not hard_breach
        and open_candidate is not None
        and open_slots + agent_slots(open_candidate) / 2 <= desired
    )
    node_state["graded_close_samples"] = int(node_state.get("graded_close_samples", 0)) + 1 if want_close else 0
    node_state["graded_open_samples"] = int(node_state.get("graded_open_samples", 0)) + 1 if want_open else 0
    if want_close and node_state["graded_close_samples"] >= int(graded.get("close_samples", 2)):
        node_state["graded_close_samples"] = 0
        return "close", close_candidate, facts
    if want_open and node_state["graded_open_samples"] >= int(graded.get("open_samples", 6)):
        node_state["graded_open_samples"] = 0
        return "open", open_candidate, facts
    return None, None, facts


UNDER_TARGET_ALERT_SECONDS = 900


def report_under_target(
    config: dict[str, Any],
    name: str,
    node_state: dict[str, Any],
    pressure: Pressure,
    facts: dict[str, Any],
    now: float,
    reopenable_slots: int,
) -> None:
    """Log `node_under_target` when slots this controller closed stay closed although the host's
    headroom asks for them, once per alert period. Slots held by an operator, the failure breaker
    or a stale agent are not reopenable and do not count."""
    target = min(facts["desired_slots"], facts["open_slots"] + reopenable_slots)
    if target <= facts["open_slots"]:
        node_state.pop("under_target_since", None)
        node_state.pop("under_target_alerted_at", None)
        return
    period = int(config.get("under_target_alert_seconds", UNDER_TARGET_ALERT_SECONDS))
    since = node_state.setdefault("under_target_since", int(now))
    if now - since < period or now - node_state.get("under_target_alerted_at", 0) < period:
        return
    node_state["under_target_alerted_at"] = int(now)
    log_event(
        event="node_under_target",
        level="warning",
        node=name,
        under_target_seconds=int(now - since),
        reopenable_slots=reopenable_slots,
        breaches=list(pressure.breaches),
        latched_breaches=node_state.get("latched_breaches", []),
        below_resume=list(pressure.unrecovered),
        recovery_samples=node_state.get("recovery_samples", 0),
        full_drain_pending_recovery=bool(node_state.get("full_drain_pending_recovery")),
        **facts,
    )


class HTTPClient:
    AGENTS_PER_PAGE = 50

    def __init__(self, base_url: str, token: str, timeout: float = 10) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        # (repository id, pipeline number) -> (finished, errored workflows): a finished pipeline cannot change.
        self._pipeline_reads: dict[tuple[int, int], tuple[bool, list[dict[str, Any]]]] = {}

    def _request(self, path: str, method: str = "GET", payload: Any = None) -> Any:
        data = None if payload is None else json.dumps(payload).encode()
        request = urllib.request.Request(
            f"{self.base_url}{path}",
            method=method,
            data=data,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": "services-registry-woodpecker-load-controller/1",
            },
        )
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            raw = response.read()
            return json.loads(raw) if raw else None

    def agents(self) -> list[dict[str, Any]]:
        agents: list[dict[str, Any]] = []
        page = 1
        while True:
            result = self._request(
                f"/api/agents?page={page}&perPage={self.AGENTS_PER_PAGE}"
            )
            if not isinstance(result, list):
                raise ValueError("Woodpecker agents response must be a JSON array")
            agents.extend(result)
            if len(result) < self.AGENTS_PER_PAGE:
                return agents
            page += 1

    def queue(self) -> dict[str, Any]:
        return self._request("/api/queue/info")

    def recent_workflow_errors(self, max_reads: int, max_seconds: float | None = None) -> list[dict[str, Any]]:
        """Workflows of the latest pipelines that their agent could not run (see workflow_errors).

        The user feed lists the 50 latest pipelines of every repository, about an hour of traffic. Only a pipeline
        that failed, errored, was killed or still runs can hold such a workflow; each is read once it has finished
        and again every cycle while it runs, at most `max_reads` per call (a black hole fails hundreds of pipelines
        in an hour, the reads must stay bounded). A pipeline whose read fails is skipped and tried again next cycle.

        No read starts after `max_seconds`: this runs before the nodes are sampled, and a slow server would otherwise
        hold the whole admission cycle for up to `max_reads` request timeouts."""
        deadline = None if max_seconds is None else time.monotonic() + max_seconds
        deferred = 0
        feed = self._request("/api/user/feed")
        if not isinstance(feed, list):
            raise ValueError("Woodpecker feed response must be a JSON array")
        reads = 0
        kept: dict[tuple[int, int], tuple[bool, list[dict[str, Any]]]] = {}
        errors: list[dict[str, Any]] = []
        for row in feed:
            if not isinstance(row, dict) or row.get("status") not in BREAKER_PIPELINE_STATUSES:
                continue
            repo_id, number = row.get("repo_id"), row.get("number")
            if any(isinstance(value, bool) or not isinstance(value, int) for value in (repo_id, number)):
                continue
            key = (repo_id, number)
            cached = self._pipeline_reads.get(key)
            if cached is not None and cached[0]:
                kept[key] = cached
                errors.extend(cached[1])
                continue
            if reads >= max_reads:
                continue
            if deadline is not None and time.monotonic() >= deadline:
                deferred += 1
                continue
            reads += 1
            try:
                detail = self._request(f"/api/repos/{repo_id}/pipelines/{number}")
            except (OSError, ValueError) as exc:
                log_event(event="breaker_pipeline_read_error", repo_id=repo_id, number=number, error=str(exc))
                continue
            found = workflow_errors(detail)
            kept[key] = (row.get("status") != "running", found)
            errors.extend(found)
        self._pipeline_reads = kept
        if deferred:
            log_event(event="breaker_read_budget_spent", read=reads, deferred=deferred, max_seconds=max_seconds)
        return errors

    def set_no_schedule(self, agent: dict[str, Any], value: bool) -> None:
        # Woodpecker 3.17 stores only name and no_schedule from a PATCH, and a body without name stores an empty name (the agent keeps
        # running, but the controller can no longer find it). Tested 2026-10-30: custom_labels survive a PATCH that leaves them out.
        # They are sent anyway so a Woodpecker version that replaces the whole record cannot clear the routing labels.
        self._request(
            f"/api/agents/{agent['id']}",
            method="PATCH",
            payload={
                "name": agent["name"],
                "no_schedule": value,
                "custom_labels": agent.get("custom_labels") or {},
            },
        )


def drain_recorded_first(
    client: HTTPClient,
    agent: dict[str, Any],
    group_state: dict[str, Any],
    persist: Callable[[], None] | None,
    /,
    **event: Any,
) -> str:
    """Pause one agent, recording it as controller-managed before asking for it.

    A PATCH whose response is lost (a read timeout, a reset) may still have been
    applied. Recorded only after the response, that no_schedule reads as an
    operator's hold on the next cycle and the controller never restores it
    (OBSERVED 2026-10-21: a 10 s read timeout on PATCH /api/agents/101 left the
    six-slot infer-builder-ci agent paused for 7 hours). Recorded first, a pause
    that did not land is forgotten on the next cycle, because the agent is still
    schedulable there. The record is persisted before the request, so a restart
    in between keeps it too.
    """
    agent_id = str(agent.get("id"))
    managed = {str(item) for item in group_state.get("managed_agent_ids", [])}
    group_state["managed_agent_ids"] = sorted(managed | {agent_id})
    group_state["managed_no_schedule"] = True
    if persist is not None:
        persist()
    try:
        client.set_no_schedule(agent, True)
    except (OSError, ValueError) as exc:
        log_event(event="agent_drain_unconfirmed", agent_id=agent.get("id"), error=str(exc), **event)
        raise
    log_event(event="agent_drained", agent_id=agent.get("id"), **event)
    return agent_id


# Failure breaker. Woodpecker agents pull work, so an agent that fails every workflow within seconds is the
# first to ask for the next one and takes most of the queue: on 2026-12-15 two infer slots, re-limited with a
# memory setting the Docker daemon rejects, failed 592 workflows in under 90 s each in one hour and pulled 706
# of the plane's 824 workflows. Nothing noticed, because the load signals read a quiet host. This reads the one
# thing that separates an agent that cannot run workflows from a test that fails: the workflow's own `error`
# (set when the backend could not start or keep the workflow, never for a step's exit code). Over 7 days that
# field was non-empty for 599 of 28,013 workflows, 592 of them in that one hour.
#
# An agent with `max_errors` such workflows inside `window_seconds` is closed (no_schedule) for `hold_seconds`.
# The hold is kept out of managed_agent_ids, so neither the graded step nor the restore path reopens it early;
# when it ends, the agent is handed to the normal admission (managed, reopened under the node's own gates) and
# stays on probation: `probation_max_errors` errors close it again for twice as long, up to `max_hold_seconds`.
# A clean `forgive_after_seconds` after the last trip forgets it.
BREAKER_DEFAULTS: dict[str, int] = {
    "window_seconds": 600,
    "max_errors": 5,
    "probation_max_errors": 2,
    "hold_seconds": 900,
    "max_hold_seconds": 7200,
    "forgive_after_seconds": 3600,
    "max_pipeline_reads": 60,
    "max_read_seconds": 15,
}
BREAKER_KEYS = set(BREAKER_DEFAULTS) | {"enabled"}
# A pipeline that succeeded or was cancelled before it ran cannot hold a backend error worth counting.
BREAKER_PIPELINE_STATUSES = {"running", "failure", "error", "killed"}


def workflow_errors(detail: Any) -> list[dict[str, Any]]:
    """The workflows of one pipeline record that carry a backend error, with the agent that ran them."""
    if not isinstance(detail, dict):
        return []
    found = []
    for workflow in detail.get("workflows") or []:
        if not isinstance(workflow, dict):
            continue
        error, agent_id, workflow_id = workflow.get("error"), workflow.get("agent_id"), workflow.get("id")
        if not isinstance(error, str) or not error.strip():
            continue
        if any(isinstance(value, bool) or not isinstance(value, int) for value in (agent_id, workflow_id)):
            continue
        if agent_id <= 0:
            continue
        stamps = [
            value
            for value in (
                workflow.get("finished"), workflow.get("started"),
                detail.get("finished"), detail.get("started"), detail.get("created"),
            )
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0
        ]
        found.append({
            "id": workflow_id,
            "agent_id": agent_id,
            "ts": stamps[0] if stamps else 0,
            "error": error.strip()[:160],
        })
    return found


def breaker_settings(config: dict[str, Any]) -> dict[str, int] | None:
    section = config.get("failure_breaker")
    if section is None or section.get("enabled", True) is False:
        return None
    return {key: int(section.get(key, default)) for key, default in BREAKER_DEFAULTS.items()}


def validate_failure_breaker(config: dict[str, Any]) -> None:
    section = config.get("failure_breaker")
    if section is None:
        return
    if config.get("version") != 2:
        raise ValueError("failure_breaker needs a version 2 config")
    if not isinstance(section, dict) or set(section) - BREAKER_KEYS:
        raise ValueError(f"failure_breaker accepts only {sorted(BREAKER_KEYS)}")
    if "enabled" in section and not isinstance(section["enabled"], bool):
        raise ValueError("failure_breaker enabled must be a boolean")
    for key in BREAKER_DEFAULTS:
        value = section.get(key, BREAKER_DEFAULTS[key])
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(f"failure_breaker {key} must be a positive integer")
    merged = {key: section.get(key, default) for key, default in BREAKER_DEFAULTS.items()}
    if merged["probation_max_errors"] > merged["max_errors"]:
        raise ValueError("failure_breaker probation_max_errors must not exceed max_errors")
    if merged["max_hold_seconds"] < merged["hold_seconds"]:
        raise ValueError("failure_breaker max_hold_seconds must not be shorter than hold_seconds")


def breaker_record_errors(bstate: dict[str, Any], errors: list[dict[str, Any]], now: float, window: int) -> None:
    """Remember each errored workflow once (by its id) while it is inside the window."""
    seen = bstate["errors"]
    for item in errors:
        stamp = min(float(item.get("ts") or 0) or now, now)
        if stamp >= now - window:
            seen.setdefault(str(item["id"]), [int(item["agent_id"]), int(stamp), str(item.get("error", ""))[:80]])
    for key in [
        key for key, value in seen.items()
        if not isinstance(value, list) or len(value) < 2 or value[1] < now - window
    ]:
        del seen[key]


def breaker_counts(bstate: dict[str, Any], now: float, window: int) -> dict[str, tuple[int, str]]:
    """Per agent id: errored workflows inside the window that finished after the agent's last trip, and the latest error."""
    counts: dict[str, list[Any]] = {}
    for value in bstate["errors"].values():
        agent_id, stamp = str(value[0]), value[1]
        text = value[2] if len(value) > 2 else ""
        record = bstate["agents"].get(agent_id)
        if stamp < now - window or (isinstance(record, dict) and stamp <= float(record.get("last_trip", 0))):
            continue
        entry = counts.setdefault(agent_id, [0, 0, ""])
        entry[0] += 1
        if stamp >= entry[1]:
            entry[1], entry[2] = stamp, text
    return {agent_id: (entry[0], entry[2]) for agent_id, entry in counts.items()}


def breaker_hold_seconds(settings: dict[str, int], trips: int) -> int:
    return min(settings["max_hold_seconds"], settings["hold_seconds"] * 2 ** min(max(trips, 1) - 1, 20))


def breaker_close(
    client: HTTPClient,
    agent: dict[str, Any],
    node: str,
    record: dict[str, Any],
    persist: Callable[[], None] | None,
    **facts: Any,
) -> bool:
    """Close one agent for the breaker; the record is persisted first, like drain_recorded_first, so a PATCH whose
    response is lost is retried (confirmed stays False) instead of being forgotten."""
    if persist is not None:
        persist()
    try:
        client.set_no_schedule(agent, True)
    except (OSError, ValueError) as exc:
        log_event(event="agent_breaker_unconfirmed", node=node, agent_id=agent.get("id"), error=str(exc))
        return False
    record["confirmed"] = True
    agent["no_schedule"] = True
    log_event(event="agent_drained", node=node, agent_id=agent.get("id"), agent=agent.get("name"),
              reason="failure_breaker", **facts)
    return True


def run_failure_breaker(
    config: dict[str, Any],
    state: dict[str, Any],
    client: HTTPClient,
    remote_agents: list[dict[str, Any]],
    apply: bool,
    persist: Callable[[], None] | None,
    now: float,
) -> bool:
    """Close agents that fail workflows faster than any test could, and release them again (see above)."""
    settings = breaker_settings(config)
    if settings is None:
        return False
    bstate = state.get("breaker")
    if not isinstance(bstate, dict):
        bstate = state["breaker"] = {}
    for key in ("errors", "agents"):
        if not isinstance(bstate.get(key), dict):
            bstate[key] = {}
    records: dict[str, Any] = bstate["agents"]
    window = settings["window_seconds"]
    changed = False

    try:
        found: list[dict[str, Any]] = client.recent_workflow_errors(
            settings["max_pipeline_reads"], settings["max_read_seconds"])
    except (OSError, ValueError) as exc:
        # Detection fails open (no new trips) but holds already set keep their timers and are still enforced.
        log_event(event="breaker_feed_error", error=str(exc))
        found = []
    breaker_record_errors(bstate, found, now, window)

    node_of_name = {name: entry["name"] for entry in config["nodes"] for name in entry["agent_names"]}
    watched = {
        str(agent["id"]): (agent, node_of_name[agent["name"]])
        for agent in remote_agents
        if agent.get("id") is not None and agent.get("name") in node_of_name
    }

    for agent_id in sorted(records, key=lambda value: int(value) if str(value).isdigit() else 0):
        record = records[agent_id]
        item = watched.get(agent_id)
        if not isinstance(record, dict) or item is None:
            del records[agent_id]  # retired, renamed or unreadable
            changed = True
            continue
        agent, node = item
        held_until = record.get("held_until")
        if held_until is None:
            if now - float(record.get("last_trip", 0)) > settings["forgive_after_seconds"]:
                del records[agent_id]
                changed = True
            continue
        if now >= float(held_until):
            if not apply:
                continue
            if bool(agent.get("no_schedule")):
                node_state = state.setdefault("nodes", {}).setdefault(node, {})
                managed = {str(value) for value in node_state.get("managed_agent_ids", [])} | {agent_id}
                node_state["managed_agent_ids"] = sorted(managed)
                node_state["managed_no_schedule"] = True
            record["held_until"] = None
            log_event(event="agent_breaker_released", node=node, agent_id=agent.get("id"), agent=agent.get("name"),
                      trips=record.get("trips"), still_closed=bool(agent.get("no_schedule")))
            changed = True
        elif not bool(agent.get("no_schedule")) and apply:
            if record.get("confirmed") is True:
                # Open again while held, after the close was confirmed: an operator did that. Respect it.
                record["held_until"] = None
                log_event(event="agent_breaker_hold_overridden", node=node, agent_id=agent.get("id"),
                          agent=agent.get("name"), trips=record.get("trips"))
            else:
                breaker_close(client, agent, node, record, persist, trips=record.get("trips"), retry=True)
            changed = True

    counts = breaker_counts(bstate, now, window)
    for agent_id in sorted(watched, key=int):
        agent, node = watched[agent_id]
        record = records.get(agent_id)
        if bool(agent.get("no_schedule")) or (isinstance(record, dict) and record.get("held_until") is not None):
            continue
        count, latest = counts.get(agent_id, (0, ""))
        if count == 0:
            continue
        on_probation = isinstance(record, dict)
        threshold = settings["probation_max_errors"] if on_probation else settings["max_errors"]
        log_event(event="breaker_agent_errors", node=node, agent_id=agent.get("id"), agent=agent.get("name"),
                  errors=count, threshold=threshold, probation=on_probation, window_seconds=window, last_error=latest)
        if count < threshold:
            continue
        trips = int(record.get("trips", 0)) + 1 if on_probation else 1
        hold = breaker_hold_seconds(settings, trips)
        facts = {"errors": count, "threshold": threshold, "trips": trips, "hold_seconds": hold, "last_error": latest}
        if not apply:
            log_event(event="agent_breaker_would_trip", node=node, agent_id=agent.get("id"),
                      agent=agent.get("name"), **facts)
            continue
        node_state = state.setdefault("nodes", {}).setdefault(node, {})
        node_state["managed_agent_ids"] = sorted({str(v) for v in node_state.get("managed_agent_ids", [])} - {agent_id})
        record = records[agent_id] = {
            "trips": trips, "last_trip": now, "held_until": now + hold, "confirmed": False, "node": node,
        }
        breaker_close(client, agent, node, record, persist, **facts)
        changed = True
    return changed


def fetch_text(url: str, timeout: float = 10) -> str:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "services-registry-woodpecker-load-controller/1"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", errors="replace")


def load_json(path: Path, default: Any = None) -> Any:
    if not path.exists() and default is not None:
        return default
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


def save_state(path: Path, state: dict[str, Any], *, durable: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent,
            prefix=path.name + ".", suffix=".tmp", delete=False,
        ) as handle:
            temporary = Path(handle.name)
            json.dump(state, handle, indent=2, sort_keys=True)
            handle.write("\n")
            if durable:
                handle.flush()
                os.fsync(handle.fileno())
        temporary.replace(path)
        temporary = None
        if durable:
            fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


LEGACY_SNAPSHOT_FIELDS = (
    "cpu_idle_seconds",
    "cpu_total_seconds",
    "memory_available_pct",
    "disk_available_pct",
    "disk_available_bytes",
    "load_per_cpu",
)


def snapshot_to_state(agent_state: dict[str, Any], current: NodeSnapshot) -> None:
    """Persist the scrape. The I/O counter goes under its own key so the previous_snapshot
    object keeps exactly the fields older controller versions read: rolling the script back
    must not make it fail on a state file this version wrote."""
    agent_state["previous_snapshot"] = {name: getattr(current, name) for name in LEGACY_SNAPSHOT_FIELDS}
    if current.io_waiting_seconds is not None and current.taken_at is not None:
        agent_state["previous_io"] = {
            "waiting_seconds": current.io_waiting_seconds,
            "taken_at": current.taken_at,
        }
    else:
        agent_state.pop("previous_io", None)


def snapshot_from_state(agent_state: dict[str, Any]) -> NodeSnapshot | None:
    raw = agent_state.get("previous_snapshot")
    if not isinstance(raw, dict):
        return None
    fields = {name: raw[name] for name in LEGACY_SNAPSHOT_FIELDS if name in raw}
    io = agent_state.get("previous_io")
    if isinstance(io, dict):
        fields["io_waiting_seconds"] = io.get("waiting_seconds")
        fields["taken_at"] = io.get("taken_at")
    return NodeSnapshot(**fields)


def log_event(**fields: Any) -> None:
    fields["timestamp"] = int(time.time())
    print(json.dumps(fields, sort_keys=True), flush=True)


def worker_lease_expiry(expires_at: Any, now: float | None = None) -> tuple[bool, str | None]:
    """Return whether an optional UTC lease deadline has passed.

    A malformed non-empty deadline is expired so a bad lease value closes the
    worker to new pipelines instead of silently leaving it schedulable.
    """
    if expires_at is None or expires_at == "":
        return False, None
    if not isinstance(expires_at, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", expires_at
    ):
        return True, "invalid expires_at"
    try:
        deadline = datetime.strptime(expires_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return True, "invalid expires_at"
    current = time.time() if now is None else now
    if current >= deadline.timestamp():
        return True, expires_at
    return False, None


def agent_readiness(
    agent: dict[str, Any],
    now: float,
    stale_after_seconds: int,
    controller_managed: bool = False,
) -> dict[str, Any]:
    """Explain API scheduling state separately from a fresh worker heartbeat."""
    raw_contact = agent.get("last_contact")
    contact_age = None
    heartbeat_state = "unknown"
    if raw_contact is not None:
        try:
            contact = float(raw_contact)
        except (TypeError, ValueError):
            heartbeat_state = "invalid"
        else:
            if not math.isfinite(contact) or contact <= 0:
                heartbeat_state = "invalid"
            else:
                contact_age = round(now - contact, 1)
                if contact_age < 0:
                    heartbeat_state = "future"
                elif contact_age > stale_after_seconds:
                    heartbeat_state = "stale"
                else:
                    heartbeat_state = "fresh"

    no_schedule = bool(agent.get("no_schedule"))
    reasons = []
    if no_schedule:
        reasons.append(
            "controller_drained" if controller_managed else "manual_or_external_no_schedule"
        )
    if heartbeat_state != "fresh":
        reasons.append(f"heartbeat_{heartbeat_state}")
    api_enabled = not no_schedule
    heartbeat_fresh = heartbeat_state == "fresh"
    capacity = agent.get("capacity")
    if isinstance(capacity, bool) or not isinstance(capacity, int) or capacity < 0:
        capacity = None
    return {
        "id": agent.get("id"),
        "name": agent.get("name"),
        "api_enabled": api_enabled,
        "heartbeat_state": heartbeat_state,
        "last_contact_age_seconds": contact_age,
        "capacity": capacity,
        "ready_to_poll": api_enabled and heartbeat_fresh,
        "controller_managed": controller_managed,
        "reasons": reasons,
    }


def log_agent_readiness(
    node: str,
    agents: list[dict[str, Any]],
    managed_ids: set[str],
    stale_after_seconds: int,
) -> None:
    now = time.time()
    inventory = [
        agent_readiness(
            agent,
            now,
            stale_after_seconds,
            str(agent.get("id")) in managed_ids,
        )
        for agent in agents
    ]
    log_event(
        event="agent_readiness",
        node=node,
        registered_agents=len(inventory),
        api_enabled_agents=sum(item["api_enabled"] for item in inventory),
        fresh_heartbeats=sum(item["heartbeat_state"] == "fresh" for item in inventory),
        ready_to_poll_agents=sum(item["ready_to_poll"] for item in inventory),
        ready_capacity=sum(item["capacity"] or 0 for item in inventory if item["ready_to_poll"]),
        stale_after_seconds=stale_after_seconds,
        agents=inventory,
    )


def run_cycle_v1(
    config: dict[str, Any],
    state: dict[str, Any],
    client: HTTPClient,
    apply: bool,
    persist: Callable[[], None] | None = None,
) -> bool:
    remote_agents: dict[str, list[dict[str, Any]]] = {}
    for agent in client.agents():
        name = agent.get("name")
        if isinstance(name, str):
            remote_agents.setdefault(name, []).append(agent)
    queue = client.queue()
    log_event(
        event="queue_observed",
        pending=len(queue.get("pending", [])),
        running=len(queue.get("running", [])),
        paused=bool(queue.get("paused", False)),
    )
    thresholds = config["thresholds"]
    changed = False
    configured_names = {entry["name"] for entry in config["agents"]}
    minimum_schedulable = int(config.get("minimum_schedulable_agents", 1))
    schedulable_remaining = sum(
        1
        for name in configured_names
        if any(not bool(agent.get("no_schedule")) for agent in remote_agents.get(name, []))
    )
    missing = sorted(configured_names - remote_agents.keys())
    for name in missing:
        log_event(event="agent_missing", agent=name)

    observations = []
    for entry in config["agents"]:
        name = entry["name"]
        agents = remote_agents.get(name, [])
        if not agents:
            continue
        agent_state = state.setdefault("agents", {}).setdefault(name, {})
        by_id = {str(agent.get("id")): agent for agent in agents if agent.get("id") is not None}
        managed_ids = {
            str(agent_id)
            for agent_id in agent_state.get("managed_agent_ids", [])
            if str(agent_id) in by_id and bool(by_id[str(agent_id)].get("no_schedule"))
        }
        agent_state["managed_agent_ids"] = sorted(managed_ids)
        schedulable = [agent for agent in agents if not bool(agent.get("no_schedule"))]
        log_agent_readiness(
            name,
            agents,
            managed_ids,
            int(config.get("agent_stale_after_seconds", 120)),
        )
        backing_config = entry.get("backing_storage")
        try:
            current = node_snapshot(
                fetch_text(entry["metrics_url"]),
                entry.get("filesystem_mountpoint", "/"),
            )
            backing_snapshot = None
            if backing_config is not None:
                backing_snapshot = filesystem_snapshot(
                    fetch_text(backing_config["metrics_url"]),
                    backing_config["filesystem_mountpoint"],
                    backing_config["filesystem_device"],
                )
            pressure = evaluate_pressure(
                current,
                snapshot_from_state(agent_state),
                thresholds_for_node(thresholds, entry),
                backing_config,
                backing_snapshot,
            )
        except (OSError, ValueError, urllib.error.URLError) as exc:
            fail_closed = bool(
                backing_config is not None
                or entry.get("fail_closed_on_metrics_error", False)
            )
            log_event(
                event="metrics_error",
                agent=name,
                fail_closed=fail_closed,
                error=str(exc),
            )
            if fail_closed:
                agent_state["previous_snapshot"] = None
                agent_state["overload_samples"] = 0
                agent_state["recovery_samples"] = 0
                agent_state["managed_no_schedule"] = bool(managed_ids)
                observations.append(
                    (name, agents, schedulable, agent_state, None, "telemetry_quarantine")
                )
            continue

        snapshot_to_state(agent_state, current)
        agent_state["managed_no_schedule"] = bool(managed_ids)
        action = update_hysteresis(
            agent_state,
            pressure,
            not bool(schedulable),
            int(config["stop_samples"]),
            int(config["resume_samples"]),
        )
        if (
            managed_ids
            and pressure.recovered
            and agent_state["recovery_samples"] >= int(config["resume_samples"])
        ):
            action = "restore"
        elif pressure.critical_storage_breach:
            action = "critical_drain"
        log_event(
            event="agent_observed",
            agent=name,
            agent_count=len(agents),
            schedulable_agents=len(schedulable),
            cpu_pct=None if pressure.cpu_pct is None else round(pressure.cpu_pct, 2),
            load_per_cpu=None if current.load_per_cpu is None else round(current.load_per_cpu, 3),
            io_pressure_pct=None if pressure.io_pressure_pct is None else round(pressure.io_pressure_pct, 2),
            memory_available_pct=round(pressure.memory_available_pct, 2),
            disk_available_pct=round(pressure.disk_available_pct, 2),
            backing_storage_available_pct=pressure.backing_storage_available_pct,
            backing_storage_available_bytes=pressure.backing_storage_available_bytes,
            breaches=list(pressure.breaches),
            no_schedule=not bool(schedulable),
            overload_samples=agent_state["overload_samples"],
            recovery_samples=agent_state["recovery_samples"],
            proposed_action=action,
            apply=apply,
        )
        observations.append((name, agents, schedulable, agent_state, pressure, action))

    if not apply:
        return False

    # Restore only IDs this controller actually drained; IDs paused by an
    # operator are never inferred from a group-level boolean.
    restores = [item for item in observations if item[5] == "restore"]
    for name, agents, schedulable, agent_state, _pressure, _action in restores:
        managed_ids = {str(agent_id) for agent_id in agent_state.get("managed_agent_ids", [])}
        restored = []
        for agent in agents:
            agent_id = str(agent.get("id"))
            if agent_id in managed_ids and bool(agent.get("no_schedule")):
                client.set_no_schedule(agent, False)
                restored.append(agent_id)
                log_event(event="agent_restored", agent=name, agent_id=agent.get("id"))
        if restored:
            agent_state["managed_agent_ids"] = sorted(managed_ids - set(restored))
            agent_state["managed_no_schedule"] = bool(agent_state["managed_agent_ids"])
            if not schedulable:
                schedulable_remaining += 1
            changed = True

    minimum_schedulable = int(config.get("minimum_schedulable_agents", 1))
    drains = sorted(
        (
            item
            for item in observations
            if item[5] in {"drain", "critical_drain", "telemetry_quarantine"}
        ),
        key=lambda item: (
            item[5] not in {"critical_drain", "telemetry_quarantine"},
            drain_priority(item[4]) if item[4] is not None else (0, 0, 0, 0),
        ),
        reverse=True,
    )
    for name, agents, schedulable, agent_state, _pressure, action in drains:
        critical = action in {"critical_drain", "telemetry_quarantine"}
        if not schedulable:
            continue
        if not critical and not drain_allowed(schedulable_remaining, minimum_schedulable):
            log_event(
                event="agent_drain_skipped",
                agent=name,
                reason="minimum_schedulable_agents",
                schedulable_agents=schedulable_remaining,
                minimum_schedulable_agents=minimum_schedulable,
            )
            continue
        drained = [
            drain_recorded_first(client, agent, agent_state, persist, agent=name, reason=action)
            for agent in schedulable
        ]
        if drained:
            schedulable_remaining -= 1
            changed = True
    return changed


def run_cycle_v2(
    config: dict[str, Any],
    state: dict[str, Any],
    client: HTTPClient,
    apply: bool,
    persist: Callable[[], None] | None = None,
) -> bool:
    """Apply load admission by physical host, including every matching agent ID."""
    remote_agents = client.agents()
    queue = client.queue()
    log_event(
        event="queue_observed",
        pending=len(queue.get("pending", [])),
        running=len(queue.get("running", [])),
        paused=bool(queue.get("paused", False)),
    )

    thresholds = config["thresholds"]
    nodes_state = state.setdefault("nodes", {})
    observations = []
    graded_inputs: dict[str, tuple[dict[str, Any], NodeSnapshot, Pressure]] = {}
    schedulable_nodes = 0
    changed = False
    now = time.time()
    # Before the nodes are read: a closed or released agent is then seen as such by the admission below.
    try:
        changed = run_failure_breaker(config, state, client, remote_agents, apply, persist, now) or changed
    except Exception as exc:  # noqa: BLE001 - an add-on: a defect in it must never stop the admission below
        log_event(event="breaker_error", error=f"{type(exc).__name__}: {exc}")
    for entry in config["nodes"]:
        name = entry["name"]
        configured_names = set(entry["agent_names"])
        agents = [agent for agent in remote_agents if agent.get("name") in configured_names]
        present_names = {agent.get("name") for agent in agents}
        for missing_name in sorted(configured_names - present_names):
            log_event(event="agent_missing", node=name, agent=missing_name)
        if not agents:
            log_event(event="node_missing", node=name)
            continue

        node_state = nodes_state.setdefault(name, {})
        by_id = {str(agent.get("id")): agent for agent in agents if agent.get("id") is not None}
        previously_managed = {str(agent_id) for agent_id in node_state.get("managed_agent_ids", [])}
        # Forget agents that disappeared or were manually returned to service.
        managed_ids = {
            agent_id
            for agent_id in previously_managed
            if agent_id in by_id and bool(by_id[agent_id].get("no_schedule"))
        }
        node_state["managed_agent_ids"] = sorted(managed_ids)
        log_agent_readiness(
            name,
            agents,
            managed_ids,
            int(config.get("agent_stale_after_seconds", 120)),
        )

        expired, expiry_reason = worker_lease_expiry(entry.get("expires_at"), now)
        if expired:
            schedulable = [agent for agent in agents if not bool(agent.get("no_schedule"))]
            node_state["lease_expired"] = True
            node_state["lease_expiry_reason"] = expiry_reason
            node_state["managed_agent_ids"] = sorted(managed_ids)
            node_state["managed_no_schedule"] = bool(managed_ids)
            log_event(
                event="worker_lease_expired",
                node=name,
                expires_at=entry.get("expires_at"),
                reason=expiry_reason,
                agents_to_drain=[agent.get("id") for agent in schedulable],
                apply=apply,
            )
            if apply:
                for agent in schedulable:
                    try:
                        client.set_no_schedule(agent, True)
                    except Exception as exc:
                        log_event(
                            event="worker_lease_expiry_drain_failed",
                            node=name,
                            agent_id=agent.get("id"),
                            agent=agent.get("name"),
                            error=str(exc),
                        )
                    else:
                        changed = True
                        log_event(
                            event="worker_lease_agent_drained",
                            node=name,
                            agent_id=agent.get("id"),
                            agent=agent.get("name"),
                            reason=expiry_reason,
                        )
            continue

        # Explicit operational hold: keep controller-managed agents closed,
        # and close any currently open agents without disturbing running jobs.
        # Previously operator-held IDs are never added to managed_agent_ids.
        if entry.get("admission_hold", False):
            schedulable = [agent for agent in agents if not bool(agent.get("no_schedule"))]
            log_event(event="node_admission_hold", node=name, agents_to_drain=[a.get("id") for a in schedulable], apply=apply)
            if apply:
                node_state["full_drain_pending_recovery"] = True
                node_state["recovery_samples"] = 0
                for agent in schedulable:
                    drain_recorded_first(
                        client, agent, node_state, persist,
                        node=name, agent=agent.get("name"), reason="admission_hold",
                    )
                    changed = True
            continue

        schedulable = [agent for agent in agents if not bool(agent.get("no_schedule"))]
        if schedulable:
            schedulable_nodes += 1
        # A fully drained node must recover for the full hysteresis window
        # before graded admission can reopen any of its managed holds. Infer
        # this for older state files too, which did not record the barrier.
        if not managed_ids:
            node_state.pop("full_drain_pending_recovery", None)
        elif not schedulable:
            node_state["full_drain_pending_recovery"] = True

        backing_config = entry.get("backing_storage")
        physical_config = entry.get("physical_memory")
        cpu_guard = entry.get("cpu_busy")
        try:
            metrics_text = fetch_text(entry["metrics_url"])
            current = node_snapshot(
                metrics_text,
                entry.get("filesystem_mountpoint", "/"),
            )
            if cpu_guard is not None:
                sample = cpu_guard_sample(metrics_text, current.taken_at)
                previous_cpu = node_state.get("cpu_guard_baseline")
                # Persist a valid baseline even when the first sample, a reset,
                # or too long a gap requires a fail-closed warm-up cycle.
                node_state["cpu_guard_baseline"] = sample
                # A baseline older than max_sample_age_seconds means this controller was late (slow API calls,
                # aborted cycles), not that the node's telemetry failed: the counters still give the average since
                # then. Past CPU_LATE_BASELINE_FACTOR times that age it is a gap, and fails closed like a first sample.
                max_age = cpu_guard["max_sample_age_seconds"]
                cpu_busy = cpu_guard_pct(sample, previous_cpu, max_age * CPU_LATE_BASELINE_FACTOR)
                baseline_age = sample["taken_at"] - previous_cpu["taken_at"]
                cpu_late = baseline_age > max_age
            backing_snapshot = None
            if backing_config is not None:
                backing_snapshot = filesystem_snapshot(
                    fetch_text(backing_config["metrics_url"]),
                    backing_config["filesystem_mountpoint"],
                    backing_config["filesystem_device"],
                )
            pressure = evaluate_pressure(
                current,
                snapshot_from_state(node_state),
                thresholds_for_node(thresholds, entry),
                backing_config,
                backing_snapshot,
            )
            if cpu_guard is not None:
                breaches = pressure.breaches
                if cpu_busy >= cpu_guard["stop_pct"]:
                    breaches = (*breaches, "cpu_busy")
                unrecovered = pressure.unrecovered
                # A long average can hide how busy the host is now: it may close slots but never reopens one, and
                # it keeps a cpu_busy latch until an on-time sample says otherwise.
                if cpu_late or cpu_busy > cpu_guard["resume_pct"]:
                    unrecovered = (*unrecovered, "cpu_busy")
                if cpu_late:
                    unrecovered = (*unrecovered, "cpu_unknown")
                    log_event(event="cpu_baseline_late", node=name, baseline_age_seconds=round(baseline_age),
                              cpu_pct=round(cpu_busy, 2))
                pressure = replace(pressure, cpu_pct=cpu_busy, breaches=breaches,
                                   recovered=pressure.recovered and not cpu_late and cpu_busy <= cpu_guard["resume_pct"],
                                   unrecovered=unrecovered)
            if physical_config is not None:
                if "prometheus" in physical_config:
                    physical_pct = prometheus_physical_pct(physical_config["prometheus"], physical_config["expected_nodename"])
                else:
                    physical_pct = physical_memory_pct(fetch_text(physical_config["metrics_url"]), physical_config["expected_nodename"])
                pressure = physical_memory_pressure(pressure, physical_pct, physical_config)
            if cpu_guard is not None:
                sample_age = time.time() - sample["taken_at"]
                if not math.isfinite(sample_age) or not 0 <= sample_age <= cpu_guard["max_sample_age_seconds"]:
                    raise ValueError("CPU sample expired before admission decision")
        except (OSError, ValueError, urllib.error.URLError) as exc:
            fail_closed = bool(
                backing_config is not None
                or physical_config is not None
                or cpu_guard is not None
                or entry.get("load_thresholds") is not None
                or entry.get("fail_closed_on_metrics_error", False)
            )
            log_event(
                event="metrics_error",
                node=name,
                fail_closed=fail_closed,
                error=str(exc),
            )
            if fail_closed:
                node_state["previous_snapshot"] = None
                node_state["overload_samples"] = 0
                node_state["recovery_samples"] = 0
                node_state["managed_no_schedule"] = bool(managed_ids)
                observations.append(
                    (name, agents, schedulable, node_state, None, "telemetry_quarantine")
                )
            continue

        snapshot_to_state(node_state, current)
        node_state["managed_no_schedule"] = bool(managed_ids)
        pressure = apply_hysteresis_latch(node_state, pressure, int(config["stop_samples"]))
        action = update_hysteresis(
            node_state,
            pressure,
            no_schedule=not bool(schedulable),
            stop_samples=int(config["stop_samples"]),
            resume_samples=int(config["resume_samples"]),
        )
        if (
            node_state.get("full_drain_pending_recovery")
            and pressure.recovered
            and node_state["recovery_samples"] >= int(config["resume_samples"])
        ):
            node_state.pop("full_drain_pending_recovery", None)
        if (
            managed_ids
            and pressure.recovered
            and node_state["recovery_samples"] >= int(config["resume_samples"])
        ):
            # Restore only IDs this controller managed after all required
            # guest and backing-storage signals recover for the full window.
            action = "restore"
        elif pressure.critical_storage_breach or "physical_memory" in pressure.breaches:
            action = "critical_drain"
        elif "cpu_busy" in pressure.breaches and node_state["overload_samples"] >= int(config["stop_samples"]):
            # An explicitly enabled safety limit must not be bypassed by the
            # last-node availability floor after its hysteresis window.
            action = "critical_drain"
        if entry.get("graded") is not None:
            # A graded host reopens one agent at a time (see graded_step), not all at once.
            if action == "restore":
                action = None
            graded_inputs[name] = (entry, current, pressure)
        log_event(
            event="node_observed",
            node=name,
            agent_count=len(agents),
            schedulable_agents=len(schedulable),
            cpu_pct=None if pressure.cpu_pct is None else round(pressure.cpu_pct, 2),
            load_per_cpu=None if current.load_per_cpu is None else round(current.load_per_cpu, 3),
            io_pressure_pct=None if pressure.io_pressure_pct is None else round(pressure.io_pressure_pct, 2),
            memory_available_pct=round(pressure.memory_available_pct, 2),
            physical_memory_available_pct=pressure.physical_memory_available_pct,
            disk_available_pct=round(pressure.disk_available_pct, 2),
            backing_storage_available_pct=pressure.backing_storage_available_pct,
            backing_storage_available_bytes=pressure.backing_storage_available_bytes,
            breaches=list(pressure.breaches),
            latched_breaches=node_state["latched_breaches"],
            overload_samples=node_state["overload_samples"],
            recovery_samples=node_state["recovery_samples"],
            proposed_action=action,
            apply=apply,
        )
        observations.append((name, agents, schedulable, node_state, pressure, action))

    if not apply:
        return False

    # Other nodes and exporters may have taken time to scrape. Never admit
    # based on a CPU sample which expired while this cycle was collecting.
    configs_by_name = {entry["name"]: entry for entry in config["nodes"]}
    for index, item in enumerate(observations):
        name, agents, schedulable, node_state, pressure, action = item
        if pressure is not None and not cpu_guard_fresh(configs_by_name[name], node_state):
            node_state["overload_samples"] = node_state["recovery_samples"] = 0
            observations[index] = (name, agents, schedulable, node_state, None, "telemetry_quarantine")
            log_event(event="metrics_error", node=name, fail_closed=True, error="CPU sample expired before actions")

    def quarantine_expired_cpu(name: str, node_state: dict[str, Any], opened: list[dict[str, Any]]) -> None:
        node_state["overload_samples"] = node_state["recovery_samples"] = 0
        node_state["full_drain_pending_recovery"] = True
        log_event(event="metrics_error", node=name, fail_closed=True, error="CPU sample expired before opening")
        for agent in opened:
            drain_recorded_first(client, agent, node_state, persist, node=name,
                                 agent=agent.get("name"), reason="telemetry_quarantine")

    minimum_schedulable = int(config.get("minimum_schedulable_nodes", 1))
    # Restore healthy capacity before drains; only controller-managed IDs can be
    # restored, so a manual no_schedule hold survives recovery.
    for name, agents, schedulable, node_state, _pressure, action in observations:
        if action != "restore":
            continue
        managed_ids = {str(agent_id) for agent_id in node_state.get("managed_agent_ids", [])}
        restored = []
        opened = list(schedulable)
        expired = False
        for agent in agents:
            agent_id = str(agent.get("id"))
            if agent_id in managed_ids and bool(agent.get("no_schedule")):
                if not cpu_guard_fresh(configs_by_name[name], node_state):
                    quarantine_expired_cpu(name, node_state, opened)
                    changed = bool(opened) or changed
                    expired = True
                    break
                try:
                    client.set_no_schedule(agent, False)
                except (OSError, ValueError) as exc:
                    if configs_by_name[name].get("cpu_busy") is None:
                        raise
                    log_event(event="agent_open_unconfirmed", node=name, agent_id=agent.get("id"), error=str(exc))
                    quarantine_expired_cpu(name, node_state, opened + [agent])
                    changed = True
                    expired = True
                    break
                restored.append(agent_id)
                opened.append(agent)
                if not cpu_guard_fresh(configs_by_name[name], node_state):
                    quarantine_expired_cpu(name, node_state, opened)
                    changed = True
                    expired = True
                    break
                log_event(event="agent_restored", node=name, agent_id=agent.get("id"), agent=agent.get("name"))
        if restored and not expired:
            node_state["managed_agent_ids"] = sorted(managed_ids - set(restored))
            node_state["managed_no_schedule"] = bool(node_state["managed_agent_ids"])
            if not schedulable:
                schedulable_nodes += 1
            changed = True

    critical_drains = sorted(
        (
            item
            for item in observations
            if item[5] in {"critical_drain", "telemetry_quarantine"}
        ),
        key=lambda item: (
            item[5] != "telemetry_quarantine",
            drain_priority(item[4]) if item[4] is not None else (0, 0, 0, 0),
        ),
        reverse=True,
    )
    normal_drains = sorted(
        (item for item in observations if item[5] == "drain"),
        key=lambda item: drain_priority(item[4]),
        reverse=True,
    )
    protected_graded = set()
    for name, agents, schedulable, node_state, _pressure, action in critical_drains + normal_drains:
        if not schedulable:
            continue
        critical = action in {"critical_drain", "telemetry_quarantine"}
        if not critical and schedulable_nodes <= minimum_schedulable:
            protected_graded.add(name)
            log_event(
                event="node_drain_skipped",
                node=name,
                reason="minimum_schedulable_nodes",
                schedulable_nodes=schedulable_nodes,
                minimum_schedulable_nodes=minimum_schedulable,
            )
            continue
        # Record the full-node recovery barrier before the first API write;
        # drain_recorded_first persists it together with the managed agent ID.
        node_state["full_drain_pending_recovery"] = True
        drained = [
            drain_recorded_first(
                client,
                agent,
                node_state,
                persist,
                node=name,
                agent=agent.get("name"),
                reason=action,
            )
            for agent in schedulable
        ]
        if drained:
            schedulable_nodes -= 1
            changed = True

    # Graded hosts that were not drained outright: open or close one agent to follow headroom.
    stale_after = int(config.get("agent_stale_after_seconds", 120))
    for name, agents, _schedulable, node_state, pressure, action in observations:
        if name not in graded_inputs or pressure is None:
            continue
        if action in {"drain", "critical_drain", "telemetry_quarantine"} and name not in protected_graded:
            continue
        entry, current, _ = graded_inputs[name]
        graded = entry["graded"]
        order = {agent_name: index for index, agent_name in enumerate(entry["agent_names"])}
        ordered = sorted(agents, key=lambda agent: (order.get(agent.get("name"), len(order)), int(agent.get("id") or 0)))
        fresh_ids = {
            str(agent.get("id"))
            for agent in agents
            if agent_readiness(agent, now, stale_after)["heartbeat_state"] == "fresh"
        }
        managed_ids = {str(agent_id) for agent_id in node_state.get("managed_agent_ids", [])}
        headroom = graded_headroom(current, pressure, thresholds_for_node(thresholds, entry), graded)
        # A guarded host reopens only after a full window without a breach or a latched signal.
        guard_pending = (
            (entry.get("physical_memory") is not None or entry.get("cpu_busy") is not None)
            and bool(managed_ids)
            and node_state["recovery_samples"] < int(config["resume_samples"])
        )
        step, agent, facts = graded_step(
            node_state, ordered, fresh_ids, managed_ids, headroom, graded, bool(pressure.breaches) or guard_pending
        )
        if step == "open" and node_state.get("full_drain_pending_recovery"):
            # Keep the graded interval satisfied while the full-node recovery
            # barrier is pending. Once the full window is met, reopening can
            # begin immediately and subsequent agents still open gradually.
            node_state["graded_open_samples"] = int(graded.get("open_samples", 6))
            step, agent = None, None
        log_event(event="node_graded", node=name, proposed_action=step, **facts)
        report_under_target(
            config, name, node_state, pressure, facts, now,
            sum(agent_slots(a) for a in ordered
                if str(a.get("id")) in fresh_ids & managed_ids and bool(a.get("no_schedule"))),
        )
        if step is None or agent is None:
            continue
        if step == "open" and not cpu_guard_fresh(entry, node_state):
            quarantine_expired_cpu(name, node_state, [a for a in agents if not bool(a.get("no_schedule"))])
            changed = True
            continue
        agent_id = str(agent.get("id"))
        if step == "close":
            drain_recorded_first(
                client, agent, node_state, persist,
                node=name, agent=agent.get("name"), reason="graded_close",
            )
            managed_ids.add(agent_id)
        else:
            try:
                client.set_no_schedule(agent, False)
            except (OSError, ValueError) as exc:
                if entry.get("cpu_busy") is None:
                    raise
                log_event(event="agent_open_unconfirmed", node=name, agent_id=agent_id, error=str(exc))
                quarantine_expired_cpu(name, node_state, [a for a in agents if not bool(a.get("no_schedule")) and a is not agent] + [agent])
                changed = True
                continue
            if not cpu_guard_fresh(entry, node_state):
                quarantine_expired_cpu(name, node_state, [a for a in agents if not bool(a.get("no_schedule")) and a is not agent] + [agent])
                changed = True
                continue
            managed_ids.discard(agent_id)
        node_state["managed_agent_ids"] = sorted(managed_ids)
        node_state["managed_no_schedule"] = bool(managed_ids)
        log_event(
            event="agent_graded_closed" if step == "close" else "agent_graded_opened",
            node=name,
            agent_id=agent.get("id"),
            agent=agent.get("name"),
            **facts,
        )
        changed = True
    return changed


def run_cycle(
    config: dict[str, Any],
    state: dict[str, Any],
    client: HTTPClient,
    apply: bool,
    persist: Callable[[], None] | None = None,
) -> bool:
    if config["version"] == 1:
        return run_cycle_v1(config, state, client, apply, persist)
    return run_cycle_v2(config, state, client, apply, persist)


def validate_backing_storage(entry: dict[str, Any]) -> None:
    backing = entry.get("backing_storage")
    if backing is None:
        return
    if not isinstance(backing, dict):
        raise ValueError("backing_storage must be an object")
    for key in ("metrics_url", "filesystem_mountpoint", "filesystem_device"):
        if not isinstance(backing.get(key), str) or not backing[key]:
            raise ValueError(f"backing_storage must declare {key}")
    for key in ("disk_stop_pct", "disk_resume_pct"):
        value = backing.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100:
            raise ValueError(f"backing_storage {key} must be between 0 and 100")
    if backing["disk_resume_pct"] <= backing["disk_stop_pct"]:
        raise ValueError("backing_storage resume percentage must be higher than stop percentage")
    minimum_free_bytes = backing.get("minimum_free_bytes")
    if minimum_free_bytes is not None and (
        isinstance(minimum_free_bytes, bool)
        or not isinstance(minimum_free_bytes, int)
        or minimum_free_bytes <= 0
    ):
        raise ValueError("backing_storage minimum_free_bytes must be a positive integer when set")


def validate_io_thresholds(source: dict[str, Any], where: str) -> None:
    """The I/O pressure limits are optional, but a stop without a resume (or the reverse)
    would drain without a way back, and a resume at or above the stop would flap."""
    present = [key for key in IO_THRESHOLD_KEYS if key in source]
    if not present:
        return
    if len(present) != len(IO_THRESHOLD_KEYS):
        raise ValueError(f"{where}: io_pressure_stop_pct and io_pressure_resume_pct must be set together")
    stop, resume = (source[key] for key in IO_THRESHOLD_KEYS)
    for value in (stop, resume):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError(f"{where}: I/O pressure thresholds must be finite numbers")
    if not 0 < resume < stop <= 100:
        raise ValueError(f"{where}: I/O pressure thresholds need 0 < resume < stop <= 100")


def validate_config(config: dict[str, Any]) -> None:
    version = config.get("version")
    if version not in {1, 2}:
        raise ValueError("unsupported controller config version")
    if not config.get("woodpecker_url"):
        raise ValueError("config must declare woodpecker_url")
    stale_after = config.get("agent_stale_after_seconds", 120)
    if isinstance(stale_after, bool) or not isinstance(stale_after, int) or stale_after <= 0:
        raise ValueError("agent_stale_after_seconds must be a positive integer")
    if version == 1:
        agents = config.get("agents")
        if not isinstance(agents, list) or not agents:
            raise ValueError("version 1 config must declare agents")
        if any(not isinstance(entry, dict) for entry in agents):
            raise ValueError("each version 1 agent configuration must be an object")
        agent_names = [entry.get("name") for entry in agents]
        if any(not isinstance(name, str) or not name for name in agent_names):
            raise ValueError("each version 1 agent must declare a name")
        if len(agent_names) != len(set(agent_names)):
            raise ValueError("version 1 agent names must be unique; duplicate live IDs are grouped by name")
        for entry in agents:
            validate_backing_storage(entry)
        minimum_schedulable = int(config.get("minimum_schedulable_agents", 1))
        if minimum_schedulable < 1 or minimum_schedulable > len(agents):
            raise ValueError("minimum_schedulable_agents must be between 1 and the agent count")
    else:
        nodes = config.get("nodes")
        if not isinstance(nodes, list) or not nodes:
            raise ValueError("version 2 config must declare nodes")
        minimum_schedulable = int(config.get("minimum_schedulable_nodes", 1))
        if minimum_schedulable < 0 or minimum_schedulable > len(nodes):
            raise ValueError("minimum_schedulable_nodes must be between 0 and the node count")
        if any(not isinstance(node, dict) for node in nodes):
            raise ValueError("each node configuration must be an object")
        node_names = [node.get("name") for node in nodes]
        if any(not isinstance(name, str) or not name for name in node_names):
            raise ValueError("each node must have a non-empty name")
        if len(node_names) != len(set(node_names)):
            raise ValueError("node names must be unique")
        if any(not isinstance(node.get("agent_names"), list) for node in nodes):
            raise ValueError("each node must declare agent_names as a list")
        agent_names = [agent for node in nodes for agent in node["agent_names"]]
        if any(not isinstance(name, str) or not name for name in agent_names):
            raise ValueError("each node must declare non-empty agent_names")
        if len(agent_names) != len(set(agent_names)):
            raise ValueError("each Woodpecker agent name must belong to exactly one node")
        for node in nodes:
            validate_backing_storage(node)
            cpu_guard = node.get("cpu_busy")
            if cpu_guard is not None:
                if not isinstance(cpu_guard, dict) or set(cpu_guard) != {"stop_pct", "resume_pct", "max_sample_age_seconds"}:
                    raise ValueError("cpu_busy must declare stop_pct, resume_pct and max_sample_age_seconds only")
                for key in cpu_guard:
                    value = cpu_guard[key]
                    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                        raise ValueError(f"cpu_busy {key} must be finite")
                if not 0 <= cpu_guard["resume_pct"] < cpu_guard["stop_pct"] <= 100:
                    raise ValueError("cpu_busy resume must be lower than stop, both within 0..100")
                if cpu_guard["max_sample_age_seconds"] < max(1, config.get("interval_seconds", 30)):
                    raise ValueError("cpu_busy max_sample_age_seconds must cover the controller interval")
            if "admission_hold" in node and not isinstance(node["admission_hold"], bool):
                raise ValueError("admission_hold must be a boolean")
            physical = node.get("physical_memory")
            if physical is not None:
                common = {"expected_nodename", "stop_pct", "resume_pct"}
                if not isinstance(physical, dict) or set(physical) not in (common | {"metrics_url"}, common | {"prometheus"}):
                    raise ValueError("physical_memory must declare one source, expected_nodename, stop_pct and resume_pct only")
                if "metrics_url" in physical and (not isinstance(physical["metrics_url"], str) or not physical["metrics_url"]):
                    raise ValueError("physical_memory metrics_url must be non-empty")
                if "prometheus" in physical:
                    validate_prometheus_source(physical["prometheus"])
                if not isinstance(physical["expected_nodename"], str) or not physical["expected_nodename"]:
                    raise ValueError("physical_memory expected_nodename must be non-empty")
                for key in ("stop_pct", "resume_pct"):
                    value = physical[key]
                    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 100:
                        raise ValueError(f"physical_memory {key} must be a finite percentage")
                if physical["resume_pct"] <= physical["stop_pct"]:
                    raise ValueError("physical_memory resume percentage must be higher than stop percentage")
            disk_thresholds = node.get("disk_thresholds")
            if disk_thresholds is not None:
                if not isinstance(disk_thresholds, dict):
                    raise ValueError("node disk_thresholds must be an object")
                if set(disk_thresholds) != {"stop_pct", "resume_pct"}:
                    raise ValueError("node disk_thresholds must declare stop_pct and resume_pct only")
                for key, value in disk_thresholds.items():
                    if (
                        isinstance(value, bool)
                        or not isinstance(value, (int, float))
                        or not math.isfinite(value)
                        or not 0 <= value <= 100
                    ):
                        raise ValueError(f"node disk_thresholds {key} must be between 0 and 100")
                if disk_thresholds["resume_pct"] <= disk_thresholds["stop_pct"]:
                    raise ValueError("node disk resume percentage must be higher than stop percentage")
            load_thresholds = node.get("load_thresholds")
            if load_thresholds is not None:
                if not isinstance(load_thresholds, dict) or set(load_thresholds) != {"stop", "resume"}:
                    raise ValueError("node load_thresholds must declare stop and resume only")
                stop, resume = load_thresholds["stop"], load_thresholds["resume"]
                if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in (stop, resume)):
                    raise ValueError("node load_thresholds must be finite numbers")
                if not 0 <= resume < stop:
                    raise ValueError("node load resume must be non-negative and lower than stop")
            if node.get("graded") is not None:
                validate_graded(node, config["thresholds"])
            if (
                "fail_closed_on_metrics_error" in node
                and not isinstance(node["fail_closed_on_metrics_error"], bool)
            ):
                raise ValueError("fail_closed_on_metrics_error must be a boolean")
    required = {
        "cpu_stop_pct",
        "cpu_resume_pct",
        "memory_stop_pct",
        "memory_resume_pct",
        "disk_stop_pct",
        "disk_resume_pct",
    }
    if not required.issubset(config.get("thresholds", {})):
        raise ValueError("controller thresholds are incomplete")
    if config["thresholds"]["cpu_resume_pct"] >= config["thresholds"]["cpu_stop_pct"]:
        raise ValueError("cpu resume threshold must be lower than stop threshold")
    load_stop = config["thresholds"].get("load_per_cpu_stop")
    load_resume = config["thresholds"].get("load_per_cpu_resume")
    if (load_stop is None) != (load_resume is None):
        raise ValueError("normalized load stop and resume thresholds must be configured together")
    if load_stop is not None:
        if (
            isinstance(load_stop, bool)
            or not isinstance(load_stop, (int, float))
            or not math.isfinite(load_stop)
            or load_stop <= 0
        ):
            raise ValueError("load_per_cpu_stop must be a positive number")
        if (
            isinstance(load_resume, bool)
            or not isinstance(load_resume, (int, float))
            or not math.isfinite(load_resume)
            or load_resume < 0
            or load_resume >= load_stop
        ):
            raise ValueError("load_per_cpu_resume must be non-negative and lower than stop")
    if config["thresholds"]["memory_resume_pct"] <= config["thresholds"]["memory_stop_pct"]:
        raise ValueError("memory resume threshold must be higher than stop threshold")
    if config["thresholds"]["disk_resume_pct"] <= config["thresholds"]["disk_stop_pct"]:
        raise ValueError("disk resume threshold must be higher than stop threshold")
    validate_io_thresholds(config["thresholds"], "controller thresholds")
    for entry in config["nodes"] if version == 2 else config["agents"]:
        validate_io_thresholds(entry, f"{entry.get('name')!r}")
    validate_failure_breaker(config)
    period = config.get("under_target_alert_seconds", UNDER_TARGET_ALERT_SECONDS)
    if isinstance(period, bool) or not isinstance(period, int) or period <= 0:
        raise ValueError("under_target_alert_seconds must be a positive integer")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--state", type=Path, default=Path("/var/lib/woodpecker-load-controller/state.json"))
    parser.add_argument(
        "--token-file",
        type=Path,
        help="read the Woodpecker API token from a root-managed file instead of the environment",
    )
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--apply", action="store_true", help="allow no_schedule API changes")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])
    try:
        token = (
            args.token_file.read_text(encoding="utf-8").strip()
            if args.token_file
            else os.getenv("WOODPECKER_TOKEN")
        )
    except OSError as exc:
        print(f"could not read Woodpecker token: {exc}", file=sys.stderr)
        return 2
    if not token:
        print("WOODPECKER_TOKEN or --token-file is required", file=sys.stderr)
        return 2
    try:
        config = load_json(args.config)
        validate_config(config)
        state = load_json(args.state, {"version": config["version"], "agents": {}, "nodes": {}})
        client = HTTPClient(config["woodpecker_url"], token)
        while True:
            try:
                run_cycle(config, state, client, args.apply, lambda: save_state(args.state, state, durable=True))
                save_state(args.state, state)
            except (OSError, ValueError, urllib.error.HTTPError, urllib.error.URLError) as exc:
                log_event(event="controller_error", error=str(exc))
                if args.once:
                    return 1
            if args.once:
                return 0
            time.sleep(float(config.get("interval_seconds", 30)))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"load controller configuration error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
