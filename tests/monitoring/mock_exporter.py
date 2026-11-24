#!/usr/bin/env python3
"""A controllable fake exporter for the Prometheus/Grafana tests.

Serves a fixed set of ``gpu_*`` or ``node_*`` metrics whose values come from a
JSON scenario file that is re-read on every request, so a test can flip a node
into "one card gone / stale / thermal throttling" state between scrapes.

Usage: mock_exporter.py gpu|node
Environment: SCENARIO_FILE, PORT
"""

import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODE = sys.argv[1] if len(sys.argv) > 1 else "gpu"
SCENARIO = os.environ.get("SCENARIO_FILE", "/data/scenario.json")
PORT = int(os.environ.get("PORT", "9100"))
STARTED = time.time()

CARD_MEM_TOTAL = 25757220864  # ~24 GiB


def load():
    try:
        with open(SCENARIO) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def default_gpus(count=8):
    cards = []
    for index in range(count):
        cards.append(
            {
                "index": index,
                "name": "RTX 4090" if index < 6 else "RTX A6000",
                "up": 1,
                "util": 80,
                "mem_used": 8000000000,
                "thermal": 0.0,
                "temp": 62,
                "power": 300,
                "limit": 450,
                "pstate": 0,
            }
        )
    return cards


def gpu_metrics(scenario):
    cards = scenario.get("gpus")
    if cards is None:
        cards = default_gpus(scenario.get("gpu_count", 8))
    now = time.time()
    uptime = now - STARTED
    out = []

    def add(name, help_text, kind, samples):
        out.append("# HELP %s %s" % (name, help_text))
        out.append("# TYPE %s %s" % (name, kind))
        for labels, value in samples:
            if labels:
                out.append("%s{%s} %s" % (name, labels, value))
            else:
                out.append("%s %s" % (name, value))

    add("gpu_info", "GPU static information", "gauge",
        [('gpu_index="%d",uuid="GPU-%04d",name="%s",memory_total="%d"'
          % (c["index"], c["index"], c["name"], CARD_MEM_TOTAL), 1) for c in cards])
    # gpu_up is published for every card the exporter has ever seen, including
    # the ones NVML no longer reports.
    add("gpu_up", "GPU visible", "gauge",
        [('gpu_index="%d"' % c["index"], 1 if c.get("up", 1) else 0) for c in cards])
    for metric, key, kind in (
        ("gpu_utilization_percent", "util", "gauge"),
        ("gpu_memory_utilization_percent", "mem_util", "gauge"),
        ("gpu_temperature_celsius", "temp", "gauge"),
        ("gpu_power_draw_watts", "power", "gauge"),
        ("gpu_power_limit_watts", "limit", "gauge"),
        ("gpu_fan_speed_percent", "fan", "gauge"),
        ("gpu_clock_sm_mhz", "sm_clock", "gauge"),
        ("gpu_clock_memory_mhz", "mem_clock", "gauge"),
        ("gpu_performance_state", "pstate", "gauge"),
    ):
        samples = []
        for c in cards:
            value = c.get(key)
            if value is None:
                continue
            samples.append(('gpu_index="%d"' % c["index"], value))
        add(metric, metric, kind, samples)

    add("gpu_memory_used_bytes", "GPU memory used", "gauge",
        [('gpu_index="%d"' % c["index"], c.get("mem_used", 8000000000)) for c in cards])
    add("gpu_memory_free_bytes", "GPU memory free", "gauge",
        [('gpu_index="%d"' % c["index"], CARD_MEM_TOTAL - c.get("mem_used", 8000000000))
         for c in cards])
    add("gpu_memory_total_bytes", "GPU memory total", "gauge",
        [('gpu_index="%d"' % c["index"], CARD_MEM_TOTAL) for c in cards])

    # Cumulative throttling time. The value only grows while the scenario says
    # so; a test that needs "60s+ within 10m" raises `thermal` by hand.
    violation = []
    for c in cards:
        violation.append(
            ('gpu_index="%d",reason="thermal"' % c["index"], c.get("thermal", 0.0))
        )
        for reason in ("power", "sync_boost", "board_limit"):
            violation.append(
                ('gpu_index="%d",reason="%s"' % (c["index"], reason), 0.0)
            )
    add("gpu_violation_seconds_total", "Throttling seconds", "counter", violation)

    # Processes: one container per card, plus one process using two cards.
    info, memory, cpu, rss = [], [], [], []
    container_memory, container_cpu, container_procs, container_gpus = {}, {}, {}, {}
    for c in cards:
        index = c["index"]
        container = "alice" if index % 2 == 0 else "bob"
        pid = 4000 + index
        used = c.get("proc_mem", 2147483648)
        info.append(
            'gpu_index="%d",pid="%d",container="%s",command="python"' % (index, pid, container)
        )
        memory.append('gpu_index="%d",pid="%d",container="%s"' % (index, pid, container))
        cpu.append('pid="%d",container="%s"' % (pid, container))
        rss.append('pid="%d",container="%s"' % (pid, container))
        container_memory[container] = container_memory.get(container, 0) + used
        container_cpu[container] = container_cpu.get(container, 0) + 0.5
        container_procs[container] = container_procs.get(container, 0) + 1
        container_gpus.setdefault(container, set()).add(index)
    # one process on two GPUs, counted once for CPU/RSS/processes
    info.append('gpu_index="0",pid="5555",container="carol",command="trainer"')
    memory.append('gpu_index="0",pid="5555",container="carol"')
    info.append('gpu_index="1",pid="5555",container="carol",command="trainer"')
    memory.append('gpu_index="1",pid="5555",container="carol"')
    cpu.append('pid="5555",container="carol"')
    rss.append('pid="5555",container="carol"')
    container_memory["carol"] = 4000000000
    container_cpu["carol"] = 1.5
    container_procs["carol"] = 1
    container_gpus["carol"] = {0, 1}

    add("gpu_process_info", "GPU process metadata", "gauge",
        [(l, 1) for l in info])
    add("gpu_process_memory_bytes", "GPU memory per process", "gauge",
        [(l, 2147483648) for l in memory])
    add("gpu_process_cpu_cores", "CPU cores per process", "gauge",
        [(l, 0.5) for l in cpu])
    add("gpu_process_rss_bytes", "RSS per process", "gauge",
        [(l, 1073741824) for l in rss])
    add("gpu_container_memory_bytes", "GPU memory per container", "gauge",
        [('container="%s"' % k, v) for k, v in sorted(container_memory.items())])
    add("gpu_container_cpu_cores", "CPU cores per container", "gauge",
        [('container="%s"' % k, v) for k, v in sorted(container_cpu.items())])
    add("gpu_container_processes", "Processes per container", "gauge",
        [('container="%s"' % k, v) for k, v in sorted(container_procs.items())])
    add("gpu_container_gpus", "GPUs per container", "gauge",
        [('container="%s"' % k, len(v)) for k, v in sorted(container_gpus.items())])

    add("gpu_count", "GPUs reported by NVML", "gauge",
        [("", scenario.get("gpu_count", len(cards)))])
    add("gpu_exporter_build_info", "Exporter build info", "gauge",
        [('version="mock"', 1)])
    add("gpu_exporter_collect_duration_seconds", "Collect duration", "gauge",
        [("", scenario.get("collect_duration", 0.02))])
    add("gpu_exporter_last_success_timestamp_seconds", "Last success", "gauge",
        [("", now - scenario.get("last_success_age", 3))])
    add("gpu_exporter_collect_errors_total", "Collect errors", "counter",
        [("", uptime / 60.0)])
    xid = scenario.get("xid", {})
    add("gpu_xid_reader_up", "Xid reader", "gauge",
        [("", xid.get("reader_up", 1))])
    # The real exporter creates these series on the first event (value 1) and
    # always publishes the event timestamp; both are mirrored here.
    labels = 'gpu_index="0",kind="xid",pci_bus_id="0000:3b:00.0",xid="79"'
    add("gpu_xid_events_total", "Xid events", "counter",
        [(labels, xid.get("events", 0))])
    add("gpu_xid_last_event_timestamp_seconds", "Last Xid event", "gauge",
        [(labels, xid.get("last_event_ts", now - 3600))])
    add("gpu_xid_reader_overflow_total", "Kernel log overflows", "counter",
        [("", xid.get("overflow", 0))])
    add("gpu_xid_reader_errors_total", "Kernel log read errors", "counter",
        [("", xid.get("errors", 0))])
    return "\n".join(out) + "\n"


