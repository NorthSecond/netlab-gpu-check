#!/usr/bin/env python3
"""In-process tests for exporter internals that need precise state control.

The HTTP-level behaviour is covered by verify.sh; these cases drive the
process/container bookkeeping directly because the interesting transitions
(first sample, PID reuse, container move, process exit) cannot be scripted
through NVML alone, and must not depend on the real /proc of the machine
running the tests.

Usage: unit_test.py <client-dir> <proc-fixture-dir> <work-dir>
"""

import json
import os
import sys

PASS = 0
FAIL = 0


def ok(name):
    global PASS
    PASS += 1
    print("  PASS  %s" % name)


def bad(name, detail):
    global FAIL
    FAIL += 1
    print("  FAIL  %s  (%s)" % (name, detail))


def check(name, actual, expected):
    if actual == expected:
        ok(name)
    else:
        bad(name, "want [%s] got [%s]" % (expected, actual))


def check_true(name, condition, detail=""):
    if condition:
        ok(name)
    else:
        bad(name, detail or "condition is false")


CLIENT_DIR, PROC_ROOT, WORK_DIR = sys.argv[1:4]
os.environ["GPU_EXPORTER_PROC_ROOT"] = PROC_ROOT
os.environ.setdefault("MOCK_NVML_SCENARIO", os.path.join(WORK_DIR, "scenario.json"))
sys.path.insert(0, CLIENT_DIR)

import exporter  # noqa: E402  (must come after the env vars above)
from prometheus_client import generate_latest  # noqa: E402


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def write_proc(pid, container, comm, utime, stime, starttime, rss_kb):
    root = os.path.join(PROC_ROOT, str(pid))
    os.makedirs(root, exist_ok=True)
    with open(os.path.join(root, "comm"), "w") as f:
        f.write(comm + "\n")
    cgroup = (
        "0::/system.slice/other.service\n"
        if container is None
        else "0::/lxc.payload.%s/init.scope\n" % container
    )
    with open(os.path.join(root, "cgroup"), "w") as f:
        f.write(cgroup)
    # Fields 3..24 of /proc/<pid>/stat; utime=14, stime=15, starttime=22.
    fields = "S 1 %s %s 0 -1 4194560 1000 0 0 0 %s %s 0 0 20 0 8 0 %s 1000000 500"
    with open(os.path.join(root, "stat"), "w") as f:
        f.write(
            "%s (%s) %s\n"
            % (pid, comm, fields % (pid, pid, utime, stime, starttime))
        )
    with open(os.path.join(root, "status"), "w") as f:
        f.write("Name:\t%s\nVmRSS:\t%d kB\n" % (comm, rss_kb))


def drop_proc(pid):
    root = os.path.join(PROC_ROOT, str(pid))
    for name in os.listdir(root):
        os.remove(os.path.join(root, name))
    os.rmdir(root)


class FakeProc:
    def __init__(self, pid, mem):
        self.pid = pid
        self.usedGpuMemory = mem


def cycle(*gpus):
    """cycle(("0", [(pid, bytes), ...]), ("1", [...]))"""
    acc = exporter._ProcessCycle()
    for gpu_index, procs in gpus:
        for pid, mem in procs:
            acc.add(str(gpu_index), FakeProc(pid, mem))
    return acc


def publish(acc, now):
    exporter._publish_process_metrics(acc, now)
    text = generate_latest().decode()
    parsed = []
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        head, _, value = line.rpartition(" ")
        name, _, raw = head.partition("{")
        labels = {}
        for pair in raw.rstrip("}").split(","):
            if "=" in pair:
                key, _, val = pair.partition("=")
                labels[key] = val.strip('"')
        try:
            parsed.append((name, labels, float(value)))
        except ValueError:
            continue
    return parsed


def find(samples, name, **labels):
    for sname, slabels, value in samples:
        if sname != name:
            continue
        if all(slabels.get(k) == v for k, v in labels.items()):
            return value
    return None


def count(samples, name, **labels):
    return len(
        [
            1
            for sname, slabels, _v in samples
            if sname == name and all(slabels.get(k) == v for k, v in labels.items())
        ]
    )


TICKS = exporter.CLOCK_TICKS


