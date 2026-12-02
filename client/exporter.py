#!/usr/bin/env python3
"""GPU Prometheus Exporter for LXC-based clusters.

Design goals:
  * No config file, no on-disk state - everything is discovered from NVML and
    /proc, and process identities are re-derived on every collection cycle.
  * The collection loop runs in the main thread and prometheus_client's HTTP
    server in a daemon thread. A cycle that never finishes therefore keeps
    serving the last snapshot, which is why the exporter also pings the
    systemd watchdog while cycles keep completing (see gpu-exporter.service).
  * ``/metrics`` must never expose a partial/empty process list while a
    collection cycle is in flight, so the ``gpu_process_*`` and
    ``gpu_container_*`` series are maintained by diffing (add/update + remove
    stale) instead of ``clear()`` + repopulate.
  * Optional telemetry is isolated per metric and per GPU: an unsupported NVML
    query removes that series only (a gap is the honest signal) and never takes
    the rest of the GPU's metrics down with it. A GPU that disappears from NVML
    is treated the same way: it keeps ``gpu_up=0`` and ``gpu_info`` and loses
    every other series, so no dashboard shows a frozen last reading.
  * Fail loudly: if NVML cannot be initialised the process exits non-zero so
    systemd restarts it, instead of serving an empty-but-"healthy" endpoint.
"""

import argparse
import errno
import os
import re
import signal
import socket
import sys
import threading
import time

import pynvml
from prometheus_client import Counter, Gauge, start_http_server

PORT = 9745
# Collect every 5s. Prometheus scrapes every 20s (see server/prometheus.yml);
# collecting faster than the scrape interval keeps samples fresh and avoids
# sampling every scrape from the same stale snapshot. Can be overridden with
# --interval.
INTERVAL = 5
# Bumped by every release that changes the metric surface. Exposed as
# ``gpu_exporter_build_info{version=...}`` so "does this node run the new
# exporter?" is one query instead of an SSH session.
EXPORTER_VERSION = "1.7.0"

# /proc in production; the tests point this at a fixture directory so PID
# reuse, container moves and process exit can be scripted without a GPU.
PROC_ROOT = os.environ.get("GPU_EXPORTER_PROC_ROOT", "/proc")
# Kernel log used for Xid reporting; overridable (see --xid-kmsg).
KMSG_PATH = "/dev/kmsg"


def _clock_ticks():
    """USER_HZ, used to turn /proc/<pid>/stat times into seconds."""
    try:
        return float(os.sysconf("SC_CLK_TCK")) or 100.0
    except (AttributeError, ValueError, OSError):
        return 100.0


CLOCK_TICKS = _clock_ticks()

# ---------------------------------------------------------------------------
# Static / semi-static metrics
# ---------------------------------------------------------------------------
gpu_info = Gauge(
    "gpu_info",
    "GPU static information",
    ["gpu_index", "uuid", "name", "memory_total"],
)

# ---------------------------------------------------------------------------
# Dynamic per-GPU metrics
# ---------------------------------------------------------------------------
gpu_up = Gauge(
    "gpu_up",
    "1 if NVML reported this GPU during the last collection cycle, 0 otherwise",
    ["gpu_index"],
)
gpu_utilization_percent = Gauge(
    "gpu_utilization_percent", "GPU utilization", ["gpu_index"]
)
gpu_memory_utilization_percent = Gauge(
    "gpu_memory_utilization_percent", "Memory controller utilization", ["gpu_index"]
)
gpu_memory_used_bytes = Gauge(
    "gpu_memory_used_bytes", "GPU memory used", ["gpu_index"]
)
gpu_memory_free_bytes = Gauge(
    "gpu_memory_free_bytes", "GPU memory free", ["gpu_index"]
)
gpu_memory_total_bytes = Gauge(
    "gpu_memory_total_bytes", "GPU memory total", ["gpu_index"]
)
gpu_temperature_celsius = Gauge(
    "gpu_temperature_celsius", "GPU temperature", ["gpu_index"]
)
gpu_power_draw_watts = Gauge(
    "gpu_power_draw_watts", "GPU power draw", ["gpu_index"]
)
gpu_power_limit_watts = Gauge(
    "gpu_power_limit_watts", "GPU power management limit", ["gpu_index"]
)
gpu_fan_speed_percent = Gauge(
    "gpu_fan_speed_percent", "GPU fan speed", ["gpu_index"]
)
gpu_clock_sm_mhz = Gauge(
    "gpu_clock_sm_mhz", "SM clock", ["gpu_index"]
)
gpu_clock_memory_mhz = Gauge(
    "gpu_clock_memory_mhz", "Memory clock", ["gpu_index"]
)
gpu_performance_state = Gauge(
    "gpu_performance_state",
    "NVML performance state (P-state, 0 = maximum performance)",
    ["gpu_index"],
)
gpu_violation_seconds_total = Counter(
    "gpu_violation_seconds_total",
    "Time the GPU spent throttled by this reason since the driver counter was reset",
    ["gpu_index", "reason"],
)