def node_metrics(scenario):
    node = scenario.get("node", {})
    uptime = time.time() - STARTED
    mem_total = node.get("mem_total", 128000000000)
    mem_available = node.get("mem_available", 90000000000)
    fs_size = node.get("fs_size", 500000000000)
    fs_avail = node.get("fs_avail", 300000000000)
    out = []

    def add(name, help_text, kind, samples):
        out.append("# HELP %s %s" % (name, help_text))
        out.append("# TYPE %s %s" % (name, kind))
        for labels, value in samples:
            if labels:
                out.append("%s{%s} %s" % (name, labels, value))
            else:
                out.append("%s %s" % (name, value))

    idle = [('cpu="%d",mode="idle"' % c, uptime * 8) for c in range(8)]
    user = [('cpu="%d",mode="user"' % c, uptime * 2) for c in range(8)]
    system = [('cpu="%d",mode="system"' % c, uptime * 0.5) for c in range(8)]
    add("node_cpu_seconds_total", "CPU seconds by mode", "counter", idle + user + system)
    add("node_memory_MemTotal_bytes", "Memory total", "gauge", [("", mem_total)])
    add("node_memory_MemAvailable_bytes", "Memory available", "gauge", [("", mem_available)])
    add("node_memory_MemFree_bytes", "Memory free", "gauge", [("", mem_available / 2)])
    add("node_load1", "Load 1m", "gauge", [("", node.get("load1", 3.5))])
    add("node_load5", "Load 5m", "gauge", [("", node.get("load5", 3.1))])
    add("node_load15", "Load 15m", "gauge", [("", node.get("load15", 2.9))])

    mounts = [("/", fs_size, fs_avail, "ext4", "/dev/sda1")]
    mounts.append(("/data", 4000000000000, 3000000000000, "xfs", "/dev/sdb1"))
    add("node_filesystem_size_bytes", "Filesystem size", "gauge",
        [('device="%s",fstype="%s",mountpoint="%s"' % (dev, fstype, mp), size)
         for mp, size, _a, fstype, dev in mounts])
    add("node_filesystem_avail_bytes", "Filesystem available", "gauge",
        [('device="%s",fstype="%s",mountpoint="%s"' % (dev, fstype, mp), avail)
         for mp, _s, avail, fstype, dev in mounts])

    add("node_disk_reads_completed_total", "Reads completed", "counter",
        [('device="sda"', uptime * 100), ('device="sdb"', uptime * 20)])
    add("node_disk_writes_completed_total", "Writes completed", "counter",
        [('device="sda"', uptime * 50), ('device="sdb"', uptime * 10)])
    add("node_disk_read_bytes_total", "Bytes read", "counter",
        [('device="sda"', uptime * 100 * 4096), ('device="sdb"', uptime * 20 * 4096)])
    add("node_disk_written_bytes_total", "Bytes written", "counter",
        [('device="sda"', uptime * 50 * 4096), ('device="sdb"', uptime * 10 * 4096)])
    add("node_disk_io_time_seconds_total", "IO time", "counter",
        [('device="sda"', uptime * 0.2), ('device="sdb"', uptime * 0.05)])
    add("node_disk_read_time_seconds_total", "Read time", "counter",
        [('device="sda"', uptime * 0.1), ('device="sdb"', uptime * 0.02)])
    add("node_disk_write_time_seconds_total", "Write time", "counter",
        [('device="sda"', uptime * 0.1), ('device="sdb"', uptime * 0.02)])

    add("node_network_receive_bytes_total", "RX bytes", "counter",
        [('device="eth0"', uptime * 1000000)])
    add("node_network_transmit_bytes_total", "TX bytes", "counter",
        [('device="eth0"', uptime * 500000)])
    add("node_network_receive_errs_total", "RX errors", "counter",
        [('device="eth0"', int(uptime / 10))])
    add("node_network_receive_drop_total", "RX drops", "counter",
        [('device="eth0"', int(uptime / 10))])
    add("node_network_transmit_errs_total", "TX errors", "counter",
        [('device="eth0"', int(uptime / 20))])
    add("node_network_transmit_drop_total", "TX drops", "counter",
        [('device="eth0"', int(uptime / 20))])
    add("node_exporter_build_info", "Build info", "gauge",
        [('version="mock"', 1)])
    return "\n".join(out) + "\n"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/metrics":
            self.send_response(404)
            self.end_headers()
            return
        scenario = load()
        body = gpu_metrics(scenario) if MODE == "gpu" else node_metrics(scenario)
        payload = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


ThreadingHTTPServer.allow_reuse_address = True
ThreadingHTTPServer(("", PORT), Handler).serve_forever()
