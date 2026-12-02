#!/bin/bash
# Exporter behaviour tests against a mock NVML module (no GPU, no real driver).
#
# Covers: metric/label compatibility with the pre-rewrite exporter (the
# dashboards depend on it), the self-check metrics, the P1 telemetry additions,
# process/container attribution, GPU disappearance, isolation of unsupported
# optional metrics, the Xid reader, graceful shutdown and fail-fast behaviour
# when NVML cannot be initialised.
set -u
SUITE_NAME="exporter"
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
# shellcheck source=/dev/null
. "$REPO/tests/common.sh"

EXPORTER="$REPO/client/exporter.py"
MOCK_DIR="$HERE/mock"
PORT="${EXPORTER_TEST_PORT:-19745}"
WORK="$(mktemp -d)"
SCENARIO="$WORK/scenario.json"
# Fake /proc: PID reuse, container moves and process exit must be scriptable,
# and the test must not depend on whatever runs on the build machine.
PROC="$WORK/proc"
mkdir -p "$PROC"
export PYTHONPATH="$MOCK_DIR"
export MOCK_NVML_SCENARIO="$SCENARIO"
export GPU_EXPORTER_PROC_ROOT="$PROC"

cleanup() {
    [ -n "${EPID:-}" ] && kill "$EPID" 2>/dev/null
    [ -n "${XPID:-}" ] && kill "$XPID" 2>/dev/null
    [ -n "${RPID:-}" ] && kill "$RPID" 2>/dev/null
    [ -n "${FPID:-}" ] && kill "$FPID" 2>/dev/null
    [ -n "${ERRPID:-}" ] && kill "$ERRPID" 2>/dev/null
    rm -rf "$WORK"
}
trap cleanup EXIT

# ---- interpreter with prometheus_client ------------------------------------
# Run against the versions the nodes get (client/requirements.txt), not
# whatever happens to be importable. An explicit PYTHON= is used as-is.
if [ -z "${PYTHON:-}" ]; then
    VENV="$REPO/tests/.venv"
    if [ ! -x "$VENV/bin/python" ]; then
        printf 'creating %s (needs network once)\n' "$VENV"
        python3 -m venv "$VENV" >/dev/null 2>&1 || true
    fi
    if [ -x "$VENV/bin/python" ]; then
        if ! "$VENV/bin/pip" install -q -r "$REPO/client/requirements.txt" >/dev/null 2>&1; then
            echo "note: could not install client/requirements.txt (offline?); using what $VENV already has" >&2
        fi
        PYTHON="$VENV/bin/python"
    else
        PYTHON=python3
    fi
fi
if ! "$PYTHON" -c 'import prometheus_client' >/dev/null 2>&1; then
    echo "ERROR: prometheus_client unavailable and could not be installed." >&2
    echo "       pip install prometheus_client  (or set PYTHON=/path/to/python)" >&2
    exit 2
fi

scrape() { curl -s --max-time 3 "http://127.0.0.1:${1:-$PORT}/metrics"; }
upv() { printf '%s\n' "$1" | grep "^gpu_up{gpu_index=\"$2\"}" | awk '{print $2}'; }
# val <metrics> <sample-without-value> -- first matching sample's value
val() { printf '%s\n' "$1" | grep -v '^#' | grep -m1 -F "$2 " | awk '{print $NF}'; }
# cnt <metrics> <sample-prefix> -- how many samples match
cnt() { printf '%s\n' "$1" | grep -v '^#' | grep -c -F "$2" || true; }
# vali -- same as val, rounded (prometheus_client prints large gauges as 5.2e+07)
vali() { val "$@" | awk '{printf "%.0f\n", $1}'; }

wait_port() {
    local port="$1"
    for _ in $(seq 1 60); do
        curl -s --max-time 1 "http://127.0.0.1:$port/metrics" >/dev/null 2>&1 && return 0
        sleep 0.25
    done
    return 1
}

write_scenario() { cat > "$SCENARIO"; }