# ---------------------------------------------------------------------------
# Process-level metrics (kept in sync by diffing, never cleared in bulk)
# ---------------------------------------------------------------------------
gpu_process_info = Gauge(
    "gpu_process_info",
    "GPU process metadata",
    ["gpu_index", "pid", "container", "command"],
)
gpu_process_memory_bytes = Gauge(
    "gpu_process_memory_bytes",
    "GPU memory used by process",
    ["gpu_index", "pid", "container"],
)
# One series per process, *not* per (gpu, process): a process using four GPUs
# must not have its CPU and RSS counted four times.
gpu_process_cpu_cores = Gauge(
    "gpu_process_cpu_cores",
    "CPU cores used by the process since the previous cycle (may exceed 1)",
    ["pid", "container"],
)
gpu_process_rss_bytes = Gauge(
    "gpu_process_rss_bytes",
    "Resident memory of the process",
    ["pid", "container"],
)

# ---------------------------------------------------------------------------
# Container aggregates (only processes NVML reports as GPU users)
# ---------------------------------------------------------------------------
gpu_container_memory_bytes = Gauge(
    "gpu_container_memory_bytes",
    "GPU memory attributed to the container, summed over GPUs and PIDs",
    ["container"],
)
gpu_container_cpu_cores = Gauge(
    "gpu_container_cpu_cores",
    "CPU cores used by the container's GPU processes, each process counted once",
    ["container"],
)
gpu_container_processes = Gauge(
    "gpu_container_processes",
    "Number of distinct GPU PIDs attributed to the container",
    ["container"],
)
gpu_container_gpus = Gauge(
    "gpu_container_gpus", "Number of distinct GPUs used by the container", ["container"]
)

# ---------------------------------------------------------------------------
# Xid reporting (P4). Counters start at 0 on every exporter start: a restart
# looks like a normal counter reset to PromQL, and events emitted while the
# exporter was down (or lost to a ring buffer overflow) are simply missing.
# ---------------------------------------------------------------------------
gpu_xid_events_total = Counter(
    "gpu_xid_events_total",
    "Xid/SXid events read from the kernel log since exporter start",
    ["gpu_index", "pci_bus_id", "xid", "kind"],
)
gpu_xid_reader_up = Gauge(
    "gpu_xid_reader_up", "1 if the kernel log reader is healthy, 0 otherwise"
)
# Timestamp of the newest event of this label set. This is what the alert uses:
# a counter series is *created* by its first event (value 1), and increase() over
# a series that never had a 0 sample is 0 - the first event would never alert.
gpu_xid_last_event_timestamp_seconds = Gauge(
    "gpu_xid_last_event_timestamp_seconds",
    "Unix timestamp of the most recent Xid/SXid event for this label set",
    ["gpu_index", "pci_bus_id", "xid", "kind"],
)
# Cumulative reader problems. Both counters are materialised at 0 on startup so
# increase() sees a real 0 -> 1 transition (an unlabelled counter only appears
# in the exposition once it has been touched).
gpu_xid_reader_overflow_total = Counter(
    "gpu_xid_reader_overflow_total",
    "Times the kernel log ring buffer overflowed while reading; events were lost",
)
gpu_xid_reader_errors_total = Counter(
    "gpu_xid_reader_errors_total",
    "Times the kernel log could not be read",
)

# ---------------------------------------------------------------------------
# Self-check metrics: make exporter failures detectable from the outside.
# ---------------------------------------------------------------------------
gpu_exporter_build_info = Gauge(
    "gpu_exporter_build_info",
    "Exporter build information; the value is always 1",
    ["version"],
)
gpu_count_metric = Gauge(
    "gpu_count", "Number of GPUs currently reported by NVML"
)
gpu_exporter_last_success_timestamp_seconds = Gauge(
    "gpu_exporter_last_success_timestamp_seconds",
    "Unix timestamp of the last successful collection cycle",
)
gpu_exporter_collect_duration_seconds = Gauge(
    "gpu_exporter_collect_duration_seconds",
    "Duration of the last collection cycle in seconds, successful or not",
)
gpu_exporter_collect_errors_total = Counter(
    "gpu_exporter_collect_errors_total",
    "Total number of collection cycles that failed",
)

# Label sets currently published for the process metrics. Guarded by _lock so
# the HTTP thread only ever sees a consistent (old or new) set of series.
_lock = threading.Lock()
_seen = {
    "process_info": set(),
    "process_memory": set(),
    "process_cpu": set(),
    "process_rss": set(),
    "container_memory": set(),
    "container_cpu": set(),
    "container_processes": set(),
    "container_gpus": set(),
}
# gpu_index values that NVML has reported at least once, so we can flag the
# ones that disappear (bus drop / Xid) without deleting their series.
_known_gpu_indexes = set()
# Normalised PCI bus id -> gpu_index, refreshed every cycle. Used to turn a
# kernel-log BDF into a gpu_index; unknown BDFs keep the raw id.
_pci_to_index = {}
# (pid, starttime) -> (cpu_seconds, monotonic_time) of the previous cycle.
_cpu_state = {}
# (gpu_index, reason) -> last absolute violation counter value.
_violation_state = {}

