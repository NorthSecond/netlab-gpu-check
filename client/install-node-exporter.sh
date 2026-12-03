#!/bin/bash
# Install node_exporter on one GPU node, from the Ubuntu distribution package.
#
# Usage:
#   sudo bash install-node-exporter.sh                      # listen on :9100
#   sudo bash install-node-exporter.sh --listen-address :9200
#
# Why the distribution package instead of the upstream tarball: it is tracked by
# apt (security updates, removal), ships a systemd unit and a
# /etc/default/prometheus-node-exporter file for the arguments. The trade-off is
# that the packaged version differs per Ubuntu release - and so do the flag
# names, which is why nothing is hardcoded per version here. Everything is
# looked up in the binary's own --help output:
#
#                          focal 0.18.1   jammy 1.3.1   noble 1.7.0
#   --collector.disable-defaults   no           yes           yes
#   diskstats device filter   ignored-devices  ignored-devices  device-exclude
#   filesystem mount filter  ignored-mount-points  mount-points-exclude  (same)
#
#   * when --collector.disable-defaults exists the allow-list is expressed
#     positively (--collector.<name> only);
#   * otherwise every collector that the *installed binary* reports in --help is
#     disabled explicitly, except the allow-listed ones. Emitting a flag the
#     binary does not know would make node_exporter exit with
#     "unknown long flag" and the service would never start, so the flag set is
#     validated with a dry run before anything is written.
#
# Idempotent: re-running rewrites the same arguments, keeps any pre-existing
# ARGS in <defaults>.pre-monitoring.bak and restarts the service.
#
# This script does *not* touch the firewall. Restrict :9100 to the Prometheus
# host / management network with your existing firewall, security group or
# listen address.
set -euo pipefail

PACKAGE="prometheus-node-exporter"
LISTEN_ADDR=":9100"

# Overridable so the installer can be exercised in a container / CI without
# touching the real paths. Production uses the defaults.
DEFAULTS_FILE="${NODE_EXPORTER_DEFAULTS_FILE:-/etc/default/prometheus-node-exporter}"
BIN="${NODE_EXPORTER_BIN:-/usr/bin/prometheus-node-exporter}"
NO_SYSTEMD="${NODE_EXPORTER_NO_SYSTEMD:-0}"
BACKUP="${DEFAULTS_FILE}.pre-monitoring.bak"
MARK_BEGIN="# >>> gpu-cluster monitoring (managed block: install-node-exporter.sh)"
MARK_END="# <<< gpu-cluster monitoring"

# Only these collectors are enabled. Everything else (uname, os, time, arp,
# bonding, nfs, stat, ...) is noise for "is the node the bottleneck": nothing
# in the dashboards or alert rules reads it, so it would only add series.
COLLECTORS="cpu meminfo loadavg filesystem diskstats netdev"

# Replaced/renamed flags, newest first. The first one the binary knows about is
# used; if none is available the filter is skipped (with a warning) instead of
# handing the binary a flag it rejects.
DISKSTATS_FILTER_FLAGS="collector.diskstats.device-exclude collector.diskstats.ignored-devices"
FILESYSTEM_FILTER_FLAGS="collector.filesystem.mount-points-exclude collector.filesystem.ignored-mount-points"

# diskstats: keep whole physical disks only. loop/ram/zram/fd/sr are never data,
# partitions and md/dm devices duplicate the throughput of the disk(s) below
# them (md0 + sda + sdb would draw the same I/O three times).
DISK_EXCLUDE='^(loop|ram|zram|fd|sr)[0-9]+|^(dm-|md|nbd|drbd)[0-9]+|^(sd[a-z]|hd[a-z]|vd[a-z]|xvd[a-z]|mmcblk[0-9]+|nvme[0-9]+n[0-9]+)p?[0-9]+$'
# filesystem: keep real mounts only (dev/proc/sys/run and container runtime
# mounts - docker, lxc rootfs filesystems, lxcfs - are not node capacity).
MOUNT_EXCLUDE='^/(dev|proc|sys|run|snap|var/lib/(docker|containers|lxc|lxcfs))($|/)'

die() {
    echo "error: $*" >&2
    exit 1
}

while [ $# -gt 0 ]; do
    case "$1" in
        --listen-address)
            LISTEN_ADDR="${2:?--listen-address requires a value}"
            shift 2
            ;;
        -h|--help)
            sed -n '2,/^set -euo/p' "$0" | grep '^#' | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        *)
            echo "error: unknown argument: $1" >&2
            exit 2
            ;;
    esac
done

[ "$(id -u)" -eq 0 ] || die "must run as root (use sudo)"
command -v apt-get >/dev/null 2>&1 || die "apt-get not found; this installer supports Debian/Ubuntu only"

