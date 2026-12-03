#!/bin/sh
# Integration test for client/install-node-exporter.sh.
#
# Runs *inside* a container: apt-get / dpkg-query / systemctl are stubs, and the
# node_exporter binary is a stand-in that behaves like the real one in the way
# that matters here:
#
#   * `--help` prints the *real* help output of node_exporter 0.18.1 (Ubuntu
#     20.04), 1.3.1 (22.04) or 1.7.0 (24.04), captured from the upstream
#     binaries into tests/install/fixtures/;
#   * unknown flags are rejected with kingpin's "unknown long flag" error and a
#     non-zero exit, exactly like the real binary - which is what makes the
#     per-version flag generation testable;
#   * /metrics only contains the collectors that the given flags actually
#     enabled, so "is the allow-list in effect?" is verified per version.
set -u
SUITE_NAME="node-exporter"
TESTS_DIR="${TESTS_DIR:-/tests}"
CLIENT_DIR="${CLIENT_DIR:-/client}"
# shellcheck source=/dev/null
. "$TESTS_DIR/common.sh"

INSTALLER="$CLIENT_DIR/install-node-exporter.sh"
[ -f "$INSTALLER" ] || { echo "ERROR: $INSTALLER missing" >&2; exit 2; }
require_cmd python3
require_cmd curl

FIXTURES="$TESTS_DIR/install/fixtures"
for v in 0.18.1 1.3.1 1.7.0; do
    [ -f "$FIXTURES/node-exporter-$v-help.txt" ] \
        || { echo "ERROR: fixture for $v missing" >&2; exit 2; }
done

WORK=${NODE_EXPORTER_TEST_DIR:-/tmp/node-exporter-test}
rm -rf "$WORK"
mkdir -p "$WORK/bin" "$WORK/etc"
DEFAULTS="$WORK/etc/default"
export NODE_EXPORTER_BIN="$WORK/bin/prometheus-node-exporter"
export NODE_EXPORTER_DEFAULTS_FILE="$DEFAULTS"
export STUB_ARGV_FILE="$WORK/argv"
apt_log="$WORK/apt.log"
export STUB_APT_LOG="$apt_log"
pkg_flag="$WORK/package-installed"

# ------------------------------------------------------------- fake binary --
cat > "$NODE_EXPORTER_BIN" <<'PY'
#!/usr/bin/env python3
"""Stand-in for the real node_exporter, driven by a captured --help fixture."""
import os
import re
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

FIXTURE = os.environ["STUB_FIXTURE"]
FLAG_RE = re.compile(r"^\s+(?:-\w, )?--(\[no-\])?([A-Za-z0-9._-]+)(\s{2,}|=)")


def fixture_lines():
    with open(FIXTURE) as handle:
        return [line.rstrip("\n") for line in handle if not line.startswith("#")]


def parse_help():
    """flag name -> description (continuation lines joined, like --help)."""
    flags = {}
    current = None
    for line in fixture_lines():
        match = FLAG_RE.match(line)
        if match:
            current = match.group(2)
            flags[current] = line[match.end():].strip()
            continue
        if current and line.strip():
            flags[current] += " " + line.strip()
    return flags


FLAGS = parse_help()
COLLECTORS = {
    name.split(".", 1)[1]
    for name in FLAGS
    if name.startswith("collector.") and "." not in name.split(".", 1)[1]
}
DEFAULT_ON = {
    name for name in COLLECTORS if "default: enabled" in FLAGS.get("collector." + name, "")
}
VERSION = re.search(r"node-exporter-([0-9.]+)-help", os.path.basename(FIXTURE)).group(1)

SAMPLES = {
    "cpu": ['node_cpu_seconds_total{cpu="0",mode="idle"} 1234.5'],
    "meminfo": [
        "node_memory_MemAvailable_bytes 8.0e+09",
        "node_memory_MemTotal_bytes 1.6e+10",
    ],
    "loadavg": ["node_load1 0.42"],
    "filesystem": [
        'node_filesystem_avail_bytes{device="/dev/sda1",fstype="ext4",mountpoint="/"} 5.0e+10',
        'node_filesystem_size_bytes{device="/dev/sda1",fstype="ext4",mountpoint="/"} 1.0e+11',
    ],
    "diskstats": ['node_disk_reads_completed_total{device="sda"} 42'],
    "netdev": ['node_network_receive_bytes_total{device="eth0"} 100'],
    "uname": ['node_uname_info{nodename="stub"} 1'],
    "time": ["node_boot_time_seconds 1.7e+09"],
    "os": ['node_os_info{id="ubuntu"} 1'],
}