_xid_reader = None

_shutdown = threading.Event()


def log(msg):
    """Write a single line to stderr (systemd captures it into the journal)."""
    print(msg, file=sys.stderr, flush=True)


_warned = set()


def warn_once(key, msg):
    """Log a condition only the first time it is seen.

    Unsupported NVML queries (graphics-process accounting, fan/temperature
    sensors on passively cooled cards, ...) are permanent per GPU and would
    otherwise fill the journal with the same line every collection cycle.
    """
    if key in _warned:
        return
    _warned.add(key)
    log(msg)


_throttled = {}
# Recoverable errors (a GPU that comes and goes) are logged at most this often
# per key, so a fault that lasts for hours stays visible in the journal without
# a line every collection cycle.
THROTTLE_SECONDS = 300


def warn_throttled(key, msg):
    """Log a recoverable error at most once per THROTTLE_SECONDS per key."""
    now = time.monotonic()
    last = _throttled.get(key)
    if last is not None and now - last < THROTTLE_SECONDS:
        return
    _throttled[key] = now
    log(msg)


def pid_to_container(pid: int):
    """Return the LXC container a PID belongs to, or None for anything else.

    Only LXC is resolved (``lxc.payload.<name>`` / ``lxc.monitor.<name>`` in
    the cgroup path). Docker and containerd cgroups carry a container id, not
    a name, so those processes are attributed to ``host`` by the caller.
    """
    try:
        with open("%s/%d/cgroup" % (PROC_ROOT, pid), "r") as f:
            content = f.read()
    except OSError:
        return None
    m = re.search(r"lxc\.(?:payload|monitor)\.([A-Za-z0-9_-]+)", content)
    if m:
        return m.group(1)
    return None


def read_comm(pid: int):
    try:
        with open("%s/%d/comm" % (PROC_ROOT, pid), "r") as f:
            return f.read().strip()
    except OSError:
        return "unknown"


def read_proc_stat(pid: int):
    """Return ``(cpu_seconds, starttime)`` from /proc/<pid>/stat, or None.

    ``starttime`` (field 22, in clock ticks since boot) is what makes the PID
    identity stable: a reused PID has a different starttime, so the CPU
    baseline of the previous process must not be carried over.
    """
    try:
        with open("%s/%d/stat" % (PROC_ROOT, pid), "rb") as f:
            data = f.read()
    except OSError:
        return None
    # Field 2 (comm) is wrapped in parentheses and may itself contain spaces or
    # ')', so split after the *last* ')' and index relative to field 3 (state).
    try:
        fields = data[data.rindex(b")") + 1 :].split()
        utime = int(fields[11])  # field 14
        stime = int(fields[12])  # field 15
        starttime = int(fields[19])  # field 22
    except (ValueError, IndexError):
        return None
    return (utime + stime) / CLOCK_TICKS, starttime