# --------------------------------------------------------------------------- #
# 1. first sample only establishes the CPU baseline
# --------------------------------------------------------------------------- #
print("\n== 首个样本只建立 CPU 基线")
write_proc(100, "ctr-first", "python", 100, 0, 1111, 51200)
samples = publish(cycle(("0", [(100, 268435456)])), 1000.0)
check(
    "RSS 立即可用",
    find(samples, "gpu_process_rss_bytes", pid="100", container="ctr-first"),
    float(51200 * 1024),
)
check(
    "首个周期没有 CPU 值",
    count(samples, "gpu_process_cpu_cores", pid="100", container="ctr-first"),
    0,
)
check("容器进程数", find(samples, "gpu_container_processes", container="ctr-first"), 1.0)
check("容器占卡数", find(samples, "gpu_container_gpus", container="ctr-first"), 1.0)
check(
    "容器显存",
    find(samples, "gpu_container_memory_bytes", container="ctr-first"),
    float(268435456),
)

# 200 ticks = 2s CPU over 2s wall clock -> 1 core
write_proc(100, "ctr-first", "python", 300, 0, 1111, 51200)
samples = publish(cycle(("0", [(100, 268435456)])), 1002.0)
cpu = find(samples, "gpu_process_cpu_cores", pid="100", container="ctr-first")
check_true("第二个周期发布 CPU 差值", cpu is not None, "no sample")
check_true("CPU 差值 = 2s/2s", cpu is not None and abs(cpu - 1.0) < 1e-6, "got %s" % cpu)
check(
    "容器 CPU 汇总",
    find(samples, "gpu_container_cpu_cores", container="ctr-first"),
    cpu,
)

# --------------------------------------------------------------------------- #
# 2. multi-GPU process: counted once, GPUs counted separately
# --------------------------------------------------------------------------- #
print("\n== 多卡进程只算一次")
write_proc(200, "ctr-multi", "torch", 0, 0, 2222, 1024)
publish(cycle(("0", [(200, 1000)]), ("1", [(200, 2000)])), 2000.0)
samples = publish(cycle(("0", [(200, 1000)]), ("1", [(200, 2000)])), 2001.0)
check("CPU 只有一条 series", count(samples, "gpu_process_cpu_cores", pid="200"), 1)
check("RSS 只有一条 series", count(samples, "gpu_process_rss_bytes", pid="200"), 1)
check("进程数按唯一 PID 计", find(samples, "gpu_container_processes", container="ctr-multi"), 1.0)
check("占卡数按唯一 GPU 计", find(samples, "gpu_container_gpus", container="ctr-multi"), 2.0)
check(
    "显存按 GPU 记录求和",
    find(samples, "gpu_container_memory_bytes", container="ctr-multi"),
    3000.0,
)
check("每卡进程显存保留", count(samples, "gpu_process_memory_bytes", pid="200"), 2)

# --------------------------------------------------------------------------- #
# 3. PID reuse resets the CPU baseline
# --------------------------------------------------------------------------- #
print("\n== PID 重用重置基线")
write_proc(300, "ctr-reuse", "worker", 500, 0, 3333, 2048)
publish(cycle(("0", [(300, 4096)])), 3000.0)
write_proc(300, "ctr-reuse", "worker", 600, 0, 3333, 2048)
samples = publish(cycle(("0", [(300, 4096)])), 3001.0)
before = find(samples, "gpu_process_cpu_cores", pid="300", container="ctr-reuse")
check_true("重用前有 CPU 值", before is not None and abs(before - 1.0) < 1e-6, "got %s" % before)

# same PID, new starttime, CPU counter of the new process is lower
write_proc(300, "ctr-reuse", "python", 50, 0, 4444, 4096)
samples = publish(cycle(("0", [(300, 4096)])), 3002.0)
check("新进程不发布 CPU（重新建立基线）", count(samples, "gpu_process_cpu_cores", pid="300"), 0)
check(
    "RSS 仍按新进程读取",
    find(samples, "gpu_process_rss_bytes", pid="300", container="ctr-reuse"),
    float(4096 * 1024),
)

write_proc(300, "ctr-reuse", "python", 150, 0, 4444, 4096)
samples = publish(cycle(("0", [(300, 4096)])), 3003.0)
after = find(samples, "gpu_process_cpu_cores", pid="300", container="ctr-reuse")
check_true(
    "新进程的差值从新基线算起",
    after is not None and abs(after - 1.0) < 1e-6,
    "got %s" % after,
)