def parse_args(argv):
    """Validate flags like kingpin and return the resulting collector set."""
    disable_defaults = False
    enabled, disabled = set(), set()
    for arg in argv:
        if not arg.startswith("--"):
            sys.exit("stub: unexpected argument %r" % arg)
        name, _, _value = arg[2:].partition("=")
        negated = name.startswith("no-")
        if negated:
            name = name[3:]
        if name not in FLAGS:
            sys.stderr.write(
                "node_exporter: error: unknown long flag '--%s', try --help\n"
                % arg[2:].split("=")[0]
            )
            sys.exit(1)
        if name == "collector.disable-defaults":
            disable_defaults = True
        elif name.startswith("collector.") and "." not in name.split(".", 1)[1]:
            (disabled if negated else enabled).add(name.split(".", 1)[1])
    return disable_defaults, enabled, disabled


# node_exporter 0.18.1 writes --version/--help to stderr, 1.3.0+ to stdout.
OUT = sys.stderr if VERSION.startswith("0.") else sys.stdout

argv = sys.argv[1:]
if argv == ["--version"]:
    print("node_exporter, version %s (branch: HEAD, revision: stub)" % VERSION, file=OUT)
    sys.exit(0)

disable_defaults, enabled, disabled = parse_args([a for a in argv if a != "--help"])
if "--help" in argv:
    OUT.write("\n".join(fixture_lines()) + "\n")
    sys.exit(0)

collectors = set() if disable_defaults else set(DEFAULT_ON)
collectors |= enabled
collectors -= disabled
if os.environ.get("STUB_FORCE_UNAME") == "1":
    collectors.add("uname")

with open(os.environ.get("STUB_ARGV_FILE", "/tmp/argv"), "w") as handle:
    handle.write("\n".join(argv) + "\n")

port = None
for arg in argv:
    if arg.startswith("--web.listen-address="):
        port = int(arg.split("=", 1)[1].rsplit(":", 1)[1])
if port is None:
    print("missing --web.listen-address", file=sys.stderr)
    sys.exit(1)

BODY = [
    "# HELP node_exporter_build_info Build info.",
    'node_exporter_build_info{version="%s"} 1' % VERSION,
]
for name in sorted(collectors):
    BODY.extend(SAMPLES.get(name, []))
PAYLOAD = ("\n".join(BODY) + "\n").encode()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/metrics":
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(PAYLOAD)))
        self.end_headers()
        self.wfile.write(PAYLOAD)

    def log_message(self, *args):
        pass


HTTPServer.allow_reuse_address = True
HTTPServer(("", port), Handler).serve_forever()
PY
chmod +x "$NODE_EXPORTER_BIN"

# ------------------------------------------------------------------ stubs --
cat > /usr/local/bin/apt-get <<'STUB'
#!/bin/bash
echo "apt-get $*" >> "${STUB_APT_LOG:-/tmp/apt.log}"
case "$1" in
  update) exit 0 ;;
  install)
    if [ "${STUB_APT_FAIL:-0}" = "1" ]; then
      echo "E: Unable to locate package prometheus-node-exporter" >&2
      exit 100
    fi
    ;;
esac
exit 0
STUB
cat > /usr/local/bin/dpkg-query <<STUB
#!/bin/bash
if [ -f "$pkg_flag" ]; then echo "install ok installed"; else echo "unknown ok not-installed"; fi
STUB
cat > /usr/local/bin/systemctl <<STUB
#!/bin/bash
DEFAULTS="\${NODE_EXPORTER_DEFAULTS_FILE:-/etc/default/prometheus-node-exporter}"
# Same shape as systemd's ARGS expansion: strip the surrounding quotes and
# split on whitespace, without running a shell over the value.
expand_args() { ARGS="\$(sed -n 's/^ARGS="//p' "\$DEFAULTS" | tail -1 | sed 's/"\$//')"; }
case "\$1" in
  daemon-reload|enable) : ;;
  restart)
    pkill -f "\$NODE_EXPORTER_BIN" 2>/dev/null
    sleep 0.2
    expand_args
    nohup "\$NODE_EXPORTER_BIN" \$ARGS >> /tmp/node-exporter.log 2>&1 &
    sleep 0.5
    ;;
  show)
    if [ -n "\${STUB_EXECSTART:-}" ]; then echo "\$STUB_EXECSTART"; exit 0; fi
    # systemd 245 on Ubuntu 20.04 returns the unexpanded unit template. The
    # installer must fall back to pgrep for the real process arguments.
    echo "{ path=\$NODE_EXPORTER_BIN ; argv[]=\$NODE_EXPORTER_BIN \\\$ARGS ; ignore_errors=no ; code=0 }"
    ;;