# write_proc <pid> <container|-> <comm> <utime> <stime> <starttime> <rss_kb>
write_proc() {
    local pid="$1" ctr="$2" comm="$3" utime="$4" stime="$5" start="$6" rss="$7"
    mkdir -p "$PROC/$pid"
    printf '%s\n' "$comm" > "$PROC/$pid/comm"
    if [ "$ctr" = "-" ]; then
        printf '0::/system.slice/other.service\n' > "$PROC/$pid/cgroup"
    else
        printf '0::/lxc.payload.%s/init.scope\n' "$ctr" > "$PROC/$pid/cgroup"
    fi
    # fields 3..24 of /proc/<pid>/stat (utime=14, stime=15, starttime=22)
    printf '%s (%s) S 1 %s %s 0 -1 4194560 1000 0 0 0 %s %s 0 0 20 0 8 0 %s 1000000 500\n' \
        "$pid" "$comm" "$pid" "$pid" "$utime" "$stime" "$start" > "$PROC/$pid/stat"
    printf 'Name:\t%s\nVmRSS:\t%s kB\n' "$comm" "$rss" > "$PROC/$pid/status"
}

write_proc 100 ctr-a python 100 50 1111 51200
write_proc 200 ctr-b trainer 300 0 2222 102400

# ============================================================== scenario 1
# 所有能力都可用，用来核对完整指标面（含风扇/功耗上限/节流这类可选指标）
write_scenario <<'JSON'
{"gpus":[
 {"name":"Tesla P4","uuid":"GPU-aaa","mem_total":8589934592,"mem_used":1073741824,
  "fan_fails":false,"fan":35,"power_mw":70000,"power_limit_mw":140000,
  "perf_state":0,
  "violation":{"thermal_ns":12500000000,"power_ns":5000000000,
               "sync_boost_ns":0,"board_limit_ns":2000000000},
  "procs":[{"pid":100,"mem":268435456}]},
 {"name":"Tesla P4","uuid":"GPU-bbb","mem_total":8589934592,"mem_used":2147483648,
  "fan_fails":false,"fan":40,"power_mw":90000,"power_limit_mw":350000,
  "perf_state":2,
  "violation":{"thermal_ns":0,"power_ns":1000000000,
               "sync_boost_ns":0,"board_limit_ns":0},
  "procs":[{"pid":100,"mem":1048576},{"pid":200,"mem":4194304}]}
]}
JSON

section "启动 exporter (interval=1s)"
"$PYTHON" "$EXPORTER" --port "$PORT" --addr 127.0.0.1 --interval 1 > "$WORK/exporter.log" 2>&1 &
EPID=$!
wait_port "$PORT" || bad "exporter 未在超时内监听"
# 进程的 CPU 需要两个周期（首个周期只建立基线）
sleep 2.5
M1=$(scrape)

section "与旧版本指标兼容（看板依赖这些名字与标签）"
OLD_METRICS="gpu_info gpu_utilization_percent gpu_memory_utilization_percent
gpu_memory_used_bytes gpu_memory_free_bytes gpu_memory_total_bytes
gpu_temperature_celsius gpu_power_draw_watts gpu_fan_speed_percent
gpu_clock_sm_mhz gpu_clock_memory_mhz gpu_process_info gpu_process_memory_bytes"
MISSING=""
for m in $OLD_METRICS; do
    printf '%s\n' "$M1" | grep -q "^$m" || MISSING="$MISSING $m"
done
check "旧指标全部保留" "$MISSING" ""

labels_of() { printf '%s\n' "$1" | grep -oP "$2"'\{[^}]*' | head -1 | grep -oP '\w+(?==)' | sort | tr '\n' ','; }
check "gpu_info 标签" "$(labels_of "$M1" gpu_info)" "$(printf 'gpu_index\nmemory_total\nname\nuuid\n' | tr '\n' ',')"
check "gpu_process_info 标签" "$(labels_of "$M1" gpu_process_info)" "$(printf 'command\ncontainer\ngpu_index\npid\n' | tr '\n' ',')"
check "gpu_process_memory_bytes 标签" "$(labels_of "$M1" gpu_process_memory_bytes)" "$(printf 'container\ngpu_index\npid\n' | tr '\n' ',')"

section "自检指标"
for m in gpu_count gpu_exporter_last_success_timestamp_seconds gpu_exporter_collect_errors_total gpu_up; do
    printf '%s\n' "$M1" | grep -q "^$m" && ok "$m 存在" || bad "$m 缺失"