# --------------------------------------------------------------------------- #
# 4. container move removes the old label set
# --------------------------------------------------------------------------- #
print("\n== 容器变化后删除旧 series")
write_proc(400, "ctr-old", "python", 0, 0, 5555, 8192)
publish(cycle(("0", [(400, 1024)])), 4000.0)
write_proc(400, "ctr-old", "python", 100, 0, 5555, 8192)
samples = publish(cycle(("0", [(400, 1024)])), 4001.0)
check("旧容器进程 series 存在", count(samples, "gpu_container_processes", container="ctr-old"), 1)

with open(os.path.join(PROC_ROOT, "400", "cgroup"), "w") as f:
    f.write("0::/lxc.payload.ctr-new/init.scope\n")
samples = publish(cycle(("0", [(400, 1024)])), 4002.0)
check("旧容器 series 已删除", count(samples, "gpu_container_processes", container="ctr-old"), 0)
check("旧容器 CPU series 已删除", count(samples, "gpu_container_cpu_cores", container="ctr-old"), 0)
check("新容器 series 已建立", count(samples, "gpu_container_processes", container="ctr-new"), 1)
check("旧标签的进程指标已删除", count(samples, "gpu_process_rss_bytes", pid="400", container="ctr-old"), 0)
check("新标签的进程指标存在", count(samples, "gpu_process_rss_bytes", pid="400", container="ctr-new"), 1)

# --------------------------------------------------------------------------- #
# 5. process exit removes every series of that process
# --------------------------------------------------------------------------- #
print("\n== 进程退出清理 series")
write_proc(500, "ctr-exit", "python", 0, 0, 6666, 1024)
publish(cycle(("0", [(500, 2048)])), 5000.0)
samples = publish(cycle(("0", [(500, 2048)])), 5001.0)
check("退出前有进程指标", count(samples, "gpu_process_info", pid="500"), 1)

samples = publish(cycle(("0", [])), 5002.0)
for name in (
    "gpu_process_info",
    "gpu_process_memory_bytes",
    "gpu_process_cpu_cores",
    "gpu_process_rss_bytes",
):
    check("%s 已清理" % name, count(samples, name, pid="500"), 0)
for name in (
    "gpu_container_memory_bytes",
    "gpu_container_cpu_cores",
    "gpu_container_processes",
    "gpu_container_gpus",
):
    check("%s 已清理" % name, count(samples, name, container="ctr-exit"), 0)
drop_proc(500)

# --------------------------------------------------------------------------- #
# 6. unreadable /proc is not fatal
# --------------------------------------------------------------------------- #
print("\n== /proc 不可读时只丢该进程的可选指标")
samples = publish(cycle(("0", [(999999, 1024)])), 6000.0)
check("进程信息仍在", count(samples, "gpu_process_info", pid="999999"), 1)
check("显存仍在", count(samples, "gpu_process_memory_bytes", pid="999999"), 1)
check("CPU 缺失", count(samples, "gpu_process_cpu_cores", pid="999999"), 0)
check("RSS 缺失", count(samples, "gpu_process_rss_bytes", pid="999999"), 0)
samples = publish(cycle(("0", [])), 6001.0)

# --------------------------------------------------------------------------- #
# 7. collect_once times both successful and failed cycles
# --------------------------------------------------------------------------- #
print("\n== 采集耗时：成功和失败都更新")


def gauge(text, name):
    for line in text.splitlines():
        if line.startswith(name + " "):
            return float(line.split()[1])
    return None


def scenario(payload):
    with open(os.environ["MOCK_NVML_SCENARIO"], "w") as f:
        json.dump(payload, f)


def exposition():
    return generate_latest().decode()


scenario({"count_delay": 0.3, "gpus": [{"name": "Mock", "uuid": "GPU-mock"}]})
check_true("NVML 初始化成功", exporter.init_nvml(attempts=1))
exporter.collect_once()
text = exposition()
duration_ok = gauge(text, "gpu_exporter_collect_duration_seconds")
check_true(
    "成功周期记录了实际耗时",
    duration_ok is not None and duration_ok >= 0.3,
    "got %s" % duration_ok,
)
last_success = gauge(text, "gpu_exporter_last_success_timestamp_seconds")
check_true("成功周期更新最后成功时间", (last_success or 0) > 0, "got %s" % last_success)
errors_before = gauge(text, "gpu_exporter_collect_errors_total")