esac
exit 0
STUB
chmod +x /usr/local/bin/apt-get /usr/local/bin/dpkg-query /usr/local/bin/systemctl

# install_with <version> <log> [args...]
install_with() {
    version="$1"; log="$2"; shift 2
    pkill -f "$NODE_EXPORTER_BIN" 2>/dev/null
    sleep 0.2
    STUB_FIXTURE="$FIXTURES/node-exporter-$version-help.txt" \
        bash "$INSTALLER" "$@" > "$log" 2>&1
    return $?
}

args_line() { grep '^ARGS=' "$DEFAULTS" | tail -1; }

# ======================================================= Ubuntu 20.04 =======
section "Ubuntu 20.04 (node_exporter 0.18.1)"
mkdir -p "$(dirname "$DEFAULTS")"
cat > "$DEFAULTS" <<'CONF'
# Additional options that are passed to the Daemon.
ARGS="--collector.textfile.directory=/var/lib/prometheus/node-exporter"
CONF
touch "$pkg_flag"
if install_with 0.18.1 "$WORK/run-0.18.1.log"; then
    ok "安装退出码 0（生成的参数被该版本接受）"
else
    bad "安装失败"; tail -15 "$WORK/run-0.18.1.log" | sed 's/^/       /'
fi
ARGS=$(args_line)
assert_contains "黑名单形式（无 disable-defaults）" "$(cat "$WORK/run-0.18.1.log")" "deny-list form"
assert_contains "版本可从 stderr 解析（0.18.1 行为）" "$(cat "$WORK/run-0.18.1.log")" "Found node_exporter 0.18.1"
check "不使用 --collector.disable-defaults" "$(echo "$ARGS" | grep -c 'disable-defaults' || true)" "0"
assert_contains "旧 diskstats 参数名" "$ARGS" "--collector.diskstats.ignored-devices="
assert_contains "旧 filesystem 参数名" "$ARGS" "--collector.filesystem.ignored-mount-points="
check "不使用新参数名 device-exclude" "$(echo "$ARGS" | grep -c 'diskstats.device-exclude' || true)" "0"
check "不使用新参数名 mount-points-exclude" "$(echo "$ARGS" | grep -c 'filesystem.mount-points-exclude' || true)" "0"
assert_contains "显式关闭 uname" "$ARGS" "--no-collector.uname"
assert_contains "显式关闭 arp" "$ARGS" "--no-collector.arp"
for absent in nvme rapl softnet dmi fibrechannel powersupplyclass schedstat thermal_zone dz; do
    check "不带 0.18.1 不存在的 --no-collector.$absent" \
        "$(echo "$ARGS" | grep -oE -- '--no-collector\.[A-Za-z0-9_]+' | grep -Fxc -- "--no-collector.$absent" || true)" "0"
done
for c in cpu meminfo loadavg filesystem diskstats netdev; do
    # exact match: --no-collector.cpufreq / meminfo_numa must not count
    check "白名单 $c 未被关闭" \
        "$(echo "$ARGS" | grep -oE -- '--no-collector\.[A-Za-z0-9_]+' | grep -Fxc -- "--no-collector.$c" || true)" "0"
done
assert_contains "stat 不在白名单，旧版也要显式关闭" "$ARGS" "--no-collector.stat"
assert_contains "参数预检已执行" "$(cat "$WORK/run-0.18.1.log")" "Checking the generated arguments"
assert_contains "日志确认白名单生效" "$(cat "$WORK/run-0.18.1.log")" "allow-listed collectors are reporting"
assert_contains "实际运行参数包含旧 diskstats 名" "$(cat "$STUB_ARGV_FILE")" "--collector.diskstats.ignored-devices="
[ -f "$DEFAULTS.pre-monitoring.bak" ] && ok "旧 ARGS 已备份" || bad "备份缺失"
assert_contains "备份保留原参数" "$(cat "$DEFAULTS.pre-monitoring.bak")" "textfile.directory"