# --------------------------------------------------------------- package ----
package_installed() {
    dpkg-query -W -f='${Status}' "$PACKAGE" 2>/dev/null | grep -q "install ok installed"
}

PACKAGE_PREEXISTING=0
if package_installed; then
    PACKAGE_PREEXISTING=1
    echo "==> ${PACKAGE} is already installed"
else
    echo "==> Installing ${PACKAGE}"
    apt-get update -qq || die "apt-get update failed"
    if ! apt-get install -y --no-install-recommends "$PACKAGE"; then
        echo "==> ${PACKAGE} not available, enabling the universe component"
        if command -v add-apt-repository >/dev/null 2>&1; then
            add-apt-repository -y universe
        elif [ -f /etc/apt/sources.list.d/ubuntu.sources ]; then
            sed -i -E '/^Components:/{/universe/!s/$/ universe/}' /etc/apt/sources.list.d/ubuntu.sources
        else
            die "${PACKAGE} is not installable and the universe component could not be enabled automatically.
         Enable it manually (e.g. add 'universe' to /etc/apt/sources.list) and re-run."
        fi
        apt-get update -qq || die "apt-get update failed after enabling universe"
        apt-get install -y --no-install-recommends "$PACKAGE" \
            || die "${PACKAGE} install failed after enabling universe"
    fi
fi

[ -x "$BIN" ] || die "${BIN} is not executable after installing ${PACKAGE}"

# ------------------------------------------------------- version and flags ----
# 2>&1: node_exporter 0.18.1 (Ubuntu 20.04) prints --version (and --help) to
# stderr, 1.3.0+ to stdout. Both must be parsed.
VERSION="$("$BIN" --version 2>&1 | sed -n 's/.*version \([0-9][0-9.]*\).*/\1/p' | head -1)"
if [ -z "$VERSION" ]; then
    VERSION="$(dpkg-query -W -f='${Version}' "$PACKAGE" 2>/dev/null | sed -n 's/^\([0-9][0-9.]*\).*/\1/p')"
fi
[ -n "$VERSION" ] || die "could not determine the ${PACKAGE} version"
echo "==> Found node_exporter ${VERSION} at ${BIN}"

# Long flag names from --help, normalised: the "--" and the "--[no-]" marker of
# kingpin (>=1.5 prints "--[no-]collector.arp") are stripped, "=default" too.
HELP_FLAGS="$("$BIN" --help 2>&1 \
    | sed -nE 's/^[[:space:]]*(-[a-zA-Z0-9], )?--(\[no-\])?([a-zA-Z0-9._-]+)([[:space:]]{2,}.*|=.*|$)/\3/p' \
    | sort -u)"
[ -n "$HELP_FLAGS" ] || die "could not read the flag list from ${BIN} --help"

has_flag() {
    printf '%s\n' "$HELP_FLAGS" | grep -Fxq -- "$1"
}

pick_flag() {
    local candidate
    for candidate in $1; do
        if has_flag "$candidate"; then
            printf '%s' "$candidate"
            return 0
        fi
    done
    return 1
}

DISKSTATS_FILTER_FLAG="$(pick_flag "$DISKSTATS_FILTER_FLAGS" || true)"
FILESYSTEM_FILTER_FLAG="$(pick_flag "$FILESYSTEM_FILTER_FLAGS" || true)"
[ -n "$DISKSTATS_FILTER_FLAG" ] \
    || echo "    warning: no diskstats device filter flag in this build; diskstats is unfiltered" >&2
[ -n "$FILESYSTEM_FILTER_FLAG" ] \
    || echo "    warning: no filesystem mount-point filter flag in this build; mounts are unfiltered" >&2

# Collector names this binary knows, e.g. "arp", "cpu" (suffix flags such as
# "arp.netlink" are not collectors and are filtered out by the anchored match).
VERSION_COLLECTORS="$(printf '%s\n' "$HELP_FLAGS" | sed -nE 's/^collector\.([a-zA-Z0-9_]+)$/\1/p')"
[ -n "$VERSION_COLLECTORS" ] || die "could not find any --collector.<name> flag in ${BIN} --help"

SUPPORTS_DISABLE_DEFAULTS=0
if has_flag collector.disable-defaults; then
    SUPPORTS_DISABLE_DEFAULTS=1
    echo "    using the allow-list form (--collector.disable-defaults is supported)"
else
    echo "    using the explicit deny-list form (--collector.disable-defaults is not supported)"
fi
echo "    diskstats device filter: --${DISKSTATS_FILTER_FLAG:-<none>}"
echo "    filesystem mount filter: --${FILESYSTEM_FILTER_FLAG:-<none>}"