def read_proc_rss(pid: int):
    """Return the resident set size of a PID in bytes, or None."""
    try:
        with open("%s/%d/status" % (PROC_ROOT, pid), "r") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def _decode(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _drop(metric, *labelvalues):
    """Stop publishing a series we can no longer read.

    Leaving the previous value in place would make the dashboard show a stale
    (and therefore misleading) reading forever - a gap is the honest signal.
    """
    try:
        metric.remove(*labelvalues)
    except KeyError:
        pass


def _apply(metric, seen, collected):
    """Set the collected series, remove the ones that vanished, return new set."""
    for labels, value in collected.items():
        metric.labels(*labels).set(value)
    for stale in seen - set(collected):
        try:
            metric.remove(*stale)
        except KeyError:
            pass
    return set(collected)


class _ProcessCycle:
    """Accumulators for one collection cycle's process/container series."""

    def __init__(self):
        self.info = {}
        self.memory = {}
        # (pid, container) -> None: every unique process, across all GPUs.
        self.processes = {}
        self.container_memory = {}
        self.container_gpus = {}
        # pid -> (container, command), resolved once per cycle: a process on
        # eight GPUs must not read /proc eight times.
        self._meta = {}

    def add(self, gpu_index, proc):
        meta = self._meta.get(proc.pid)
        if meta is None:
            meta = (pid_to_container(proc.pid) or "host", read_comm(proc.pid))
            self._meta[proc.pid] = meta
        container, command = meta
        pid = str(proc.pid)
        self.info[(gpu_index, pid, container, command)] = 1
        self.container_gpus.setdefault(container, set()).add(gpu_index)
        # usedGpuMemory is None on some drivers (e.g. WDDM) and for processes
        # whose accounting is not exposed; never publish None as a metric.
        if proc.usedGpuMemory is not None:
            self.memory[(gpu_index, pid, container)] = proc.usedGpuMemory
            self.container_memory[container] = (
                self.container_memory.get(container, 0) + proc.usedGpuMemory
            )
        # A multi-GPU process is one process: register it once so CPU, RSS and
        # the process count are not multiplied by the number of GPUs.
        self.processes[(proc.pid, container)] = None


def _collect_processes(handle, idx, cycle):
    """Collect compute + graphics processes attached to one GPU."""
    procs = []
    for getter_name in (
        "nvmlDeviceGetComputeRunningProcesses",
        "nvmlDeviceGetGraphicsRunningProcesses",
    ):
        getter = getattr(pynvml, getter_name, None)
        if getter is None:
            continue
        try:
            procs.extend(getter(handle))
        except pynvml.NVMLError as e:
            # NotSupported on older drivers / headless GPUs: not fatal, and by
            # definition permanent, so only mention it once per GPU.
            warn_once(
                (idx, getter_name),
                "GPU %s %s unavailable: %s" % (idx, getter_name, e),
            )

    seen_pids = set()
    for proc in procs:
        if proc.pid in seen_pids:
            continue
        seen_pids.add(proc.pid)
        cycle.add(idx, proc)


def _publish_process_metrics(cycle, now):
    """Publish process/container series and drop the ones that vanished.

    ``now`` is a monotonic timestamp taken once per cycle. CPU usage is the
    delta of /proc/<pid>/stat since the previous cycle: the first sample of a
    process only establishes the baseline (nothing is published for it yet).
    """
    cpu_cores = {}
    rss_bytes = {}
    seen_keys = set()
    for pid_number, container in cycle.processes:
        pid = str(pid_number)
        stat = read_proc_stat(pid_number)
        if stat is not None:
            cpu_seconds, starttime = stat
            # (pid, starttime) is the identity: the same PID after a reuse is a
            # different process and must not inherit the previous baseline.
            key = (pid, starttime)
            seen_keys.add(key)
            previous = _cpu_state.get(key)
            _cpu_state[key] = (cpu_seconds, now)
            if previous is not None:
                elapsed = now - previous[1]
                delta = cpu_seconds - previous[0]
                if elapsed > 0 and delta >= 0:
                    cpu_cores[(pid, container)] = delta / elapsed
        rss = read_proc_rss(pid_number)
        if rss is not None:
            rss_bytes[(pid, container)] = rss

    # Forget baselines of processes that are no longer GPU users, so a long
    # running node does not accumulate one entry per PID ever seen.
    for key in [k for k in _cpu_state if k not in seen_keys]:
        del _cpu_state[key]

    container_cpu = {}
    for (_pid, container), cores in cpu_cores.items():
        container_cpu[container] = container_cpu.get(container, 0) + cores
    container_processes = {}
    for _pid, container in cycle.processes:
        container_processes[container] = container_processes.get(container, 0) + 1
    container_gpus = {c: len(gpus) for c, gpus in cycle.container_gpus.items()}
    container_memory = {(c,): v for c, v in cycle.container_memory.items()}
    container_cpu = {(c,): v for c, v in container_cpu.items()}
    container_processes = {(c,): v for c, v in container_processes.items()}
    container_gpus = {(c,): v for c, v in container_gpus.items()}

    with _lock:
        _seen["process_info"] = _apply(
            gpu_process_info, _seen["process_info"], cycle.info
        )
        _seen["process_memory"] = _apply(
            gpu_process_memory_bytes, _seen["process_memory"], cycle.memory
        )
        _seen["process_cpu"] = _apply(
            gpu_process_cpu_cores, _seen["process_cpu"], cpu_cores
        )
        _seen["process_rss"] = _apply(
            gpu_process_rss_bytes, _seen["process_rss"], rss_bytes
        )
        _seen["container_memory"] = _apply(
            gpu_container_memory_bytes, _seen["container_memory"], container_memory
        )
        _seen["container_cpu"] = _apply(
            gpu_container_cpu_cores, _seen["container_cpu"], container_cpu
        )
        _seen["container_processes"] = _apply(
            gpu_container_processes,
            _seen["container_processes"],
            container_processes,
        )
        _seen["container_gpus"] = _apply(
            gpu_container_gpus, _seen["container_gpus"], container_gpus
        )


# NVML throttling reasons we publish. ``sync_boost`` is not a thermal issue and
# ``power``/``board_limit`` are normal under load, so consumers must not treat
# them as one and the same.
_VIOLATION_REASONS = (
    ("thermal", "NVML_PERF_POLICY_THERMAL"),
    ("power", "NVML_PERF_POLICY_POWER"),
    ("sync_boost", "NVML_PERF_POLICY_SYNC_BOOST"),
    ("board_limit", "NVML_PERF_POLICY_BOARD_LIMIT"),
)


def _collect_violation_seconds(handle, idx):
    """Publish cumulative throttling time per reason from GetViolationStatus.

    NVML reports nanoseconds; the driver counters are cumulative, so they are
    turned into counter increments here (a decrease means the driver counter
    restarted, which is treated as a reset and re-baselined).
    """
    getter = getattr(pynvml, "nvmlDeviceGetViolationStatus", None)
    if getter is None:
        return
    for reason, const_name in _VIOLATION_REASONS:
        policy = getattr(pynvml, const_name, None)
        if policy is None:
            continue
        try:
            seconds = getter(handle, policy).violationTime / 1e9
        except pynvml.NVMLError as e:
            _drop(gpu_violation_seconds_total, idx, reason)
            warn_once(
                ("violation", idx, reason),
                "GPU %s violation status (%s) unavailable: %s" % (idx, reason, e),
            )
            continue
        key = (idx, reason)
        previous = _violation_state.get(key)
        _violation_state[key] = seconds
        metric = gpu_violation_seconds_total.labels(gpu_index=idx, reason=reason)
        if previous is None or seconds < previous:
            # First sighting, or the driver counter went backwards (module
            # reload / GPU reset): count what it has now and start over.
            metric.inc(max(seconds, 0.0))
        else:
            metric.inc(seconds - previous)


_BDF_RE = re.compile(
    r"^(?:([0-9a-fA-F]{1,8}):)?([0-9a-fA-F]{2}):([0-9a-fA-F]{2})(?:\.([0-7]))?$"
)
# "NVRM: Xid (PCI:0000:3b:00.0): 79, pid=..." and the SXid variant.
_XID_RE = re.compile(r"\b(S?Xid)\s*\(PCI:([0-9A-Fa-f:.]+)\)\s*:\s*(\d+)")
_KMSG_HEADER_RE = re.compile(r"^\d+,\d+,\d+,[^;]*;")


def normalize_pci_bus_id(value):
    """Normalise a PCI address to ``dddd:bb:dd.f`` (lower case).

    NVML reports an 8-digit domain ("00000000:3B:00.0"), the kernel log a
    4-digit one ("0000:3b:00.0") and some messages omit the function number;
    all three must map to the same GPU.
    """
    if not value:
        return None
    match = _BDF_RE.match(str(value).strip().lower())
    if match is None:
        return None
    domain, bus, device, function = match.groups()
    return "%s:%s:%s.%s" % (
        (domain or "0000").zfill(4)[-4:],
        bus,
        device,
        function or "0",
    )


def parse_xid_record(record):
    """Return ``(pci_bus_id, xid, kind)`` for one kernel log record, or None.

    Reading is positional, not content based: the same Xid text appearing twice
    is two events, which is why nothing is de-duplicated here.
    """
    header = _KMSG_HEADER_RE.match(record)
    message = record[header.end() :] if header else record
    match = _XID_RE.search(message)
    if match is None:
        return None
    pci_bus_id = normalize_pci_bus_id(match.group(2))
    if pci_bus_id is None:
        return None
    kind = "sxid" if match.group(1).lower().startswith("s") else "xid"
    return pci_bus_id, match.group(3), kind


class KmsgXidReader:
    """Incremental, non-blocking reader for Xid/SXid records in /dev/kmsg.

    Only new records are read: on open the reader seeks to the end of the ring
    buffer, so an exporter restart never replays (and re-counts) history.
    Nothing else is promised - messages emitted while the exporter was down, or
    overwritten before we read them, are lost, and ``gpu_xid_reader_up`` says so
    when that happened.
    """

    # Each poll does a bounded amount of work so a flood cannot stall the
    # collection loop.
    MAX_READS_PER_POLL = 64
    READ_SIZE = 65536
    MAX_LINE_CHARS = 8192

    def __init__(self, path):
        self.path = path
        self._fd = None
        self._buffer = ""
        self._up = None
        self._overflow_total = 0

    def _set_up(self, up, reason=""):
        if up == self._up:
            return
        self._up = up
        gpu_xid_reader_up.set(1 if up else 0)
        if up:
            log("kernel log reader on %s is healthy" % self.path)
        else:
            log("kernel log reader on %s is down: %s" % (self.path, reason))

    def _close(self):
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None

    def _ensure_open(self):
        if self._fd is not None:
            return self._fd
        fd = os.open(self.path, os.O_RDONLY | os.O_NONBLOCK)

        try:
            # Skip the backlog: a restart must not replay history. Pipes (used
            # by the tests) have no backlog, so ESPIPE is not a failure.
            os.lseek(fd, 0, os.SEEK_END)
        except OSError as e:
            if e.errno != errno.ESPIPE:
                os.close(fd)
                raise
        self._fd = fd
        self._buffer = ""
        return fd

    def _feed(self, chunk, events):
        self._buffer += chunk
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            event = parse_xid_record(line)
            if event is not None:
                events.append(event)
        if len(self._buffer) > self.MAX_LINE_CHARS:
            # A record that never terminates (or a non-line-oriented file).
            self._buffer = ""

    def poll(self):
        """Drain new records and return the ``(pci_bus_id, xid, kind)`` list."""
        events = []
        try:
            fd = self._ensure_open()
        except OSError as e:
            gpu_xid_reader_errors_total.inc()
            self._set_up(False, str(e))
            return events

        error = None
        overflow = 0
        for _ in range(self.MAX_READS_PER_POLL):
            try:
                chunk = os.read(fd, self.READ_SIZE)
            except OSError as e:
                if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    break  # nothing new: the healthy steady state
                if e.errno == errno.EPIPE:
                    # Ring buffer wrapped: records were lost before we got to
                    # them. Keep reading, but say so.
                    overflow += 1
                    continue
                error = e
                break
            if not chunk:
                break  # EOF (regular file); /dev/kmsg raises EAGAIN instead
            self._feed(chunk.decode("utf-8", "replace"), events)

        if error is not None:
            self._close()
            gpu_xid_reader_errors_total.inc()
            self._set_up(False, "read failed: %s" % error)
        elif overflow:
            # The counter is what the alert uses: reader_up alone recovers on the
            # next successful read, long before a 5m `for` could fire.
            gpu_xid_reader_overflow_total.inc(overflow)
            self._overflow_total += overflow
            # Log the first overflow and then rarely enough to not flood the
            # journal if the ring buffer keeps wrapping.
            if self._overflow_total == overflow or self._overflow_total % 100 < overflow:
                log(
                    "kernel log overflowed (%d time(s) so far); some Xid events "
                    "were lost before they could be read" % self._overflow_total
                )
            self._set_up(False, "ring buffer overflow, events lost")
        else:
            self._set_up(True)
        return events


def poll_xid():
    """Drain the kernel log and publish any Xid/SXid events.

    Isolated from the NVML cycle in both directions: a broken GPU stack must
    not stop Xid reporting, and a broken /dev/kmsg must not fail a GPU cycle.
    """
    if _xid_reader is None:
        return
    for pci_bus_id, xid, kind in _xid_reader.poll():
        gpu_index = _pci_to_index.get(pci_bus_id, "unknown")
        labels = dict(
            gpu_index=gpu_index, pci_bus_id=pci_bus_id, xid=xid, kind=kind
        )
        gpu_xid_events_total.labels(**labels).inc()
        gpu_xid_last_event_timestamp_seconds.labels(**labels).set(time.time())
        log(
            "Xid event: %s %s on PCI %s (gpu_index=%s)"
            % (kind, xid, pci_bus_id, gpu_index)
        )


# Everything published per GPU that would otherwise freeze at its last value
# when the GPU disappears; gpu_info and gpu_up are deliberately not in here.
_PER_GPU_GAUGES = (
    gpu_utilization_percent,
    gpu_memory_utilization_percent,
    gpu_memory_used_bytes,
    gpu_memory_free_bytes,
    gpu_memory_total_bytes,
    gpu_temperature_celsius,
    gpu_power_draw_watts,
    gpu_power_limit_watts,
    gpu_fan_speed_percent,
    gpu_clock_sm_mhz,
    gpu_clock_memory_mhz,
    gpu_performance_state,
)


def _forget_gpu(idx):
    """Drop every dynamic series of a GPU that vanished from NVML."""
    for metric in _PER_GPU_GAUGES:
        _drop(metric, idx)
    for _reason, _const in _VIOLATION_REASONS:
        _drop(gpu_violation_seconds_total, idx, _reason)
        # When the GPU returns its violation counter is a new series again, so
        # the first sighting must publish the cumulative value, not a delta.
        _violation_state.pop((idx, _reason), None)


def collect_metrics():
    """Run one NVML collection cycle. Returns True when it completed."""
    try:
        count = pynvml.nvmlDeviceGetCount()
    except pynvml.NVMLError as e:
        warn_throttled("count", "nvmlDeviceGetCount failed: %s" % e)
        return False

    gpu_count_metric.set(count)

    cycle = _ProcessCycle()
    present = set()
    get_pci_info = getattr(pynvml, "nvmlDeviceGetPciInfo", None)

    for i in range(count):
        idx = str(i)
        try:
            handle = pynvml.nvmlDeviceGetHandleByIndex(i)
        except pynvml.NVMLError as e:
            if not isinstance(e, pynvml.NVMLError_NotSupported):
                warn_throttled(
                    ("handle", i),
                    "nvmlDeviceGetHandleByIndex(%d) failed: %s" % (i, e),
                )
            else:
                warn_once(
                    ("handle", i), "GPU %d handle unavailable: %s" % (i, e)
                )
            continue

        try:
            name = _decode(pynvml.nvmlDeviceGetName(handle))
            uuid = _decode(pynvml.nvmlDeviceGetUUID(handle))
            mem = pynvml.nvmlDeviceGetMemoryInfo(handle)
            util = pynvml.nvmlDeviceGetUtilizationRates(handle)
        except pynvml.NVMLError as e:
            warn_throttled(("basic", i), "GPU %d basic metrics failed: %s" % (i, e))
            continue

        present.add(idx)
        _known_gpu_indexes.add(idx)

        gpu_up.labels(gpu_index=idx).set(1)
        gpu_info.labels(
            gpu_index=idx,
            uuid=uuid,
            name=name,
            memory_total=str(mem.total),
        ).set(1)
        gpu_utilization_percent.labels(gpu_index=idx).set(util.gpu)
        gpu_memory_utilization_percent.labels(gpu_index=idx).set(util.memory)
        gpu_memory_used_bytes.labels(gpu_index=idx).set(mem.used)
        gpu_memory_free_bytes.labels(gpu_index=idx).set(mem.free)
        gpu_memory_total_bytes.labels(gpu_index=idx).set(mem.total)

        # PCI bus id: needed to attribute kernel-log Xids to a gpu_index.
        if get_pci_info is not None:
            try:
                bus_id = normalize_pci_bus_id(_decode(get_pci_info(handle).busId))
                if bus_id:
                    _pci_to_index[bus_id] = idx
            except (pynvml.NVMLError, AttributeError) as e:
                warn_once(("pci", i), "GPU %d PCI info unavailable: %s" % (i, e))

        # Optional metrics: unsupported on some GPUs/drivers, and one of them
        # must not take the whole GPU's metrics down with it.
        try:
            gpu_temperature_celsius.labels(gpu_index=idx).set(
                pynvml.nvmlDeviceGetTemperature(handle, pynvml.NVML_TEMPERATURE_GPU)
            )
        except pynvml.NVMLError as e:
            _drop(gpu_temperature_celsius, idx)
            warn_once(
                ("temperature", idx),
                "GPU %d temperature unavailable: %s" % (i, e),
            )

        try:
            gpu_power_draw_watts.labels(gpu_index=idx).set(
                pynvml.nvmlDeviceGetPowerUsage(handle) / 1000.0
            )
        except pynvml.NVMLError as e:
            _drop(gpu_power_draw_watts, idx)
            warn_once(("power", idx), "GPU %d power unavailable: %s" % (i, e))

        try:
            gpu_power_limit_watts.labels(gpu_index=idx).set(
                pynvml.nvmlDeviceGetPowerManagementLimit(handle) / 1000.0
            )
        except (pynvml.NVMLError, AttributeError) as e:
            # AttributeError: an older nvidia-ml-py without this binding. Do not
            # let that break the whole cycle - drop the series like an
            # unsupported API would.
            _drop(gpu_power_limit_watts, idx)
            warn_once(
                ("power_limit", idx),
                "GPU %d power limit unavailable: %s" % (i, e),
            )

        try:
            gpu_fan_speed_percent.labels(gpu_index=idx).set(
                pynvml.nvmlDeviceGetFanSpeed(handle)
            )
        except pynvml.NVMLError:
            # Passive cooling has no fan; publishing nothing is correct.
            _drop(gpu_fan_speed_percent, idx)

        try:
            gpu_clock_sm_mhz.labels(gpu_index=idx).set(
                pynvml.nvmlDeviceGetClockInfo(handle, pynvml.NVML_CLOCK_SM)
            )
        except pynvml.NVMLError:
            _drop(gpu_clock_sm_mhz, idx)

        try:
            gpu_clock_memory_mhz.labels(gpu_index=idx).set(
                pynvml.nvmlDeviceGetClockInfo(handle, pynvml.NVML_CLOCK_MEM)
            )
        except pynvml.NVMLError:
            _drop(gpu_clock_memory_mhz, idx)

        try:
            gpu_performance_state.labels(gpu_index=idx).set(
                pynvml.nvmlDeviceGetPerformanceState(handle)
            )
        except (pynvml.NVMLError, AttributeError) as e:
            # Unsupported on some virtualised/older setups.
            _drop(gpu_performance_state, idx)
            warn_once(
                ("perf_state", idx),
                "GPU %d performance state unavailable: %s" % (i, e),
            )

        _collect_violation_seconds(handle, idx)
        _collect_processes(handle, idx, cycle)

    # A GPU NVML no longer sees keeps gpu_up (now 0) and gpu_info and loses
    # everything else, so no dashboard shows a frozen last reading.
    for idx in _known_gpu_indexes - present:
        gpu_up.labels(gpu_index=idx).set(0)
        _forget_gpu(idx)

    _publish_process_metrics(cycle, time.monotonic())
    return True


# Monotonic time at which the last collection cycle finished, whatever its
# outcome. The watchdog thread only vouches for the process while this is fresh.
_last_cycle_finished = time.monotonic()


def collect_once():
    """One full cycle: NVML plus the kernel-log reader, with isolated failures."""
    global _last_cycle_finished
    started = time.monotonic()
    ok = False
    try:
        ok = collect_metrics()
    except Exception as e:  # noqa: BLE001 - keep the exporter alive
        warn_throttled("collect", "collect_metrics failed: %s" % e)
    finally:
        try:
            poll_xid()
        except Exception as e:  # noqa: BLE001 - Xid must not break collection
            warn_throttled("xid", "xid reader failed: %s" % e)
            gpu_xid_reader_up.set(0)
        # Updated for failed cycles too, and *after* the Xid read so the gauge
        # covers the whole cycle. A cycle that never finishes cannot update it,
        # which is what the "last success" metric and the watchdog are for.
        gpu_exporter_collect_duration_seconds.set(time.monotonic() - started)
        _last_cycle_finished = time.monotonic()

    if ok:
        gpu_exporter_last_success_timestamp_seconds.set(time.time())
    else:
        gpu_exporter_collect_errors_total.inc()
    return ok


def _sd_notify(state):
    """Send one notification to systemd (READY=1 / WATCHDOG=1).

    A no-op without NOTIFY_SOCKET, i.e. whenever the exporter is started by
    hand or under a unit that is not Type=notify.
    """
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    try:
        if address.startswith("@"):
            address = "\0" + address[1:]  # abstract namespace socket
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect(address)
            sock.sendall(state.encode("ascii"))
    except OSError as e:
        warn_once(("sd_notify", state), "cannot reach systemd (%s): %s" % (state, e))


def _start_watchdog():
    """Ping systemd's watchdog while - and only while - collection finishes.

    The ping thread keeps running when the main thread is stuck inside an NVML
    call, but it stops vouching for the process once cycles stop completing, so
    systemd (WatchdogSec in the unit) kills and restarts a wedged exporter.
    """
    try:
        microseconds = int(os.environ.get("WATCHDOG_USEC") or 0)
    except ValueError:
        microseconds = 0
    if microseconds <= 0:
        return
    period = max(1.0, microseconds / 2e6)

    def ping():
        while not _shutdown.wait(period):
            if time.monotonic() - _last_cycle_finished < 2 * period:
                _sd_notify("WATCHDOG=1")

    threading.Thread(target=ping, name="watchdog", daemon=True).start()
    log("systemd watchdog enabled: ping every %.0fs" % period)


def init_nvml(attempts=5, delay=6.0):
    """Initialise NVML, retrying briefly (driver may still be loading)."""
    for attempt in range(1, attempts + 1):
        try:
            pynvml.nvmlInit()
            return True
        except pynvml.NVMLError as e:
            log("nvmlInit failed (attempt %d/%d): %s" % (attempt, attempts, e))
            if attempt < attempts:
                _shutdown.wait(delay)
    return False


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="GPU Prometheus Exporter")
    parser.add_argument(
        "--port", type=int, default=PORT, help="HTTP port to expose metrics on"
    )
    parser.add_argument(
        "--addr", default="0.0.0.0", help="address to bind the HTTP server to"
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=INTERVAL,
        help="seconds between collection cycles (default: %d)" % INTERVAL,
    )
    parser.add_argument(
        "--xid-kmsg",
        default=KMSG_PATH,
        help="kernel log device to read Xid/SXid events from (default: %s)"
        % KMSG_PATH,
    )
    return parser.parse_args(argv)