section "幂等重跑（0.18.1）"
BEFORE=$(md5sum "$DEFAULTS" | awk '{print $1}')
install_with 0.18.1 "$WORK/run-0.18.1b.log" || bad "幂等重跑失败"
check "内容不变" "$(md5sum "$DEFAULTS" | awk '{print $1}')" "$BEFORE"
assert_contains "识别为无需改动" "$(cat "$WORK/run-0.18.1b.log")" "already up to date"
check "备份只有一份" "$(ls "$WORK/etc" | grep -c 'pre-monitoring.bak')" "1"
check "ARGS 只有一行" "$(grep -c '^ARGS=' "$DEFAULTS")" "1"

# ======================================================= Ubuntu 22.04 =======
section "Ubuntu 22.04 (node_exporter 1.3.1)"
if install_with 1.3.1 "$WORK/run-1.3.1.log"; then
    ok "安装退出码 0"
else
    bad "安装失败"; tail -15 "$WORK/run-1.3.1.log" | sed 's/^/       /'
fi
ARGS=$(args_line)
assert_contains "白名单形式" "$(cat "$WORK/run-1.3.1.log")" "allow-list form"
assert_contains "使用 --collector.disable-defaults" "$ARGS" "--collector.disable-defaults"
assert_contains "1.3.1 仍是 ignored-devices" "$ARGS" "--collector.diskstats.ignored-devices="
assert_contains "1.3.1 已是 mount-points-exclude" "$ARGS" "--collector.filesystem.mount-points-exclude="
check "1.3.1 不生成黑名单" "$(echo "$ARGS" | grep -c -- '--no-collector' || true)" "0"
assert_contains "运行参数包含白名单" "$(cat "$STUB_ARGV_FILE")" "--collector.disable-defaults"

# ======================================================= Ubuntu 24.04 =======
section "Ubuntu 24.04 (node_exporter 1.7.0)"
if install_with 1.7.0 "$WORK/run-1.7.0.log"; then
    ok "安装退出码 0"
else
    bad "安装失败"; tail -15 "$WORK/run-1.7.0.log" | sed 's/^/       /'
fi
ARGS=$(args_line)
assert_contains "白名单形式" "$ARGS" "--collector.disable-defaults"
assert_contains "新 diskstats 参数名" "$ARGS" "--collector.diskstats.device-exclude="
assert_contains "新 filesystem 参数名" "$ARGS" "--collector.filesystem.mount-points-exclude="
assert_contains "diskstats 排除 loop/ram/zram" "$ARGS" "loop|ram|zram"
assert_contains "diskstats 排除分区" "$ARGS" "p?[0-9]+\$"
assert_contains "diskstats 排除 dm/md 重复设备" "$ARGS" "^(dm-|md|nbd|drbd)[0-9]+"
assert_contains "挂载点过滤排除 dev/proc/sys/run" "$ARGS" "^/(dev|proc|sys|run|snap|var/lib/(docker|containers|lxc|lxcfs))"
for c in cpu meminfo loadavg filesystem diskstats netdev; do
    assert_contains "启用 $c" "$ARGS" "--collector.$c"
done
check "stat 不再启用" "$(echo "$ARGS" | grep -c -- '--collector.stat' || true)" "0"
check "不生成黑名单" "$(echo "$ARGS" | grep -c -- '--no-collector' || true)" "0"
assert_contains "运行参数包含白名单" "$(cat "$STUB_ARGV_FILE")" "--collector.disable-defaults"
assert_contains "日志确认 LAN 可达" "$(cat "$WORK/run-1.7.0.log")" "reachable on the host address"

section "监听地址可覆盖"
install_with 1.7.0 "$WORK/run-port.log" --listen-address :9200 || bad "端口覆盖失败"
assert_contains "使用新端口" "$(args_line)" "--web.listen-address=:9200"

# ============================================ 假二进制拒绝未知参数 =========
# 回归保护：如果脚本再按某个版本硬编码参数名，这一步会像真机一样报
# "unknown long flag" 并让安装失败。
section "假二进制像真实 node_exporter 一样拒绝未知参数"
STUB_FIXTURE="$FIXTURES/node-exporter-0.18.1-help.txt" \
    "$NODE_EXPORTER_BIN" --no-collector.nvme --version > "$WORK/reject1.log" 2>&1