# ----------------------------------------------------------------- flags ----
build_args() {
    # No inner quoting: the value is inside ARGS="..." and reaches the process
    # through systemd's $ARGS word splitting, which does not run a shell. The
    # regexes contain no whitespace, so no further quoting is needed.
    local args="--web.listen-address=${LISTEN_ADDR}" collector
    if [ -n "$DISKSTATS_FILTER_FLAG" ]; then
        args="$args --${DISKSTATS_FILTER_FLAG}=${DISK_EXCLUDE}"
    fi
    if [ -n "$FILESYSTEM_FILTER_FLAG" ]; then
        args="$args --${FILESYSTEM_FILTER_FLAG}=${MOUNT_EXCLUDE}"
    fi
    if [ "$SUPPORTS_DISABLE_DEFAULTS" = 1 ]; then
        args="$args --collector.disable-defaults"
        for collector in $COLLECTORS; do
            if ! has_flag "collector.${collector}"; then
                echo "    warning: collector ${collector} does not exist in ${VERSION}" >&2
                continue
            fi
            args="$args --collector.${collector}"
        done
    else
        # No allow-list switch: disable every collector this binary knows about
        # except the allow-listed ones. Only flags the binary reports in --help
        # are emitted, otherwise it would refuse to start.
        for collector in $VERSION_COLLECTORS; do
            case " $COLLECTORS " in
                *" $collector "*) continue ;;
            esac
            args="$args --no-collector.${collector}"
        done
    fi
    printf '%s' "$args"
}

ARGS_VALUE="$(build_args)"

# Fail fast, with the binary's own message, instead of dropping a bad ARGS into
# the unit and discovering it as a restart loop. `--help` makes kingpin parse
# (and therefore validate) the flags without starting a server.
echo "==> Checking the generated arguments against ${BIN}"
if ! ( set -f; "$BIN" $ARGS_VALUE --help >/dev/null 2>&1 ); then
    REASON="$( set -f; "$BIN" $ARGS_VALUE --help 2>&1 >/dev/null | head -2 | tr '\n' ' ' )"
    die "${BIN} rejected the generated arguments: ${REASON}"
fi

# ----------------------------------------------------------- defaults file --
install -d -m 0755 "$(dirname "$DEFAULTS_FILE")"

# Keep whatever an operator put there before, minus our own block and any ARGS
# line (ours is written last, so it wins).
OTHER_CONTENT=""
if [ -f "$DEFAULTS_FILE" ]; then
    OTHER_CONTENT="$(awk -v begin="$MARK_BEGIN" -v end="$MARK_END" '
        $0 == begin { skip = 1; next }
        $0 == end { skip = 0; next }
        skip { next }
        /^[[:space:]]*ARGS=/ { next }
        { print }
    ' "$DEFAULTS_FILE")"
    EXISTING_ARGS="$(grep -E '^[[:space:]]*ARGS=' "$DEFAULTS_FILE" || true)"
    if [ -n "$EXISTING_ARGS" ] && [ "$EXISTING_ARGS" != "ARGS=\"\"" ] && [ "$EXISTING_ARGS" != "ARGS=''" ]; then
        # Never destroy an ARGS we did not write without leaving a copy behind.
        if [ ! -f "$BACKUP" ]; then
            cp -p "$DEFAULTS_FILE" "$BACKUP"
            echo "==> Backed up the previous ARGS to ${BACKUP}"
        else
            echo "==> Previous ARGS backup already present at ${BACKUP}"
        fi
    fi
fi

NEW_CONTENT="$OTHER_CONTENT
${MARK_BEGIN}
# Generated for node_exporter ${VERSION}. Re-run install-node-exporter.sh after
# upgrading the package: the flag set differs between versions.
ARGS=\"${ARGS_VALUE}\"
${MARK_END}"

if [ -f "$DEFAULTS_FILE" ] && [ "$(cat "$DEFAULTS_FILE")" = "$(printf '%s' "$NEW_CONTENT")" ]; then
    echo "==> ${DEFAULTS_FILE} already up to date"
else
    printf '%s\n' "$NEW_CONTENT" > "$DEFAULTS_FILE"
    chmod 0644 "$DEFAULTS_FILE"
    echo "==> Wrote ${DEFAULTS_FILE}"
fi

# ------------------------------------------------------------- (re)start ----
if [ "$NO_SYSTEMD" = "1" ]; then
    echo "    NODE_EXPORTER_NO_SYSTEMD=1: config written, systemd left untouched"
else
    systemctl daemon-reload
    systemctl enable "$PACKAGE" >/dev/null 2>&1 || true
    systemctl restart "$PACKAGE"
fi

# -------------------------------------------------------- verification -----
echo "==> Verifying the running process"
PROC_ARGS=""
if [ "$NO_SYSTEMD" != "1" ] && command -v systemctl >/dev/null 2>&1; then
    PROC_ARGS="$(systemctl show -p ExecStart --value "$PACKAGE" 2>/dev/null || true)"
