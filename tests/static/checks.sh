#!/bin/bash
# Static checks: nothing here starts a service or touches the running stack.
#
# Catches the failure modes that have actually bitten this repo: a stale
# remote-install.sh, an invalid prometheus/compose config, unparseable
# provisioning files, and internal IPs or webhook tokens leaking into a public
# repository.
set -u
SUITE_NAME="static"
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
# shellcheck source=/dev/null
. "$REPO/tests/common.sh"

cd "$REPO" || exit 2

section "remote-install.sh 与 client/ 未分叉"
if [ -x "$REPO/scripts/check-embedded.sh" ]; then
    if "$REPO/scripts/check-embedded.sh" >/dev/null 2>&1; then
        ok "embedded copies up to date"
    else
        bad "remote-install.sh is stale" "run scripts/embed-client.sh"
    fi
else
    bad "scripts/check-embedded.sh missing"
fi

section "配置可解析"
if command -v python3 >/dev/null 2>&1; then
    if python3 - "$REPO" <<'PY'
import glob
import json
import sys

import yaml

repo = sys.argv[1]
errors = []
for path in glob.glob("%s/server/grafana/provisioning/**/*.yml" % repo, recursive=True):
    try:
        yaml.safe_load(open(path))
    except Exception as exc:  # noqa: BLE001
        errors.append("%s: %s" % (path, exc))
for path in glob.glob("%s/server/grafana/provisioning/dashboards/*/*.json" % repo):
    try:
        json.load(open(path))
    except Exception as exc:  # noqa: BLE001
        errors.append("%s: %s" % (path, exc))
for path in ("%s/server/prometheus.yml" % repo, "%s/server/docker-compose.yml" % repo):
    try:
        yaml.safe_load(open(path))
    except Exception as exc:  # noqa: BLE001
        errors.append("%s: %s" % (path, exc))

# --- Prometheus job/target split ------------------------------------------
prom = yaml.safe_load(open("%s/server/prometheus.yml" % repo)) or {}
if "rule_files" in prom:
    errors.append("prometheus.yml must not load rule files (core stage)")
jobs = {job.get("job_name"): job for job in prom.get("scrape_configs", [])}
if set(jobs) != {"gpu-nodes", "node-nodes"}:
    errors.append("scrape_configs must be exactly gpu-nodes + node-nodes, got %s" % sorted(jobs))
else:
    gpu_files = (jobs["gpu-nodes"].get("file_sd_configs") or [{}])[0].get("files") or []
    node_files = (jobs["node-nodes"].get("file_sd_configs") or [{}])[0].get("files") or []
    if gpu_files != ["/etc/prometheus/targets/gpu-nodes.json"]:
        errors.append("gpu-nodes must scrape only gpu-nodes.json, got %s" % gpu_files)
    if node_files != ["/etc/prometheus/targets/node-nodes.json"]:
        errors.append("node-nodes must scrape only node-nodes.json, got %s" % node_files)
    if jobs["gpu-nodes"].get("scrape_interval") != "20s":
        errors.append("gpu-nodes scrape_interval must be 20s")
    if jobs["node-nodes"].get("scrape_interval") != "60s":
        errors.append("node-nodes scrape_interval must be 60s")

# --- target examples -------------------------------------------------------
def load_targets(name):
    path = "%s/server/%s" % (repo, name)
    try:
        return json.load(open(path)), None
    except Exception as exc:  # noqa: BLE001
        return None, "%s: %s" % (name, exc)


def ports(entries):
    return sorted({t.rsplit(":", 1)[-1] for e in entries for t in e.get("targets", [])})


gpu_example, err = load_targets("targets.json.example")
if err:
    errors.append(err)
else:
    if ports(gpu_example) != ["9745"]:
        errors.append("targets.json.example must only contain :9745 GPU targets, got %s" % ports(gpu_example))
node_example, err = load_targets("node-targets.json.example")
if err:
    errors.append(err)
else:
    if ports(node_example) != ["9100"]:
        errors.append("node-targets.json.example must only contain :9100 targets, got %s" % ports(node_example))
if gpu_example and node_example:
    gpu_nodes = sorted(e.get("labels", {}).get("node") for e in gpu_example)
    node_nodes = sorted(e.get("labels", {}).get("node") for e in node_example)
    if gpu_nodes != node_nodes:
        errors.append(
            "gpu and node targets must use the same node labels, got %s vs %s"
            % (gpu_nodes, node_nodes)
        )
    if any(e.get("labels") is None for e in node_example):
        errors.append("node-targets.json.example entries need a node label")