done
check "gpu_count=2" "$(val "$M1" gpu_count)" "2.0"
check "gpu_up 全为 1" "$(printf '%s\n' "$M1" | grep '^gpu_up{' | awk '{print $2}' | sort -u | tr '\n' ',')" "1.0,"
check "进程数 (GPU0:1 + GPU1:2)" "$(cnt "$M1" 'gpu_process_memory_bytes{')" "3"
check "build_info 存在且为 1" "$(val "$M1" 'gpu_exporter_build_info{version="1.7.0"}')" "1.0"
check "build_info 版本非空" "$(printf '%s\n' "$M1" | grep -c '^gpu_exporter_build_info{version="[^"]\+"} 1.0')" "1"
check "collect_duration 非负" "$(val "$M1" gpu_exporter_collect_duration_seconds | awk '$1 >= 0 {print "ok"}')" "ok"

section "P1 硬件遥测: 功耗上限 / performance state / violation"
check "gpu_power_limit_watts GPU0" "$(val "$M1" 'gpu_power_limit_watts{gpu_index="0"}')" "140.0"
check "gpu_power_limit_watts GPU1" "$(val "$M1" 'gpu_power_limit_watts{gpu_index="1"}')" "350.0"
check "gpu_performance_state GPU0" "$(val "$M1" 'gpu_performance_state{gpu_index="0"}')" "0.0"
check "gpu_performance_state GPU1" "$(val "$M1" 'gpu_performance_state{gpu_index="1"}')" "2.0"
check "violation thermal GPU0 (12.5s)" "$(val "$M1" 'gpu_violation_seconds_total{gpu_index="0",reason="thermal"}')" "12.5"
check "violation power GPU0 (5s)" "$(val "$M1" 'gpu_violation_seconds_total{gpu_index="0",reason="power"}')" "5.0"
check "violation board_limit GPU0 (2s)" "$(val "$M1" 'gpu_violation_seconds_total{gpu_index="0",reason="board_limit"}')" "2.0"
check "violation sync_boost GPU0 (0s)" "$(val "$M1" 'gpu_violation_seconds_total{gpu_index="0",reason="sync_boost"}')" "0.0"
check "violation 4 个 reason 都有 series" "$(cnt "$M1" 'gpu_violation_seconds_total{gpu_index="0"')" "4"