fi
# systemd 245 (Ubuntu 20.04) reports ExecStart as
# "argv[]=... $ARGS" instead of the expanded arguments. That is the unit
# template, not the running process; read /proc via pgrep instead of rejecting
# a healthy service because the literal string $ARGS lacks our flags.
case "$PROC_ARGS" in
    *'$ARGS'*) PROC_ARGS="" ;;
esac
if [ -z "$PROC_ARGS" ] && command -v pgrep >/dev/null 2>&1; then
    PROC_ARGS="$(pgrep -a -f 'prometheus-node-exporter' 2>/dev/null || true)"
fi
if [ -n "$PROC_ARGS" ]; then
    case "$PROC_ARGS" in
        *"--web.listen-address=${LISTEN_ADDR}"*) ;;
        *) die "running process does not use --web.listen-address=${LISTEN_ADDR}: ${PROC_ARGS}" ;;
    esac
    case "$PROC_ARGS" in
        *--no-collector.uname*|*--collector.disable-defaults*) ;;
        *) die "running process does not look like it applies the collector allow-list: ${PROC_ARGS}" ;;
    esac
    echo "    process arguments match the generated configuration"
else
    echo "    warning: could not read the running process arguments" >&2
fi

http_contains() {
    local url="$1"
    shift
    local body
    if command -v curl >/dev/null 2>&1; then
        body="$(curl -fsS --max-time 5 "$url" 2>/dev/null || true)"
    elif command -v python3 >/dev/null 2>&1; then
        body="$(python3 - "$url" <<'PY' 2>/dev/null || true
import sys
import urllib.request
try:
    print(urllib.request.urlopen(sys.argv[1], timeout=5).read().decode("utf-8", "replace"))
except Exception:
    pass
PY
)"
    else
        die "neither curl nor python3 is available for the HTTP check"
    fi
    [ -n "$body" ] || return 1
    local needle
    for needle in "$@"; do
        case "$body" in
            *"$needle"*) ;;
            *) echo "    missing metric: ${needle}" >&2; return 1 ;;
        esac
    done
    return 0
}

echo "==> Verifying metrics on 127.0.0.1${LISTEN_ADDR}"
for _ in $(seq 1 30); do
    if http_contains "http://127.0.0.1${LISTEN_ADDR}/metrics" \
        "node_cpu_seconds_total" "node_memory_MemAvailable_bytes" "node_load1" \
        "node_filesystem_avail_bytes" "node_disk_reads_completed_total" \
        "node_network_receive_bytes_total"; then
        echo "    allow-listed collectors are reporting"
        break
    fi
    sleep 1
done
http_contains "http://127.0.0.1${LISTEN_ADDR}/metrics" \
    "node_cpu_seconds_total" "node_memory_MemAvailable_bytes" "node_load1" \
    "node_filesystem_avail_bytes" "node_disk_reads_completed_total" \
    "node_network_receive_bytes_total" \
    || die "node_exporter is not serving the allow-listed metrics on ${LISTEN_ADDR}"

# Collectors outside the allow-list must really be off, otherwise the node job
# quietly doubles the series count.
if http_contains "http://127.0.0.1${LISTEN_ADDR}/metrics" "node_uname_info"; then
    die "collector allow-list is not in effect: node_uname_info is still exported"
fi

# ------------------------------------------------------------- LAN check ----
LAN_IP=""
if command -v ip >/dev/null 2>&1; then
    LAN_IP="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i = 1; i <= NF; i++) if ($i == "src") {print $(i + 1); exit}}')"
fi
if [ -z "$LAN_IP" ] && command -v hostname >/dev/null 2>&1; then
    LAN_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
fi
if [ -n "$LAN_IP" ]; then
    echo "==> Verifying metrics on ${LAN_IP}${LISTEN_ADDR}"
    http_contains "http://${LAN_IP}${LISTEN_ADDR}/metrics" "node_cpu_seconds_total" \
        || die "node_exporter is not reachable on ${LAN_IP}${LISTEN_ADDR} (bind address / firewall?)"
    echo "    reachable on the host address"
else
    echo "    warning: could not determine the host LAN address; skipped that check" >&2
fi

echo "==> Done: node_exporter ${VERSION} on ${LISTEN_ADDR}"
if [ "$PACKAGE_PREEXISTING" -eq 1 ]; then
    echo "    ${PACKAGE} was already installed before this run; keep it on rollback:"
else
    echo "    ${PACKAGE} was installed by this run; rollback may remove it:"
fi
if [ -f "$BACKUP" ]; then
    echo "      cp -p ${BACKUP} ${DEFAULTS_FILE}   # restore the previous ARGS"
fi
echo "      systemctl restart ${PACKAGE}"
echo "    Remember to remove the node-nodes target if this node is decommissioned."