# --- Public dashboard stays untouched --------------------------------------
pub = json.load(open("%s/server/grafana/provisioning/dashboards/public/gpu-public.json" % repo))
pub_exprs = " ".join(
    target.get("expr", "")
    for panel in pub.get("panels", [])
    for target in panel.get("targets", [])
)
for forbidden in ("node_cpu", "node_memory", "node_disk", "node_network",
                  "gpu_power_limit_watts", "gpu_violation_seconds_total",
                  "gpu_container_", "gpu_process_cpu_cores", "gpu_xid_"):
    if forbidden in pub_exprs:
        errors.append("public dashboard must stay unchanged, found %r" % forbidden)
if pub.get("uid") != "gpu-public-v1":
    errors.append("public dashboard uid changed: %r" % pub.get("uid"))

# --- Node Detail: the variable must work before node_exporter is deployed ----
nd = json.load(open("%s/server/grafana/provisioning/dashboards/admin/node-detail.json" % repo))
nd_var = next((v for v in nd["templating"]["list"] if v.get("name") == "node"), {})
if nd_var.get("query", {}).get("query") != "label_values(gpu_info, node)":
    errors.append("node-detail node variable must use gpu_info, not a node_exporter metric")
nd_panels = {p.get("title"): p for p in nd["panels"] if p.get("title")}
visible = nd_panels.get("GPUs Visible", {})
if len(visible.get("targets", [])) != 1:
    errors.append("GPUs Visible must show only one aggregated gpu_count stat")
for target in visible.get("targets", []):
    if not target.get("expr", "").startswith("sum("):
        errors.append("GPUs Visible stats must aggregate across the selected nodes")
for title in ("GPU Utilization by Card", "GPU Memory by Card", "GPU Temperature",
              "GPU Power vs Limit"):
    for target in nd_panels.get(title, {}).get("targets", []):
        if "gpu_up" not in target.get("expr", ""):
            errors.append("%s must filter vanished GPUs with gpu_up == 1" % title)
        if "{{node}}" not in target.get("legendFormat", ""):
            errors.append("%s legends must include the node label" % title)
for title in ("GPU Processes", "Containers"):
    panel = nd_panels.get(title, {})
    for target in panel.get("targets", []):
        if target.get("format") != "table" or not target.get("instant"):
            errors.append("%s targets must be instant table queries" % title)
    organize = [t for t in panel.get("transformations", []) if t.get("id") == "organize"]
    if not organize or not organize[0]["options"]["excludeByName"].get("__name__"):
        errors.append("%s must exclude __name__ before merging metric frames" % title)
# node-nodes scrapes once a minute; a one-minute rate window often contains
# fewer than two samples and renders as No data, so node rates use 2m.
for panel in nd["panels"]:
    for target in panel.get("targets", []):
        expr = target.get("expr", "")
        if "node_" in expr and "rate(" in expr and "[2m]" not in expr:
            errors.append("node rate in %s must use a 2m window" % panel.get("title"))

# --- GPU Overview: merge container rows by identity, not by metric name -------
ov = json.load(open("%s/server/grafana/provisioning/dashboards/admin/gpu-overview.json" % repo))
ov_panels = {p.get("title"): p for p in ov["panels"] if p.get("title")}
ranking = ov_panels.get("All Users Ranking", {})
for target in ranking.get("targets", []):
    if "max by (node, container)" not in target.get("expr", ""):
        errors.append("All Users Ranking must aggregate by node/container before Merge")
nodes = ov_panels.get("Nodes Overview", {})
for target in nodes.get("targets", []):
    expr = target.get("expr", "")
    if "node_" in expr and "rate(" in expr and "[2m]" not in expr:
        errors.append("Nodes Overview node rates must use a 2m window")
organize = [t for t in nodes.get("transformations", []) if t.get("id") == "organize"]
if not organize or not all(organize[0]["options"]["excludeByName"].get(k) for k in ("job", "instance")):
    errors.append("Nodes Overview must exclude the empty job/instance columns")
for title in ("Nodes Overview", "Active Processes"):
    if ov_panels.get(title, {}).get("gridPos", {}).get("h", 0) < 12:
        errors.append("%s must reserve enough height for the node/process tables" % title)