section "进程与容器归因（HTTP 抓取）"
check "进程 CPU 无 gpu_index 标签" "$(labels_of "$M1" gpu_process_cpu_cores)" "$(printf 'container\npid\n' | tr '\n' ',')"
check "进程 RSS 无 gpu_index 标签" "$(labels_of "$M1" gpu_process_rss_bytes)" "$(printf 'container\npid\n' | tr '\n' ',')"
check "多卡进程 CPU 只有一条 series" "$(cnt "$M1" 'gpu_process_cpu_cores{container="ctr-a",pid="100"}')" "1"
check "进程 CPU 值（utime 未变化 -> 0）" "$(val "$M1" 'gpu_process_cpu_cores{container="ctr-a",pid="100"}')" "0.0"
check "进程 RSS" "$(vali "$M1" 'gpu_process_rss_bytes{container="ctr-a",pid="100"}')" "$((51200 * 1024))"
check "容器进程数" "$(val "$M1" 'gpu_container_processes{container="ctr-a"}')" "1.0"
check "容器占卡数" "$(val "$M1" 'gpu_container_gpus{container="ctr-a"}')" "2.0"
check "容器显存 = 两张卡的显存之和" "$(vali "$M1" 'gpu_container_memory_bytes{container="ctr-a"}')" "$((268435456 + 1048576))"
check "host 外进程按容器 ctr-b 归因" "$(val "$M1" 'gpu_container_gpus{container="ctr-b"}')" "1.0"
check "容器指标 4 个" "$(for m in gpu_container_memory_bytes gpu_container_cpu_cores gpu_container_processes gpu_container_gpus; do printf '%s\n' "$M1" | grep -c "^$m{"; done | awk '{s+=$1} END {print s}')" "8"

section "进程退出后 series 被移除，不残留"
write_scenario <<'JSON'
{"gpus":[
 {"name":"Tesla P4","uuid":"GPU-aaa","mem_total":8589934592,"mem_used":0,"procs":[]},
 {"name":"Tesla P4","uuid":"GPU-bbb","mem_total":8589934592,"mem_used":2147483648,
  "procs":[{"pid":100,"mem":1048576}]}
]}
JSON
sleep 2.5
M2=$(scrape)
check "剩余进程数" "$(cnt "$M2" 'gpu_process_memory_bytes{')" "1"
check "退出的 pid200 无进程指标" "$(cnt "$M2" 'gpu_process_info{')" "1"
check "容器 ctr-b 已清理" "$(cnt "$M2" 'gpu_container_processes{container="ctr-b"}')" "0"
check "容器 ctr-a 占卡数降为 1" "$(val "$M2" 'gpu_container_gpus{container="ctr-a"}')" "1.0"

section "GPU 掉卡：gpu_up 置 0，gpu_info 保留，其余 series 移除（留空档而不是冻结值）"
write_scenario <<'JSON'
{"gpus":[
 {"name":"Tesla P4","uuid":"GPU-aaa","mem_total":8589934592,"mem_used":0,"procs":[]}
]}
JSON
sleep 2.5
M3=$(scrape)
check "gpu_count=1" "$(val "$M3" gpu_count)" "1.0"
check "gpu_up{0}=1" "$(upv "$M3" 0)" "1.0"
check "gpu_up{1}=0" "$(upv "$M3" 1)" "0.0"
check "掉卡 GPU 的 gpu_info 仍保留" "$(cnt "$M3" 'gpu_info{')" "2"
check "掉卡 GPU 的利用率 series 已移除" "$(cnt "$M3" 'gpu_utilization_percent{gpu_index="1"}')" "0"
check "掉卡 GPU 的显存 series 已移除" "$(cnt "$M3" 'gpu_memory_used_bytes{gpu_index="1"}')" "0"
check "掉卡 GPU 的 violation series 已移除" "$(cnt "$M3" 'gpu_violation_seconds_total{gpu_index="1"')" "0"
check "在用 GPU 的 series 不受影响" "$(cnt "$M3" 'gpu_utilization_percent{gpu_index="0"}')" "1"

section "可选指标失败不影响同卡其它指标，且不保留陈旧值"
write_scenario <<'JSON'
{"gpus":[
 {"name":"Tesla P4","uuid":"GPU-aaa","mem_total":8589934592,"mem_used":0,
  "power_fails":true,"temp_fails":true,"power_limit_fails":true,
  "perf_state_fails":true,"violation_fails":true,"pci_fails":true,"procs":[]}
]}
JSON
sleep 2.5
M4=$(scrape)
check "利用率仍在" "$(cnt "$M4" 'gpu_utilization_percent{gpu_index="0"}')" "1"
check "显存仍在" "$(cnt "$M4" 'gpu_memory_used_bytes{gpu_index="0"}')" "1"
check "temperature series 已移除" "$(cnt "$M4" 'gpu_temperature_celsius{gpu_index="0"}')" "0"
check "power series 已移除" "$(cnt "$M4" 'gpu_power_draw_watts{gpu_index="0"}')" "0"
check "power limit series 已移除" "$(cnt "$M4" 'gpu_power_limit_watts{gpu_index="0"}')" "0"
check "performance state series 已移除" "$(cnt "$M4" 'gpu_performance_state{gpu_index="0"}')" "0"
check "violation series 已移除" "$(cnt "$M4" 'gpu_violation_seconds_total{gpu_index="0"')" "0"

section "日志不刷屏（不支持的查询只报一次）"
check "没有重复的 unavailable 日志" "$(grep 'unavailable' "$WORK/exporter.log" | sort | uniq -d | wc -l)" "0"
check "unavailable 日志条数 <= 12" "$([ "$(grep -c unavailable "$WORK/exporter.log")" -le 12 ] && echo yes || echo no)" "yes"

section "SIGTERM 优雅退出"
kill -TERM "$EPID"; wait "$EPID" 2>/dev/null; RC=$?
EPID=""
check "退出码" "$RC" "0"
grep -q "shutting down" "$WORK/exporter.log" && ok "记录了 graceful shutdown" || bad "未记录 graceful shutdown"

section "NVML 初始化失败必须非 0 退出（旧版会假装健康）"
write_scenario <<'JSON'
{"init_fails":true,"gpus":[]}
JSON
MOCK_NVML_SCENARIO="$SCENARIO" "$PYTHON" "$EXPORTER" --port $((PORT + 1)) --addr 127.0.0.1 > "$WORK/fail.log" 2>&1
RC=$?
check "退出码" "$RC" "1"
assert_contains "输出了原因" "$(cat "$WORK/fail.log")" "cannot initialise NVML"

# =========================================================== 进程状态机
section "进程状态机（首样本 / PID 重用 / 多卡去重 / 退出 / 容器变化）"
UNIT_PROC="$WORK/proc-unit"
mkdir -p "$UNIT_PROC"
UNIT_SCENARIO="$WORK/unit-scenario.json"
if MOCK_NVML_SCENARIO="$UNIT_SCENARIO" GPU_EXPORTER_PROC_ROOT="$UNIT_PROC" \
    "$PYTHON" "$HERE/unit_test.py" "$REPO/client" "$UNIT_PROC" "$WORK"; then
    ok "进程/容器状态机与采集耗时用例通过"
else
    bad "进程/容器状态机用例失败"
fi

# ================================================================ Xid
# 用 FIFO 触发真正的非阻塞语义：没有新数据时 read 返回 EAGAIN。
section "Xid: 空读 (EAGAIN) / Xid / SXid / 相同文本 / 未知 BDF"
XPORT=$((PORT + 2))
FIFO="$WORK/kmsg.fifo"
mkfifo "$FIFO"
write_scenario <<'JSON'
{"gpus":[
 {"name":"Tesla P4","uuid":"GPU-aaa","mem_total":8589934592,"mem_used":0,"procs":[]},
 {"name":"Tesla P4","uuid":"GPU-bbb","mem_total":8589934592,"mem_used":0,"procs":[]}
]}
JSON
# 写端保持打开，这样读空之后得到的是 EAGAIN 而不是 EOF
"$PYTHON" -c '
import sys, time
handle = open(sys.argv[1], "w")
time.sleep(120)
' "$FIFO" &
RPID=$!
"$PYTHON" "$EXPORTER" --port "$XPORT" --addr 127.0.0.1 --interval 1 --xid-kmsg "$FIFO" \
    > "$WORK/xid.log" 2>&1 &
XPID=$!
wait_port "$XPORT" || bad "xid exporter 未在超时内监听"
sleep 1.5
X1=$(scrape "$XPORT")
check "空读时 reader_up=1" "$(val "$X1" gpu_xid_reader_up)" "1.0"
check "无事件时不预建事件 series" "$(cnt "$X1" 'gpu_xid_events_total{')" "0"
check "无事件时不预建时间戳 series" "$(cnt "$X1" 'gpu_xid_last_event_timestamp_seconds{')" "0"
# 溢出/错误计数器在启动时就以 0 出现，否则 increase() 无从比较
check "溢出计数器启动即为 0" "$(val "$X1" gpu_xid_reader_overflow_total)" "0.0"
check "错误计数器启动即为 0" "$(val "$X1" gpu_xid_reader_errors_total)" "0.0"

{
    printf '6,101,2000000000,-;NVRM: Xid (PCI:0000:3B:00.0): 79, pid=4242, name=python\n'
    printf '6,102,2000000001,-;NVRM: SXid (PCI:0000:3c:00.0): 2000, Severity: Non-Fatal Error\n'
    printf '6,103,2000000002,-;NVRM: Xid (PCI:0000:99:00.0): 13, pid=1\n'
    printf '6,104,2000000003,-;NVRM: Xid (PCI:0000:3B:00.0): 79, pid=4242, name=python\n'
} > "$FIFO"
sleep 2.5
X2=$(scrape "$XPORT")
check "Xid 79 计数（相同文本两次 = 两个事件）" \
    "$(val "$X2" 'gpu_xid_events_total{gpu_index="0",kind="xid",pci_bus_id="0000:3b:00.0",xid="79"}')" "2.0"
check "SXid 映射到 gpu_index=1" \
    "$(val "$X2" 'gpu_xid_events_total{gpu_index="1",kind="sxid",pci_bus_id="0000:3c:00.0",xid="2000"}')" "1.0"
check "未知 BDF 保留 pci_bus_id 且 gpu_index=unknown" \
    "$(val "$X2" 'gpu_xid_events_total{gpu_index="unknown",kind="xid",pci_bus_id="0000:99:00.0",xid="13"}')" "1.0"
check "reader_up 仍为 1" "$(val "$X2" gpu_xid_reader_up)" "1.0"
# 事件时间戳是告警依据：counter 的 series 首次出现即为 1，increase() 看不到
TS=$(val "$X2" 'gpu_xid_last_event_timestamp_seconds{gpu_index="0",kind="xid",pci_bus_id="0000:3b:00.0",xid="79"}')
check "事件时间戳已发布且接近当前时间" \
    "$(awk -v v="$TS" -v n="$(date +%s)" 'BEGIN { if (v == "") { print "missing"; exit } d = v - n; if (d < 0) d = -d; print (d < 300) ? "fresh" : "stale" }')" "fresh"
check "两个事件都计到同一个时间戳 series" \
    "$(cnt "$X2" 'gpu_xid_last_event_timestamp_seconds{')" "3"
check "溢出计数器保持 0" "$(val "$X2" gpu_xid_reader_overflow_total)" "0.0"
check "读取事件写进日志" "$(grep -c 'Xid event: xid 79 on PCI 0000:3b:00.0 (gpu_index=0)' "$WORK/xid.log")" "2"

section "Xid: 重启后 counter 从 0 开始，不回放历史"
kill -TERM "$XPID" 2>/dev/null; wait "$XPID" 2>/dev/null; XPID=""
KMSG="$WORK/kmsg.log"
{
    printf '6,201,2000000000,-;NVRM: Xid (PCI:0000:3b:00.0): 79, pid=1\n'
    printf '6,202,2000000001,-;NVRM: Xid (PCI:0000:3c:00.0): 13, pid=1\n'
} > "$KMSG"
"$PYTHON" "$EXPORTER" --port "$XPORT" --addr 127.0.0.1 --interval 1 --xid-kmsg "$KMSG" \
    > "$WORK/xid2.log" 2>&1 &
XPID=$!
wait_port "$XPORT" || bad "重启的 exporter 未在超时内监听"
sleep 2.5
X3=$(scrape "$XPORT")
check "重启后不重放历史事件" "$(cnt "$X3" 'gpu_xid_events_total{')" "0"
check "重启后 reader_up=1" "$(val "$X3" gpu_xid_reader_up)" "1.0"
printf '6,203,2000000002,-;NVRM: Xid (PCI:0000:3b:00.0): 62, pid=1\n' >> "$KMSG"
sleep 2.5
X4=$(scrape "$XPORT")
check "重启后新事件照常计数" \
    "$(val "$X4" 'gpu_xid_events_total{gpu_index="0",kind="xid",pci_bus_id="0000:3b:00.0",xid="62"}')" "1.0"
kill -TERM "$XPID" 2>/dev/null; wait "$XPID" 2>/dev/null; XPID=""

section "Xid: 读取错误必须反映到 reader_up 且不刷屏"
"$PYTHON" "$EXPORTER" --port "$XPORT" --addr 127.0.0.1 --interval 1 --xid-kmsg "$WORK" \
    > "$WORK/xid-err.log" 2>&1 &
XPID=$!
wait_port "$XPORT" || bad "错误路径 exporter 未在超时内监听"
sleep 2.5
X5=$(scrape "$XPORT")
check "读取错误时 reader_up=0" "$(val "$X5" gpu_xid_reader_up)" "0.0"
check "读取错误累加到 errors 计数器" \
    "$([ "$(val "$X5" gpu_xid_reader_errors_total | awk '{print ($1 > 0)}')" = "1" ] && echo yes || echo no)" "yes"
assert_contains "日志说明了原因" "$(cat "$WORK/xid-err.log")" "is down: read failed"
check "状态不变时不重复刷日志" "$(grep -c 'is down: read failed' "$WORK/xid-err.log")" "1"
check "读取错误不影响 NVML 指标" "$(cnt "$X5" 'gpu_up{')" "2"
kill -TERM "$XPID" 2>/dev/null; wait "$XPID" 2>/dev/null; XPID=""

finish