scenario({"count_delay": 0.3, "count_fails": True, "gpus": []})
exporter.collect_once()
text = exposition()
duration_fail = gauge(text, "gpu_exporter_collect_duration_seconds")
check_true(
    "失败周期也更新耗时",
    duration_fail is not None and duration_fail >= 0.3,
    "got %s" % duration_fail,
)
check(
    "失败周期不更新最后成功时间",
    gauge(text, "gpu_exporter_last_success_timestamp_seconds"),
    last_success,
)
check(
    "失败周期累加错误计数",
    gauge(text, "gpu_exporter_collect_errors_total"),
    (errors_before or 0) + 1,
)

# --------------------------------------------------------------------------- #
# 8. reader: overflow is counted, reader_up recovers on the next clean poll
# --------------------------------------------------------------------------- #
print("\n== Xid 读取器：溢出计数与恢复")


def xid_reader_up():
    for line in generate_latest().decode().splitlines():
        if line.startswith("gpu_xid_reader_up "):
            return float(line.split()[1])
    return None


def xid_counter(name):
    for line in generate_latest().decode().splitlines():
        if line.startswith(name + " "):
            return float(line.split()[1])
    return None


import errno  # noqa: E402
import os  # noqa: E402

reader = exporter.KmsgXidReader(os.path.join(WORK_DIR, "does-not-matter"))
reader._fd = os.open(os.devnull, os.O_RDONLY | os.O_NONBLOCK)
real_read = os.read
script = ["EAGAIN"]


def fake_read(fd, size):
    action = script.pop(0) if script else "EAGAIN"
    if action == "EPIPE":
        raise OSError(errno.EPIPE, "overflow")
    raise OSError(errno.EAGAIN, "no data")


try:
    os.read = fake_read
    before_overflow = xid_counter("gpu_xid_reader_overflow_total")
    script[:] = ["EPIPE", "EPIPE", "EAGAIN"]
    events = reader.poll()
    check("溢出时不产生事件", events, [])
    check("reader_up 因溢出置 0", xid_reader_up(), 0.0)
    check(
        "溢出次数累计到 overflow 计数器",
        xid_counter("gpu_xid_reader_overflow_total"),
        (before_overflow or 0.0) + 2.0,
    )
    script[:] = ["EAGAIN"]
    reader.poll()
    check("下一次正常读取后 reader_up 恢复为 1", xid_reader_up(), 1.0)
    check(
        "恢复后溢出计数不减少",
        xid_counter("gpu_xid_reader_overflow_total"),
        (before_overflow or 0.0) + 2.0,
    )
finally:
    os.read = real_read
    reader._close()

# --------------------------------------------------------------------------- #
# 9. an older nvidia-ml-py (missing new bindings) must not break the cycle
# --------------------------------------------------------------------------- #
print("\n== 旧版 nvidia-ml-py 缺少新 API 时只丢该 series")


def samples():
    return {line.split(" ")[0]: line.split(" ")[-1]
            for line in generate_latest().decode().splitlines()
            if line and not line.startswith("#")}


scenario({"gpus": [{"name": "Mock", "uuid": "GPU-mock"}]})
missing = ("nvmlDeviceGetPowerManagementLimit", "nvmlDeviceGetPerformanceState")
import pynvml  # noqa: E402  (the mock, same module the exporter imported)

saved = {name: getattr(pynvml, name) for name in missing}
for name in missing:
    delattr(pynvml, name)
try:
    errors_before = xid_counter("gpu_exporter_collect_errors_total")
    exporter.collect_once()
    values = samples()
    check("采集周期没有失败", xid_counter("gpu_exporter_collect_errors_total"), errors_before)
    check_true("其它 GPU 指标仍在",
               any(k.startswith('gpu_utilization_percent{gpu_index="0"}') for k in values),
               "missing utilization")
    check("power limit series 被丢弃",
          [k for k in values if k.startswith("gpu_power_limit_watts")], [])
    check("performance state series 被丢弃",
          [k for k in values if k.startswith("gpu_performance_state")], [])
finally:
    for name, fn in saved.items():
        setattr(pynvml, name, fn)

print("\nunit: %d passed, %d failed" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