print("\n".join(errors))
sys.exit(1 if errors else 0)
PY
    then
        ok "provisioning / prometheus / compose YAML+JSON 均可解析"
    else
        bad "有配置文件无法解析"
    fi
    python3 -m py_compile client/exporter.py 2>/dev/null \
        && ok "client/exporter.py 编译通过" || bad "client/exporter.py 语法错误"
    python3 -m py_compile server/feishu-relay/relay.py 2>/dev/null \
        && ok "server/feishu-relay/relay.py 编译通过" || bad "relay.py 语法错误"
    for f in tests/exporter/unit_test.py tests/monitoring/mock_exporter.py \
        tests/monitoring/monitoring_test.py tests/grafana/folder_acl_test.py \
        server/grafana/folder-acl.py; do
        python3 -m py_compile "$f" 2>/dev/null && ok "$f 编译通过" || bad "$f 语法错误"
    done
else
    skip "python3 不可用，跳过解析检查"
fi

section "shell 语法"
for f in client/*.sh remote-install.sh scripts/*.sh tests/run-all.sh tests/static/checks.sh \
    tests/exporter/verify.sh tests/install/install_test.sh; do
    [ -f "$f" ] || continue
    bash -n "$f" && ok "$f" || bad "$f syntax"
done
sh -n tests/proxy/proxy_test.sh && ok "tests/proxy/proxy_test.sh" || bad "proxy_test.sh syntax"
sh -n tests/install/install_test.sh && ok "tests/install/install_test.sh" || bad "install_test.sh syntax"
sh -n tests/install/node_exporter_test.sh && ok "tests/install/node_exporter_test.sh" || bad "node_exporter_test.sh syntax"

section "prometheus 配置（需要 docker，可选）"
if command -v docker >/dev/null 2>&1 && docker image inspect prom/prometheus:v3.11.3 >/dev/null 2>&1; then
    # Both file_sd files must exist, otherwise promtool only warns and we would
    # not notice a typo in the job/file wiring.
    TGT="$(mktemp -d)"
    # prom/prometheus runs as nobody, so the temporary dir must be traversable
    # (mktemp -d creates it 0700 for the current user).
    chmod 0755 "$TGT"
    cp "$REPO/server/targets.json.example" "$TGT/gpu-nodes.json"
    cp "$REPO/server/node-targets.json.example" "$TGT/node-nodes.json"
    chmod 0644 "$TGT"/*.json
    out=$(docker run --rm \
        -v "$REPO/server/prometheus.yml:/tmp/p.yml:ro" \
        -v "$TGT:/etc/prometheus/targets:ro" \
        --entrypoint /bin/promtool prom/prometheus:v3.11.3 check config /tmp/p.yml 2>&1)
    rm -rf "$TGT"
    case "$out" in
        *WARNING*|*ERROR*) bad "promtool 校验有告警" "$(echo "$out" | tail -2)" ;;
        *SUCCESS*) ok "promtool check config" ;;
        *) bad "promtool 校验失败" "$(echo "$out" | tail -2)" ;;
    esac
else
    skip "prom/prometheus:v3.11.3 镜像不可用，跳过 promtool"
fi

section "仓库内不得出现凭据或内网地址"
SECRET_PATTERN='trigger-webhook/[a-f0-9]{16,}|open-apis/bot/v2/hook/[A-Za-z0-9-]{10,}|172\.18\.[0-9]+\.[0-9]+'
HITS=$(git ls-files -z 2>/dev/null | xargs -0 grep -lnE "$SECRET_PATTERN" 2>/dev/null)
if [ -z "$HITS" ]; then
    ok "无 webhook token / 内网 IP"
else
    bad "发现疑似敏感内容" "$(echo "$HITS" | tr '\n' ' ')"
fi

section "不应被提交的运行时文件"
for f in server/.env server/targets.json server/node-targets.json \
    server/targets.d/gpu-nodes.json server/targets.d/node-nodes.json; do
    if [ -e "$f" ]; then
        if git check-ignore -q "$f"; then ok "$f 已被 gitignore"; else bad "$f 未被忽略"; fi
    else
        skip "$f 不存在（未部署）"
    fi
done
for f in server/targets.json.example server/node-targets.json.example server/.env.example; do
    if git check-ignore -q "$f"; then bad "$f 被误忽略（模板必须提交）"; else ok "$f 会被提交"; fi
done

finish