check "0.18.1 拒绝 --no-collector.nvme" "$?" "1"
assert_contains "报错与 kingpin 一致" "$(cat "$WORK/reject1.log")" "unknown long flag"
STUB_FIXTURE="$FIXTURES/node-exporter-0.18.1-help.txt" \
    "$NODE_EXPORTER_BIN" --collector.diskstats.device-exclude=x --version > "$WORK/reject2.log" 2>&1
check "0.18.1 拒绝新 diskstats 参数名" "$?" "1"
STUB_FIXTURE="$FIXTURES/node-exporter-1.7.0-help.txt" \
    "$NODE_EXPORTER_BIN" --collector.diskstats.ignored-devices=x --version > "$WORK/reject3.log" 2>&1
check "1.7.0 拒绝旧 diskstats 参数名" "$?" "1"

# ======================================================= 失败路径 ===========
section "失败路径：无法安装软件包"
rm -f "$pkg_flag"
BEFORE_FAIL=$(md5sum "$DEFAULTS" | awk '{print $1}')
STUB_APT_FAIL=1 STUB_FIXTURE="$FIXTURES/node-exporter-1.7.0-help.txt" \
    bash "$INSTALLER" > "$WORK/fail-apt.log" 2>&1
RC=$?
check "退出码非 0" "$([ "$RC" -ne 0 ] && echo yes || echo no)" "yes"
assert_contains "提示启用 universe" "$(cat "$WORK/fail-apt.log")" "universe"
assert_contains "说明了原因" "$(cat "$WORK/fail-apt.log")" "Unable to locate package"
check "失败时不改配置" "$(md5sum "$DEFAULTS" | awk '{print $1}')" "$BEFORE_FAIL"

section "失败路径：进程参数与配置不一致"
touch "$pkg_flag"
STUB_FIXTURE="$FIXTURES/node-exporter-1.7.0-help.txt" \
STUB_EXECSTART="{ argv[]=/usr/bin/prometheus-node-exporter --web.listen-address=:9101 }" \
    bash "$INSTALLER" > "$WORK/fail-args.log" 2>&1
RC=$?
check "退出码非 0" "$([ "$RC" -ne 0 ] && echo yes || echo no)" "yes"
assert_contains "指出了参数不一致" "$(cat "$WORK/fail-args.log")" "does not use --web.listen-address"

section "失败路径：白名单没有真正生效"
STUB_FIXTURE="$FIXTURES/node-exporter-1.7.0-help.txt" STUB_FORCE_UNAME=1 \
    bash "$INSTALLER" > "$WORK/fail-uname.log" 2>&1
RC=$?
check "退出码非 0" "$([ "$RC" -ne 0 ] && echo yes || echo no)" "yes"
assert_contains "指出了多余 collector" "$(cat "$WORK/fail-uname.log")" "node_uname_info is still exported"

section "参数处理"
bash "$INSTALLER" --bogus > "$WORK/arg.log" 2>&1
check "未知参数退出码" "$?" "2"
bash "$INSTALLER" --listen-address > "$WORK/arg2.log" 2>&1
[ "$?" -ne 0 ] && ok "--listen-address 缺值时失败退出" || bad "--listen-address 缺值未失败"

section "单文件安装器 remote-node-install.sh：粘贴到交互式 bash 也能装"
if [ -f /remote-node-install.sh ]; then
    if STUB_FIXTURE="$FIXTURES/node-exporter-1.7.0-help.txt" \
        bash -is -- --listen-address :9200 < /remote-node-install.sh > "$WORK/paste.log" 2>&1; then
        ok "粘贴式安装退出码 0"
    else
        bad "粘贴式安装失败"; tail -15 "$WORK/paste.log" | sed 's/^/       /'
    fi
    assert_contains "参数穿透到安装器" "$(args_line)" "--web.listen-address=:9200"
    assert_contains "安装完成" "$(cat "$WORK/paste.log")" "Done: node_exporter 1.7.0 on :9200"
    check "临时目录已清理" "$(ls -d /tmp/node-exporter-install.* 2>/dev/null | wc -l)" "0"
else
    skip "remote-node-install.sh 未挂载，跳过"
fi

finish