def main(argv=None):
    global _xid_reader

    args = parse_args(argv)

    def _handle_signal(signum, _frame):
        log("received signal %d, shutting down" % signum)
        _shutdown.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    if not init_nvml():
        log("cannot initialise NVML, exiting so systemd can restart us")
        return 1

    gpu_exporter_build_info.labels(version=EXPORTER_VERSION).set(1)
    # Publish the reader counters at 0 from the start: an unlabelled counter that
    # has never been touched does not appear in /metrics, so increase() over its
    # first real increment would have nothing to compare against.
    gpu_xid_reader_overflow_total.inc(0)
    gpu_xid_reader_errors_total.inc(0)
    _xid_reader = KmsgXidReader(args.xid_kmsg)

    # Collect before serving: if the first cycle never finishes, the port never
    # opens and Prometheus reports the target down instead of an empty scrape.
    collect_once()
    start_http_server(args.port, addr=args.addr)
    log(
        "GPU exporter %s listening on %s:%d (collect interval %ds, xid source %s)"
        % (EXPORTER_VERSION, args.addr, args.port, args.interval, args.xid_kmsg)
    )
    _sd_notify("READY=1")
    _start_watchdog()

    while not _shutdown.wait(args.interval):
        collect_once()

    try:
        pynvml.nvmlShutdown()
    except pynvml.NVMLError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
