#!/usr/bin/env python3
"""Grafana -> Prometheus -> relay -> mock Feishu, end to end.

Everything runs in containers on a private docker network with a *controllable*
fake exporter (tests/monitoring/mock_exporter.py); nothing here touches a real
node, a real Feishu bot or the deployed stack.

What it checks:
  * the provisioned alert rules and dashboards load, with the expected UIDs,
    noDataState, labels and annotations;
  * every dashboard panel expression is a valid PromQL query that returns data
    for the fake node (no silent "query error" panels);
  * the alert expressions really select the broken card / node and really stop
    selecting it again after recovery;
  * a firing alert reaches the relay and the mock Feishu endpoint, and the
    resolved notification arrives too.

Requirements: docker, python3 (stdlib only). The containers are
prom/prometheus, grafana/grafana and python:3.11-slim.
"""

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
PROVISIONING = os.path.join(REPO, "server", "grafana", "provisioning")
PROM_YML = os.path.join(REPO, "server", "prometheus.yml")
RELAY = os.path.join(REPO, "server", "feishu-relay", "relay.py")
RULES_YML = os.path.join(PROVISIONING, "alerting", "rules.yml")
ADMIN_DASH = os.path.join(PROVISIONING, "dashboards", "admin")

PROM_IMAGE = os.environ.get("PROMETHEUS_IMAGE", "prom/prometheus:v3.11.3")
GRAFANA_IMAGE = os.environ.get("GRAFANA_IMAGE", "grafana/grafana:13.0.1")
PYTHON_IMAGE = os.environ.get("PYTHON_IMAGE", "python:3.11-slim")

PASS = 0
FAIL = 0
SKIP = 0


def ok(name):
    global PASS
    PASS += 1
    print("  PASS  %s" % name, flush=True)


def bad(name, detail=""):
    global FAIL
    FAIL += 1
    print("  FAIL  %s  %s" % (name, detail), flush=True)


def check(name, condition, detail=""):
    if condition:
        ok(name)
    else:
        bad(name, str(detail))


def section(title):
    print("\n== %s " % title, flush=True)


def run(cmd, **kwargs):
    return subprocess.run(cmd, check=False, capture_output=True, text=True, **kwargs)


def http_json(url, timeout=10):
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def http_text(url, timeout=10):
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return resp.read().decode()


def make_cards(idle_cards=(5, 6)):
    """8 cards; the `idle_cards` hold memory without computing.

    They are idle from the very first scrape: the real alert rule averages over
    a 10 minute window, and leaving a card busy first would keep that average
    above the threshold for the whole test run. Card 6 is the one that later
    "disappears" from NVML, which is how the gpu_up guard gets exercised.
    """
    cards = []
    for index in range(8):
        cards.append({
            "index": index,
            "name": "RTX 4090" if index < 6 else "RTX A6000",
            "up": 1,
            "util": 0 if index in idle_cards else 80,
            "mem_used": 6000000000 if index in idle_cards else 8000000000,
            "thermal": 0.0,
            "temp": 62,
            "power": 300,
            "limit": 450,
            "pstate": 0,
            "fan": 50,
            "mem_util": 30,
        })
    return cards


class Stack:
    """One isolated stack.

    Every container and network name carries a per-run suffix: this suite may be
    run on a host that also runs the *real* Prometheus/Grafana (that is what the
    deployment looks like), and it must never touch them. Cleanup only removes
    containers carrying this run's label.
    """

    BASES = ("prometheus", "grafana", "feishu-relay", "fake-gpu", "fake-node", "mock-feishu")

    def __init__(self):
        self.work = tempfile.mkdtemp(prefix="gpu-monitor-test-")
        self.run_id = "%d-%d" % (os.getpid(), int(time.time()) % 100000)
        self.net = "gpucheck-mon-%s" % self.run_id
        self.names = {base: "gpucheck-%s-%s" % (base, self.run_id) for base in self.BASES}
        self.containers = []
        self.port = {}

    def label(self):
        return "gpucheck.monitoring.run=%s" % self.run_id

    # ------------------------------------------------------------------ setup
    def prepare(self):
        os.makedirs(os.path.join(self.work, "targets"), exist_ok=True)
        os.makedirs(os.path.join(self.work, "data"), exist_ok=True)

        # Provisioning: a copy of the real tree where *only* the alert `for:`
        # durations and the notification timings are shortened, so the test does
        # not have to wait 30 minutes for an alert. Everything else (rules,
        # contact points, datasources, dashboards) is byte-identical, and the
        # diff is asserted below.
        shutil.copytree(PROVISIONING, os.path.join(self.work, "provisioning"))
        rules = os.path.join(self.work, "provisioning", "alerting", "rules.yml")
        original = open(RULES_YML).read()
        shortened = re.sub(r"^(\s*)for: \d+[smh]$", r"\1for: 10s", original, flags=re.M)
        open(rules, "w").write(shortened)

        policies = os.path.join(
            self.work, "provisioning", "alerting", "notification-policies.yml"
        )
        policy_text = open(policies).read()
        for key, value in (
            ("group_wait", "1s"),
            ("group_interval", "5s"),
            ("repeat_interval", "10s"),
        ):
            policy_text = re.sub(
                r"^(\s*)%s: .*$" % key, r"\g<1>%s: %s" % (key, value), policy_text, flags=re.M
            )
        open(policies, "w").write(policy_text)
        self.shortened_rules = shortened
        self.original_rules = original

        with open(os.path.join(self.work, "targets", "gpu-nodes.json"), "w") as f:
            json.dump([{"targets": ["%s:9100" % self.names["fake-gpu"]],
                        "labels": {"node": "fake01"}}], f)
        with open(os.path.join(self.work, "targets", "node-nodes.json"), "w") as f:
            json.dump([{"targets": ["%s:9100" % self.names["fake-node"]],
                        "labels": {"node": "fake01"}}], f)
        os.chmod(os.path.join(self.work, "targets"), 0o755)
        for name in ("gpu-nodes.json", "node-nodes.json"):
            os.chmod(os.path.join(self.work, "targets", name), 0o644)
        os.chmod(os.path.join(self.work, "data"), 0o777)

        # Card 5 holds 6 GB with 0% utilization from the very first scrape:
        # the real rule averages over 10 minutes, so a card that was busy first
        # would keep the average above the threshold for the whole test.
        self.set_scenario({"gpu_count": 8, "last_success_age": 3, "gpus": make_cards()})
        run(["docker", "network", "create", self.net])

    def set_scenario(self, scenario):
        path = os.path.join(self.work, "scenario.json")
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(scenario, f)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)

    def start(self, base, image, command, opts=(), ports=(), env=None):
        name = self.names[base]
        cmd = ["docker", "run", "-d", "--name", name, "--network", self.net,
               # The provisioned datasource points at http://prometheus:9090,
               # so the unique container must also answer to its base name on
               # *this* network only.
               "--network-alias", base,
               "--label", self.label()]
        for mapping in ports:
            cmd += ["-p", mapping]
        for key, value in (env or {}).items():
            cmd += ["-e", "%s=%s" % (key, value)]
        cmd += list(opts)
        cmd.append(image)
        cmd += list(command)
        result = run(cmd)
        if result.returncode != 0:
            run(["docker", "rm", "-f", name])
            raise RuntimeError("docker run %s failed: %s" % (name, result.stderr))
        self.containers.append(base)

    def start_all(self):
        # 1. mock Feishu: records what the relay sends, answers like Feishu.
        feishu_server = (
            "import http.server\n"
            "class H(http.server.BaseHTTPRequestHandler):\n"
            "    def do_POST(self):\n"
            "        n = int(self.headers.get('Content-Length', '0'))\n"
            "        body = self.rfile.read(n)\n"
            "        open('/data/received.jsonl', 'ab').write(body + b'\\n')\n"
            "        self.send_response(200)\n"
            "        self.send_header('Content-Type', 'application/json')\n"
            "        self.end_headers()\n"
            "        self.wfile.write(b'{\"code\": 0, \"msg\": \"success\"}')\n"
            "    def log_message(self, *a):\n"
            "        pass\n"
            "http.server.HTTPServer(('', 8080), H).serve_forever()\n"
        )
        self.start(
            "mock-feishu", PYTHON_IMAGE, ["python", "-c", feishu_server],
            opts=["-v", "%s:/data" % os.path.join(self.work, "data")],
        )
        # 2. the real relay, pointed at the mock bot.
        self.start(
            "feishu-relay", PYTHON_IMAGE, ["python", "-u", "/app/relay.py"],
            opts=["-v", "%s:/app/relay.py:ro" % RELAY],
            env={"FEISHU_WEBHOOK_URL": "http://%s:8080/hook" % self.names["mock-feishu"]},
        )
        # 3./4. fake exporters (one HTTP endpoint each, like the real ones).
        for name, mode in (("fake-gpu", "gpu"), ("fake-node", "node")):
            self.start(
                name, PYTHON_IMAGE,
                ["python", "-u", "/app/mock_exporter.py", mode],
                opts=[
                    "-v", "%s:/app/mock_exporter.py:ro" % os.path.join(HERE, "mock_exporter.py"),
                    "-v", "%s:/data:ro" % self.work,
                ],
                env={"SCENARIO_FILE": "/data/scenario.json", "PORT": "9100"},
            )
        # 5. Prometheus with the *real* config and the split target files.
        self.start(
            "prometheus", PROM_IMAGE,
            [
                "--config.file=/etc/prometheus/prometheus.yml",
                "--storage.tsdb.path=/prometheus",
                "--web.enable-lifecycle",
            ],
            opts=[
                "-v", "%s:/etc/prometheus/prometheus.yml:ro" % PROM_YML,
                "-v", "%s:/etc/prometheus/targets:ro" % os.path.join(self.work, "targets"),
            ],
            ports=["127.0.0.1:0:9090"],
        )
        # 6. Grafana with the provisioned datasource/alerts/dashboards.
        self.start(
            "grafana", GRAFANA_IMAGE, [],
            opts=[
                "-v",
                "%s:/etc/grafana/provisioning:ro" % os.path.join(self.work, "provisioning"),
            ],
            ports=["127.0.0.1:0:3000"],
            env={
                "ALERT_RELAY_URL": "http://%s:8080/webhook" % self.names["feishu-relay"],
                "GF_AUTH_ANONYMOUS_ENABLED": "true",
                "GF_AUTH_ANONYMOUS_ORG_ROLE": "Admin",
                "GF_SECURITY_ADMIN_PASSWORD": "admin",
                "GF_UNIFIED_ALERTING_ENABLED": "true",
                "GF_LOG_LEVEL": "warn",
            },
        )
        self.port["prometheus"] = self.host_port("prometheus", 9090)
        self.port["grafana"] = self.host_port("grafana", 3000)

    def host_port(self, base, container_port):
        out = run(["docker", "port", self.names[base], "%d/tcp" % container_port]).stdout.strip()
        if not out:
            raise RuntimeError("no published port for %s:%d" % (base, container_port))
        return int(out.splitlines()[0].rsplit(":", 1)[1])

    def stop(self, base):
        run(["docker", "rm", "-f", self.names[base]])
        if base in self.containers:
            self.containers.remove(base)

    def cleanup(self):
        for base in list(self.containers):
            self.stop(base)
        # Safety net: only containers created by *this* run carry the label.
        listed = run(["docker", "ps", "-aq", "--filter", "label=%s" % self.label()])
        for cid in (listed.stdout or "").split():
            run(["docker", "rm", "-f", cid])
        # docker rm -f returns before the container is fully detached from the
        # network, so a single `network rm` can fail with "active endpoints".
        for _ in range(5):
            if run(["docker", "network", "rm", self.net]).returncode == 0:
                break
            time.sleep(1)
        shutil.rmtree(self.work, ignore_errors=True)

    # ------------------------------------------------------------------- http
    def prom(self, expr, timeout=10):
        url = "http://127.0.0.1:%d/api/v1/query?query=%s" % (
            self.port["prometheus"], urllib.parse.quote(expr),
        )
        try:
            return http_json(url, timeout=timeout)
        except urllib.error.HTTPError as exc:
            return {"status": "error", "error": exc.read().decode()[:200]}

    def grafana(self, path, timeout=15):
        return http_json("http://127.0.0.1:%d%s" % (self.port["grafana"], path), timeout=timeout)

    def grafana_query(self, exprs, timeout=20):
        """Run panel queries through Grafana (datasource + query model), not raw Prometheus."""
        payload = {
            "queries": [
                {
                    "refId": ref_id,
                    "datasource": {"uid": "prometheus", "type": "prometheus"},
                    "expr": expr,
                    "instant": True,
                    "range": False,
                    "intervalMs": 20000,
                    "maxDataPoints": 100,
                }
                for ref_id, expr in exprs
            ],
            "from": "now-1h",
            "to": "now",
        }
        request = urllib.request.Request(
            "http://127.0.0.1:%d/api/ds/query" % self.port["grafana"],
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return json.loads(resp.read().decode())

    def wait_http(self, url, timeout=90, name=""):
        deadline = time.time() + timeout
        last = ""
        while time.time() < deadline:
            try:
                http_text(url, timeout=3)
                return True
            except Exception as exc:  # noqa: BLE001
                last = str(exc)
                time.sleep(1)
        bad("等待 %s 就绪" % (name or url), last)
        return False

    def wait_metric(self, expr, timeout=150):
        """Wait until the expression returns at least one series."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            res = self.prom(expr)
            if res.get("status") == "success" and res["data"]["result"]:
                return res["data"]["result"]
            time.sleep(3)
        return []

    def wait_rule_state(self, uid, states, timeout=120):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            try:
                body = http_text(
                    "http://127.0.0.1:%d/api/prometheus/grafana/api/v1/rules" % self.port["grafana"],
                    timeout=10,
                )
                doc = json.loads(body)
                for group in doc.get("data", {}).get("groups", []):
                    for rule in group.get("rules", []):
                        if rule.get("uid") == uid:
                            current = rule.get("state")
                            last = current
                            if current in states:
                                return current
            except Exception as exc:  # noqa: BLE001
                last = str(exc)
            time.sleep(3)
        return last

    def received(self):
        path = os.path.join(self.work, "data", "received.jsonl")
        if not os.path.exists(path):
            return []
        out = []
        for line in open(path):
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except ValueError:
                out.append({"raw": line})
        return out

    def wait_message(self, *needles, timeout=120):
        deadline = time.time() + timeout
        while time.time() < deadline:
            for item in self.received():
                text = (item.get("content") or {}).get("text", "")
                if all(needle in text for needle in needles):
                    return text
            time.sleep(2)
        return ""


# --------------------------------------------------------------------- checks
def load_rules_yaml():
    import yaml

    return yaml.safe_load(open(RULES_YML))["groups"][0]["rules"]


# ---------------------------------------------------------------------------
# promtool unit tests for the alert expressions.
#
# Grafana evaluates "PromQL query + threshold"; Prometheus expresses the same as
# one comparison, which is exactly what `promtool test rules` can unit-test with
# synthetic series - no waiting for real scrapes. This is where the "a counter
# series created by its first event never fires increase()" regression lives.
# ---------------------------------------------------------------------------
GPU_LABELS = 'instance="fake01:9745",job="gpu-nodes",node="fake01",gpu_index="%s"'
GPU_NO_INDEX = 'instance="fake01:9745",job="gpu-nodes",node="fake01"'
NODE_LABELS = 'instance="fake01:9100",job="node-nodes",node="fake01"'


def _series(metric, labels, values):
    return {"series": "%s{%s}" % (metric, labels) if labels else metric, "values": values}


def _expect(eval_time, alertname, labels):
    return {
        "eval_time": eval_time,
        "alertname": alertname,
        "exp_alerts": [{"exp_labels": labels}] if labels else [],
    }


def promtool_cases():
    """Synthetic-series cases: (name, input_series, alert_rule_test)."""
    gpu0 = GPU_LABELS % "0"
    gpu3 = GPU_LABELS % "3"
    gpu4 = GPU_LABELS % "4"
    gpu5 = GPU_LABELS % "5"
    gpu6 = GPU_LABELS % "6"
    xid_labels = 'gpu_index="0",pci_bus_id="0000:3b:00.0",xid="79",kind="xid"'
    xid_full = (
        'gpu_index="0",pci_bus_id="0000:3b:00.0",xid="79",kind="xid",'
        'instance="fake01:9745",job="gpu-nodes",node="fake01"'
    )
    xid_expected = {
        "severity": "critical",
        "gpu_index": "0",
        "pci_bus_id": "0000:3b:00.0",
        "xid": "79",
        "kind": "xid",
        "instance": "fake01:9745",
        "job": "gpu-nodes",
        "node": "fake01",
    }
    idle_mem = "6000000000"
    return [
        (
            "Xid: counter 的 series 首次出现在 1（没有 0 样本）也要告警",
            [
                # the real exporter creates the counter with its first event
                _series("gpu_xid_events_total", xid_full, "_ _ 1 1 1 1"),
                _series("gpu_xid_last_event_timestamp_seconds", xid_full, "_ _ 180 180 180 180"),
            ],
            [_expect("4m", "gpu-xid-event", xid_expected)],
        ),
        (
            "Xid: 事件超过 5 分钟窗口后自动恢复",
            [_series("gpu_xid_last_event_timestamp_seconds", xid_full, "60+0x20")],
            [_expect("10m", "gpu-xid-event", None)],
        ),
        (
            "Xid: 读取器不可用告警",
            [_series("gpu_xid_reader_up", "", "0+0x10")],
            [_expect("6m", "gpu-xid-reader-down", {"severity": "warning"})],
        ),
        (
            "Xid: 读取器健康时不告警",
            [_series("gpu_xid_reader_up", "", "1+0x10")],
            [_expect("6m", "gpu-xid-reader-down", None)],
        ),
        (
            "Xid: 溢出计数器从 0 涨到 1（启动时置 0）要告警",
            [_series("gpu_xid_reader_overflow_total", "", "0 0 1 1 1 1")],
            [_expect("4m", "gpu-xid-reader-overflow", {"severity": "warning"})],
        ),
        (
            "Xid: 溢出计数器不变时不告警",
            [_series("gpu_xid_reader_overflow_total", "", "0+0x10")],
            [_expect("6m", "gpu-xid-reader-overflow", None)],
        ),
        (
            "单卡消失：gpu_up == 0 触发，== 1 不触发",
            [_series("gpu_up", gpu6, "0+0x10"), _series("gpu_up", gpu0, "1+0x10")],
            [
                _expect("5m", "gpu-not-reporting", {"severity": "critical", "gpu_index": "6",
                                                     "instance": "fake01:9745", "job": "gpu-nodes",
                                                     "node": "fake01"}),
            ],
        ),
        (
            "卡数异常：8 卡掉到 7 卡触发",
            [_series("gpu_count", GPU_NO_INDEX, "8 8 8 8 7 7 7 7 7 7 7 7")],
            [_expect("9m", "gpu-count-mismatch", {"severity": "critical", "instance": "fake01:9745",
                                                  "job": "gpu-nodes", "node": "fake01"})],
        ),
        (
            "卡数正常：一直是 8 卡不触发",
            [_series("gpu_count", GPU_NO_INDEX, "8+0x10")],
            [_expect("8m", "gpu-count-mismatch", None)],
        ),
        (
            # 异构节点：卡数本来就少，不能按 8 误报
            "卡数正常：一直 2 卡的节点不触发",
            [_series("gpu_count", GPU_NO_INDEX, "2+0x10")],
            [_expect("8m", "gpu-count-mismatch", None)],
        ),
        (
            # exporter 重启后少看到一张卡：中间没有样本，重启后是 7
            "卡数异常：exporter 重启后少卡也要触发",
            [_series("gpu_count", GPU_NO_INDEX, "8 8 8 _ _ 7 7 7 7 7 7 7")],
            [_expect("10m", "gpu-count-mismatch", {"severity": "critical", "instance": "fake01:9745",
                                                   "job": "gpu-nodes", "node": "fake01"})],
        ),
        (
            "卡数恢复：回到 8 卡后不再触发",
            [_series("gpu_count", GPU_NO_INDEX, "8 8 7 7 7 7 8 8 8 8 8 8")],
            [_expect("11m", "gpu-count-mismatch", None)],
        ),
        (
            "采集停滞：最后成功时间停在 0 会触发",
            # value 0 => time()-0 grows past 120s at t=3m; `for: 5m` => fires at t=8m
            [_series("gpu_exporter_last_success_timestamp_seconds", GPU_NO_INDEX,
                     "0+0x15")],
            [_expect("9m", "gpu-exporter-stale", {"severity": "warning", "instance": "fake01:9745",
                                                  "job": "gpu-nodes", "node": "fake01"})],
        ),
        (
            "采集正常：最后成功时间跟着时间走不触发",
            [_series("gpu_exporter_last_success_timestamp_seconds", GPU_NO_INDEX,
                     "0+60x15")],
            [_expect("9m", "gpu-exporter-stale", None)],
        ),
        (
            "热降频：10 分钟内累计 > 60s 触发",
            # counter jumps 0 -> 100 at t=2m; `for: 5m` => fires at t=7m
            [_series("gpu_violation_seconds_total", gpu0 + ',reason="thermal"',
                     "0 0 100+0x12")],
            [_expect("9m", "gpu-thermal-throttling",
                     {"severity": "warning", "gpu_index": "0", "instance": "fake01:9745",
                      "job": "gpu-nodes", "node": "fake01", "reason": "thermal"})],
        ),
        (
            "热降频：计数不动不触发",
            [_series("gpu_violation_seconds_total", gpu0 + ',reason="thermal"', "0+0x10")],
            [_expect("5m", "gpu-thermal-throttling", None)],
        ),
        (
            "占卡空转：低利用率 + 高显存 + gpu_up==1 触发",
            [
                _series("gpu_utilization_percent", gpu5, "0+0x40"),
                _series("gpu_memory_used_bytes", gpu5, idle_mem + "+0x40"),
                _series("gpu_up", gpu5, "1+0x40"),
            ],
            [_expect("35m", "gpu-idle-holding-lock",
                     {"severity": "warning", "gpu_index": "5", "instance": "fake01:9745",
                      "job": "gpu-nodes", "node": "fake01"})],
        ),
        (
            # bool 比较会让低显存的 series 也以 0 值留在 and 结果里；
            # 这条用例就是防止把“显存 >4GB”误写成 > bool 4e9。
            "占卡空转：低利用率但只有 0.5 GiB 显存不触发",
            [
                _series("gpu_utilization_percent", gpu4, "0+0x40"),
                _series("gpu_memory_used_bytes", gpu4, "536870912+0x40"),
                _series("gpu_up", gpu4, "1+0x40"),
            ],
            [_expect("35m", "gpu-idle-holding-lock", None)],
        ),
        (
            "占卡空转：高利用率 + 高显存不触发",
            [
                _series("gpu_utilization_percent", gpu3, "90+0x40"),
                _series("gpu_memory_used_bytes", gpu3, idle_mem + "+0x40"),
                _series("gpu_up", gpu3, "1+0x40"),
            ],
            [_expect("35m", "gpu-idle-holding-lock", None)],
        ),
        (
            "占卡空转：掉卡（gpu_up==0）时旧值再像空转也不触发",
            [
                _series("gpu_utilization_percent", gpu6, "0+0x40"),
                _series("gpu_memory_used_bytes", gpu6, idle_mem + "+0x40"),
                _series("gpu_up", gpu6, "0+0x40"),
            ],
            [_expect("35m", "gpu-idle-holding-lock", None)],
        ),
        (
            "节点内存：可用 <5% 触发",
            [
                _series("node_memory_MemAvailable_bytes", NODE_LABELS, "1000000000+0x20"),
                _series("node_memory_MemTotal_bytes", NODE_LABELS, "128000000000+0x20"),
            ],
            [_expect("12m", "node-memory-low", {"severity": "warning", "instance": "fake01:9100",
                                                "job": "node-nodes", "node": "fake01"})],
        ),
        (
            "节点内存：充足时不触发",
            [
                _series("node_memory_MemAvailable_bytes", NODE_LABELS, "64000000000+0x20"),
                _series("node_memory_MemTotal_bytes", NODE_LABELS, "128000000000+0x20"),
            ],
            [_expect("12m", "node-memory-low", None)],
        ),
        (
            "根分区：可用 <10% 触发",
            [
                _series("node_filesystem_avail_bytes",
                        NODE_LABELS + ',device="/dev/sda1",fstype="ext4",mountpoint="/"',
                        "10000000000+0x20"),
                _series("node_filesystem_size_bytes",
                        NODE_LABELS + ',device="/dev/sda1",fstype="ext4",mountpoint="/"',
                        "500000000000+0x20"),
            ],
            [_expect("12m", "node-root-fs-low", {"severity": "warning", "instance": "fake01:9100",
                                                 "job": "node-nodes", "node": "fake01",
                                                 "device": "/dev/sda1", "fstype": "ext4",
                                                 "mountpoint": "/"})],
        ),
        (
            "node_exporter 离线触发",
            [_series("up", 'instance="fake01:9100",job="node-nodes",node="fake01"', "0+0x10")],
            [_expect("5m", "node-exporter-down", {"severity": "warning", "instance": "fake01:9100",
                                                  "job": "node-nodes", "node": "fake01"})],
        ),
    ]


# Grafana threshold evaluator -> PromQL comparison operator.
THRESHOLD_OPERATORS = {
    "gt": ">",
    "lt": "<",
    "gte": ">=",
    "lte": "<=",
    "eq": "==",
    "ne": "!=",
}


def _prometheus_rules(rules, override=None):
    """Grafana rule (query + threshold) -> Prometheus alerting rule (comparison)."""
    out = []
    for rule in rules:
        expr = rule["data"][0]["model"]["expr"]
        evaluator = rule["data"][1]["model"]["conditions"][0]["evaluator"]
        operator = THRESHOLD_OPERATORS[evaluator["type"]]
        entry = {
            "alert": rule["uid"],
            "expr": "(%s) %s %s" % (expr, operator, evaluator["params"][0]),
            "for": rule["for"],
            "labels": dict(rule.get("labels") or {}),
        }
        if override and rule["uid"] in override:
            entry["expr"] = override[rule["uid"]]
        out.append(entry)
    return {"groups": [{"name": "generated-from-grafana-rules", "rules": out}]}


def _promtool_run(work, test_name):
    result = run(
        [
            "docker", "run", "--rm",
            "-v", "%s:/w" % work,
            "--entrypoint", "/bin/promtool",
            PROM_IMAGE, "test", "rules", "/w/%s" % test_name,
        ]
    )
    return result.returncode, (result.stdout or "") + (result.stderr or "")


def check_promtool_rules(rules):
    import yaml

    section("PromQL 回归：表达式 + 阈值（promtool test rules）")
    work = tempfile.mkdtemp(prefix="gpu-promtool-")
    os.chmod(work, 0o755)
    try:
        cases = promtool_cases()
        test_doc = {
            "rule_files": ["rules.generated.yml"],
            "evaluation_interval": "1m",
            "tests": [
                {"interval": "1m", "input_series": series, "alert_rule_test": expects}
                for _name, series, expects in cases
            ],
        }
        with open(os.path.join(work, "rules.generated.yml"), "w") as f:
            yaml.safe_dump(_prometheus_rules(rules), f, sort_keys=False)
        with open(os.path.join(work, "rules.test.yml"), "w") as f:
            yaml.safe_dump(test_doc, f, sort_keys=False)
        for name in os.listdir(work):
            os.chmod(os.path.join(work, name), 0o644)

        rc, out = _promtool_run(work, "rules.test.yml")
        check("promtool test rules 全部通过（%d 个用例）" % len(cases), rc == 0, out[-1200:])
        if rc == 0:
            for name, _series_, _expects in cases:
                ok(name)

        # Negative control: the expression the plan first proposed (increase of a
        # counter whose series starts at 1) must fail the first case. Without this
        # the regression test could pass for the wrong reason.
        with open(os.path.join(work, "rules.old.yml"), "w") as f:
            yaml.safe_dump(
                _prometheus_rules(
                    rules,
                    override={
                        "gpu-xid-event": (
                            "(increase(gpu_xid_events_total[5m])) > 0"
                        )
                    },
                ),
                f,
                sort_keys=False,
            )
        with open(os.path.join(work, "rules.old.test.yml"), "w") as f:
            yaml.safe_dump(
                {
                    "rule_files": ["rules.old.yml"],
                    "evaluation_interval": "1m",
                    "tests": [
                        {
                            "interval": "1m",
                            "input_series": cases[0][1],
                            "alert_rule_test": cases[0][2],
                        }
                    ],
                },
                f,
                sort_keys=False,
            )
        for name in ("rules.old.yml", "rules.old.test.yml"):
            os.chmod(os.path.join(work, name), 0o644)
        rc, out = _promtool_run(work, "rules.old.test.yml")
        check("负向对照：旧的 increase(counter) 表达式确实漏掉首次事件", rc != 0, out[-400:])

        # Negative control 2: `gpu_up == bool 1` keeps the series (value 0), and
        # `and` matches on labels only, so a card that is gone would still be
        # reported as idle. The filter form `gpu_up == 1` is what excludes it.
        with open(os.path.join(work, "rules.idle-bool.yml"), "w") as f:
            yaml.safe_dump(
                _prometheus_rules(
                    rules,
                    override={
                        "gpu-idle-holding-lock": (
                            "(avg_over_time(gpu_utilization_percent[10m]) < bool 5)"
                            " and (avg_over_time(gpu_memory_used_bytes[10m]) > 4e9)"
                            " and on (instance, job, node, gpu_index) (gpu_up == bool 1)"
                        )
                    },
                ),
                f,
                sort_keys=False,
            )
        idle_down_case = [
            case for case in cases if "掉卡" in case[0]
        ][0]
        with open(os.path.join(work, "rules.idle-bool.test.yml"), "w") as f:
            yaml.safe_dump(
                {
                    "rule_files": ["rules.idle-bool.yml"],
                    "evaluation_interval": "1m",
                    "tests": [
                        {
                            "interval": "1m",
                            "input_series": idle_down_case[1],
                            "alert_rule_test": idle_down_case[2],
                        }
                    ],
                },
                f,
                sort_keys=False,
            )
        for name in ("rules.idle-bool.yml", "rules.idle-bool.test.yml"):
            os.chmod(os.path.join(work, name), 0o644)
        rc, out = _promtool_run(work, "rules.idle-bool.test.yml")
        check("负向对照：gpu_up == bool 1 会把掉卡的卡算成空转", rc != 0, out[-400:])

        # Negative control 3: `> bool 4e9` also keeps low-memory cards as a
        # zero-valued series, and `and` treats that as a match. The real rule
        # must use the filtering comparison instead.
        with open(os.path.join(work, "rules.idle-lowmem.yml"), "w") as f:
            yaml.safe_dump(
                _prometheus_rules(
                    rules,
                    override={
                        "gpu-idle-holding-lock": (
                            "(avg_over_time(gpu_utilization_percent[10m]) < bool 5)"
                            " and (avg_over_time(gpu_memory_used_bytes[10m]) > bool 4e9)"
                            " and on (instance, job, node, gpu_index) (gpu_up == 1)"
                        )
                    },
                ),
                f,
                sort_keys=False,
            )
        idle_lowmem_case = [case for case in cases if "0.5 GiB" in case[0]][0]
        with open(os.path.join(work, "rules.idle-lowmem.test.yml"), "w") as f:
            yaml.safe_dump(
                {
                    "rule_files": ["rules.idle-lowmem.yml"],
                    "evaluation_interval": "1m",
                    "tests": [{
                        "interval": "1m",
                        "input_series": idle_lowmem_case[1],
                        "alert_rule_test": idle_lowmem_case[2],
                    }],
                },
                f,
                sort_keys=False,
            )
        for name in ("rules.idle-lowmem.yml", "rules.idle-lowmem.test.yml"):
            os.chmod(os.path.join(work, name), 0o644)
        rc, out = _promtool_run(work, "rules.idle-lowmem.test.yml")
        check("负向对照：> bool 4e9 会把低显存的卡算成空转", rc != 0, out[-400:])
    finally:
        shutil.rmtree(work, ignore_errors=True)


def check_rule_provisioning(stack, rules):
    section("告警规则 provisioning")
    deadline = time.time() + 60
    loaded = []
    while time.time() < deadline:
        try:
            loaded = stack.grafana("/api/v1/provisioning/alert-rules")
        except Exception:  # noqa: BLE001
            loaded = []
        if len(loaded) >= len(rules):
            break
        time.sleep(2)
    by_uid = {r["uid"]: r for r in loaded}
    check("规则数量", len(loaded) == len(rules), "%d != %d" % (len(loaded), len(rules)))
    check("UID 唯一", len(by_uid) == len(loaded), "duplicate uid")

    for spec in rules:
        uid = spec["uid"]
        live = by_uid.get(uid)
        if live is None:
            bad("规则 %s 已加载" % uid, "missing")
            continue
        ok("规则 %s 已加载" % uid)
        check("%s title" % uid, live["title"] == spec["title"], live["title"])
        check("%s noDataState" % uid, live["noDataState"] == spec["noDataState"], live["noDataState"])
        check("%s labels" % uid, live.get("labels") == spec.get("labels"), live.get("labels"))
        check("%s condition" % uid, live.get("condition") == spec.get("condition"), live.get("condition"))
        for key in ("summary", "description"):
            want = spec["annotations"].get(key)
            got = (live.get("annotations") or {}).get(key)
            check("%s annotation %s" % (uid, key), got == want, got)
        # The expression the rule actually queries must be the one in the file.
        want_expr = spec["data"][0]["model"]["expr"]
        got_expr = live["data"][0]["model"].get("expr")
        check("%s expr" % uid, got_expr == want_expr, got_expr)
        # And the dashboard link must point at a dashboard that exists.
        link = (spec["annotations"].get("dashboard") or "").split("?")[0].rstrip("/")
        check("%s dashboard 链接已配置" % uid, link.startswith("/d/"), link)

    # The two original rules must keep their noDataState: Alerting semantics.
    for uid in ("gpu-node-down", "gpu-info-missing"):
        check("%s 保留 noDataState=Alerting" % uid,
              by_uid.get(uid, {}).get("noDataState") == "Alerting", uid)
    check("普通告警使用 noDataState=OK",
          by_uid.get("gpu-not-reporting", {}).get("noDataState") == "OK", "gpu-not-reporting")
    check("node_exporter 离线使用 noDataState=Alerting",
          by_uid.get("node-exporter-down", {}).get("noDataState") == "Alerting", "node-exporter-down")


def check_no_forbidden_alerts(rules):
    section("不引入计划外的告警")
    exprs = " ".join(rule["data"][0]["model"]["expr"] for rule in rules)
    check("没有 vector(1) 伪心跳", "vector(1)" not in exprs, "found vector(1)")
    check("没有 CPU load 告警", "node_load1 >" not in exprs and "node_load1>" not in exprs, "load alert")
    check("没有功耗撞墙告警", "gpu_power_draw_watts >" not in exprs, "power alert")
    titles = [rule["title"] for rule in rules]
    check("告警名称唯一", len(set(titles)) == len(titles), titles)


def dashboard_panels(path):
    doc = json.load(open(path))
    panels = []

    def walk(items):
        for item in items or []:
            panels.append(item)
            walk(item.get("panels"))

    walk(doc.get("panels"))
    return doc, panels


def check_dashboards(stack, rules):
    section("看板 provisioning 与 UID")
    found = {item.get("uid"): item for item in stack.grafana("/api/search?type=dash-db&limit=100")}
    for uid, title, folder in (
        ("gpu-overview-v2", "GPU Cluster Overview", "Admin"),
        ("node-detail", "Node Detail", "Admin"),
        ("gpu-public-v1", "GPU Cluster (Public)", "Public"),
    ):
        item = found.get(uid)
        check("看板 %s 已加载" % uid, item is not None, "missing")
        if item:
            check("%s 标题" % uid, item.get("title") == title, item.get("title"))
            check("%s 目录" % uid, item.get("folderTitle") == folder, item.get("folderTitle"))

    # Alert -> dashboard links must resolve to a provisioned dashboard.
    for rule in rules:
        uid = (rule["annotations"].get("dashboard") or "").split("?")[0].split("/")[2:3]
        if uid:
            check("告警 %s 链接到已存在的看板" % rule["uid"], uid[0] in found, uid[0])

    section("看板查询：表达式必须能被 Prometheus 执行且有数据")
    check("已抓到 2 个 gpu 样本",
          bool(stack.wait_metric("count_over_time(gpu_utilization_percent[10m]) >= 2", timeout=180)))
    check("已抓到 2 个 node 样本",
          bool(stack.wait_metric("count_over_time(node_cpu_seconds_total[10m]) >= 2", timeout=240)))
    variables = {
        "$node": "fake01",
        "${node}": "fake01",
        "$__rate_interval": "5m",
        "$__interval": "1m",
    }
    for path in (
        os.path.join(ADMIN_DASH, "gpu-overview.json"),
        os.path.join(ADMIN_DASH, "node-detail.json"),
    ):
        doc, panels = dashboard_panels(path)
        name = os.path.basename(path)
        check("%s 至少 14 个面板" % name, len(panels) >= 14, len(panels))
        check("%s 有 $node 变量" % name,
              any(v.get("name") == "node" for v in doc.get("templating", {}).get("list", [])), "no node var")
        expr_count = 0
        for panel in panels:
            targets = panel.get("targets") or []
            # (a) every target must be a valid query with data (raw Prometheus)
            for target in targets:
                expr = target.get("expr")
                if not expr:
                    continue
                expr_count += 1
                query = expr
                for key, value in variables.items():
                    query = query.replace(key, value)
                res = stack.prom(query)
                label = "%s/%s refId=%s" % (name, panel.get("title"), target.get("refId"))
                if res.get("status") != "success":
                    bad(label, str(res.get("error"))[:160])
                    continue
                result = res["data"]["result"]
                if not result:
                    bad(label, "empty result for: %s" % query[:120])
                    continue
                ok(label)

            # (b) and the same panel must work through Grafana's datasource:
            # this covers the query model + datasource wiring the browser uses.
            queries = []
            for target in targets:
                expr = target.get("expr")
                if not expr:
                    continue
                for key, value in variables.items():
                    expr = expr.replace(key, value)
                queries.append((target.get("refId") or "A", expr))
            if not queries:
                continue
            label = "%s/%s 经 Grafana 数据源可查询" % (name, panel.get("title"))
            try:
                body = stack.grafana_query(queries)
            except Exception as exc:  # noqa: BLE001
                bad(label, str(exc)[:160])
                continue
            results = body.get("results") or {}
            missing = [ref for ref, _ in queries if not (results.get(ref) or {}).get("frames")]
            if missing:
                bad(label, "no frames for %s" % ",".join(missing))
            else:
                ok(label)

            # (c) transformations: "Value #<refId>" renames must point at a real
            # refId, otherwise the column silently disappears after a refId edit.
            ref_ids = {ref for ref, _ in queries}
            for transformation in panel.get("transformations") or []:
                options = transformation.get("options") or {}
                for key in list((options.get("renameByName") or {}).keys()) + list(
                    (options.get("excludeByName") or {}).keys()
                ):
                    if isinstance(key, str) and key.startswith("Value #"):
                        ref = key.split("#", 1)[1]
                        check(
                            "%s/%s 转换引用 %s 存在" % (name, panel.get("title"), key),
                            ref in ref_ids,
                            "refIds=%s" % sorted(ref_ids),
                        )
        check("%s 至少检查了 10 条查询" % name, expr_count >= 10, expr_count)

    # Panels the plan asks for must exist, with the metrics they are about.
    overview, overview_panels = dashboard_panels(os.path.join(ADMIN_DASH, "gpu-overview.json"))
    detail, detail_panels = dashboard_panels(os.path.join(ADMIN_DASH, "node-detail.json"))

    def all_exprs(panels):
        return " ".join(
            t.get("expr", "") for p in panels for t in (p.get("targets") or [])
        )

    ov = all_exprs(overview_panels)
    for needle, why in (
        ("count by (name) (gpu_info", "按卡型分组"),
        ("gpu_container_memory_bytes", "容器显存"),
        ("gpu_container_cpu_cores", "容器 CPU"),
        ("gpu_container_processes", "容器进程数"),
        ("gpu_container_gpus", "容器占卡数"),
        ("node_memory_MemAvailable_bytes", "节点内存"),
        ("node_filesystem_avail_bytes", "根文件系统"),
        ("node_cpu_seconds_total", "节点 CPU"),
    ):
        check("Overview 含%s" % why, needle in ov, "missing %s" % needle)

    de = all_exprs(detail_panels)
    for needle, why in (
        ("gpu_power_limit_watts", "功耗上限"),
        ("gpu_performance_state", "performance state"),
        ("gpu_violation_seconds_total", "violation"),
        ("gpu_info", "GPU UUID"),
        ("gpu_process_cpu_cores", "进程 CPU 核"),
        ("gpu_process_rss_bytes", "进程 RSS"),
        ("node_disk_read_bytes_total", "磁盘吞吐"),
        ("node_disk_io_time_seconds_total", "磁盘繁忙比例"),
        ("node_disk_read_time_seconds_total", "磁盘 await"),
        ("node_network_receive_errs_total", "网络错误"),
        ("node_network_receive_drop_total", "网络丢包"),
        ("gpu_container_gpus", "容器占卡数"),
    ):
        check("Node Detail 含%s" % why, needle in de, "missing %s" % needle)

    public, public_panels = dashboard_panels(
        os.path.join(PROVISIONING, "dashboards", "public", "gpu-public.json")
    )
    pub = all_exprs(public_panels)
    for forbidden in ("node_cpu", "node_memory", "gpu_xid_", "gpu_power_limit_watts"):
        check("Public 看板未被改动:%s" % forbidden, forbidden not in pub, "found %s" % forbidden)


def rule_hits(stack, rule):
    """Evaluate one provisioned rule the way Grafana does: expr + threshold.

    Returns the list of series that would be firing (None on query error), so
    the test verifies the pair of things that actually decide an alert instead
    of just "the query returns something".
    """
    expr = rule["data"][0]["model"]["expr"]
    evaluator = rule["data"][1]["model"]["conditions"][0]["evaluator"]
    res = stack.prom(expr)
    if res.get("status") != "success":
        return None
    hits = []
    for series in res["data"]["result"]:
        value = float(series["value"][1])
        limit = float(evaluator["params"][0])
        if evaluator["type"] == "lt":
            passed = value < limit
        elif evaluator["type"] == "gt":
            passed = value > limit
        else:  # pragma: no cover - the rules only use lt/gt
            raise AssertionError("unsupported evaluator %r" % evaluator["type"])
        if passed:
            hits.append(series["metric"])
    return hits


def wait_rule(stack, rule, expect=True, timeout=120):
    deadline = time.time() + timeout
    hits = None
    while time.time() < deadline:
        hits = rule_hits(stack, rule)
        if hits is not None and bool(hits) == expect:
            return hits
        time.sleep(3)
    return hits


def labels_of_hits(hits):
    return {(h.get("gpu_index"), h.get("node")) for h in hits or []}


def rules_by_uid(rules):
    return {rule["uid"]: rule for rule in rules}


def check_baseline(stack, rules):
    section("正常状态：两个 job 都有数据，没有误报")
    up = stack.wait_metric('up{job="gpu-nodes"} == 1')
    check("gpu-nodes 目标 up=1", len(up) == 1, up)
    up = stack.wait_metric('up{job="node-nodes"} == 1')
    check("node-nodes 目标 up=1", len(up) == 1, up)
    check("两个 job 使用同一个 node 标签",
          stack.prom('up{job="gpu-nodes"} * on(node) group_left() up{job="node-nodes"}')["data"]["result"] != [],
          "node label mismatch")
    stack.wait_metric('gpu_up{node="fake01"}')

    by_uid = rules_by_uid(rules)
    # Card 5 is idle from the very first scrape (so the real 10m window can be
    # exercised), therefore the idle rule is expected to fire - on card 5 only.
    hits = wait_rule(stack, by_uid["gpu-idle-holding-lock"], expect=True, timeout=180)
    check("空转规则命中所有真正空转的卡",
          labels_of_hits(hits) == {("5", "fake01"), ("6", "fake01")}, labels_of_hits(hits))

    for uid in (
        "gpu-not-reporting",
        "gpu-count-mismatch",
        "gpu-exporter-stale",
        "gpu-thermal-throttling",
        "node-exporter-down",
        "node-memory-low",
        "node-root-fs-low",
    ):
        hits = wait_rule(stack, by_uid[uid], expect=False, timeout=90)
        check("正常状态不触发：%s" % by_uid[uid]["title"], hits == [], hits)


def check_gpu_faults(stack, rules):
    section("故障状态：掉卡 / 卡数 / 停滞 / 热降频 / 空转")
    by_uid = rules_by_uid(rules)
    cards = make_cards()
    # card 6: gone from NVML. Histories are already "idle + holding memory", so
    # only the gpu_up guard can keep it out of the idle alert.
    cards[6]["up"] = 0
    # card 0: thermal throttling jumped by 120s since the previous scrape
    cards[0]["thermal"] = 120.0
    stack.set_scenario({
        "gpus": cards,
        "gpu_count": 7,
        "last_success_age": 400,
    })

    hits = wait_rule(stack, by_uid["gpu-not-reporting"], timeout=120)
    check("单卡消失命中掉卡的那一张", labels_of_hits(hits) == {("6", "fake01")}, labels_of_hits(hits))
    hits = wait_rule(stack, by_uid["gpu-count-mismatch"], timeout=120)
    check("卡数异常命中", len(hits or []) == 1, hits)
    hits = wait_rule(stack, by_uid["gpu-exporter-stale"], timeout=120)
    check("采集停滞命中", len(hits or []) == 1, hits)
    hits = wait_rule(stack, by_uid["gpu-thermal-throttling"], timeout=180)
    check("热降频在 counter 增长后命中", labels_of_hits(hits) == {("0", "fake01")}, labels_of_hits(hits))
    hits = wait_rule(stack, by_uid["gpu-idle-holding-lock"], timeout=120)
    check("空转仍只命中真正空转的卡（排除掉卡的 GPU6）",
          labels_of_hits(hits) == {("5", "fake01")}, labels_of_hits(hits))

    section("Grafana 状态机：firing 与恢复通知")
    state = stack.wait_rule_state("gpu-not-reporting", {"firing", "alerting"})
    check("GPU Not Reporting 进入 firing", state in ("firing", "alerting"), state)
    state = stack.wait_rule_state("gpu-count-mismatch", {"firing", "alerting"})
    check("GPU Count Mismatch 进入 firing", state in ("firing", "alerting"), state)

    text = stack.wait_message("GPU Not Reporting")
    check("mock 飞书收到 firing 消息", bool(text), "no message")
    if text:
        check("firing 消息带节点", "fake01" in text, text[:200])
        check("firing 消息带卡号", "GPU6" in text, text[:200])
        check("firing 消息带触发前缀", "【告警】" in text, text[:200])
    text = stack.wait_message("GPU Count Mismatch")
    check("mock 飞书收到卡数异常消息", bool(text), "no message")

    section("恢复：规则回到不触发，并发送独立的恢复通知")
    stack.set_scenario({"gpu_count": 8, "last_success_age": 3, "gpus": make_cards(idle_cards=())})
    for uid in ("gpu-not-reporting", "gpu-count-mismatch", "gpu-exporter-stale",
                "gpu-idle-holding-lock"):
        hits = wait_rule(stack, by_uid[uid], expect=False, timeout=150)
        check("恢复后不触发：%s" % by_uid[uid]["title"], hits == [], hits)
    # 热降频是"10 分钟窗口内的累计量"：恢复后窗口里仍然包含刚才的尖峰，
    # 所以它不会立刻消失，这是预期语义而不是回归。
    hits = rule_hits(stack, by_uid["gpu-thermal-throttling"])
    check("热降频在窗口内保持触发（counter 窗口语义）", bool(hits), hits)

    state = stack.wait_rule_state("gpu-not-reporting", {"inactive", "normal", "pending"}, timeout=150)
    check("GPU Not Reporting 已恢复", state in ("inactive", "normal", "pending"), state)
    text = stack.wait_message("【恢复】", "GPU Not Reporting")
    check("mock 飞书收到同一条告警的恢复消息", bool(text), "no resolve message")


def check_xid(stack, rules):
    section("Xid 告警（P4）")
    by_uid = rules_by_uid(rules)
    stack.set_scenario({"gpu_count": 8, "last_success_age": 3, "gpus": make_cards(idle_cards=()),
                        "xid": {"reader_up": 1, "events": 0}})
    hits = wait_rule(stack, by_uid["gpu-xid-event"], expect=False, timeout=90)
    check("无事件时 Xid 告警不触发", hits == [], hits)
    hits = wait_rule(stack, by_uid["gpu-xid-reader-down"], expect=False, timeout=90)
    check("读取器健康时 Xid 读取器告警不触发", hits == [], hits)

    stack.set_scenario({"gpu_count": 8, "last_success_age": 3, "gpus": make_cards(idle_cards=()),
                        "xid": {"reader_up": 0, "events": 3,
                                "last_event_ts": time.time()}})
    hits = wait_rule(stack, by_uid["gpu-xid-event"], timeout=180)
    check("counter 增长后 Xid 事件告警触发",
          len(hits or []) == 1 and (hits or [{}])[0].get("xid") == "79", hits)
    state = stack.wait_rule_state("gpu-xid-reader-down", {"firing", "alerting"}, timeout=180)
    check("读取器不可用时 Xid 读取器告警触发", state in ("firing", "alerting"), state)
    text = stack.wait_message("GPU Xid", timeout=180)
    check("mock 飞书收到 Xid 事件告警", bool(text), "no message")


def check_node_faults(stack, rules):
    section("节点资源告警")
    by_uid = rules_by_uid(rules)
    stack.set_scenario({
        "gpu_count": 8,
        "last_success_age": 3,
        "node": {
            "mem_total": 128000000000,
            "mem_available": 2000000000,  # 1.5%
            "fs_size": 500000000000,
            "fs_avail": 20000000000,  # 4%
        },
    })
    hits = wait_rule(stack, by_uid["node-memory-low"], timeout=150)
    check("内存紧缺规则命中", len(hits or []) == 1, hits)
    hits = wait_rule(stack, by_uid["node-root-fs-low"], timeout=150)
    check("根分区不足规则命中", len(hits or []) == 1, hits)
    state = stack.wait_rule_state("node-memory-low", {"firing", "alerting"})
    check("Node Memory Low 进入 firing", state in ("firing", "alerting"), state)
    text = stack.wait_message("Node Memory Low")
    check("mock 飞书收到内存告警", bool(text), "no message")

    section("node_exporter 离线")
    stack.stop("fake-node")
    result = stack.wait_metric('up{job="node-nodes"} == 0', timeout=180)
    check("node-nodes 目标变为 down", len(result) == 1, result)
    state = stack.wait_rule_state("node-exporter-down", {"firing", "alerting"}, timeout=180)
    check("Node Exporter Down 进入 firing", state in ("firing", "alerting"), state)
    text = stack.wait_message("Node Exporter Down", timeout=180)
    check("mock 飞书收到 node_exporter 离线告警", bool(text), "no message")
    # 资源规则此时没有数据，noDataState: OK 表示不应继续保持 firing
    state = stack.wait_rule_state(
        "node-memory-low", {"inactive", "normal", "nodata", "pending"}, timeout=150
    )
    check("无数据时资源告警不再 firing",
          state in ("inactive", "normal", "nodata", "pending"), state)


def main():
    def _terminate(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, _terminate)
    if not shutil.which("docker"):
        print("  SKIP  docker 不可用")
        print("\nmonitoring: 0 passed, 0 failed, 1 skipped")
        return 0
    try:
        import yaml  # noqa: F401
    except ImportError:
        print("ERROR: pyyaml is required for the monitoring suite", file=sys.stderr)
        return 2

    rules = load_rules_yaml()
    check_no_forbidden_alerts(rules)

    stack = Stack()
    try:
        stack.prepare()

        # The shortened copy must differ from the real rules only in `for:`.
        original = stack.original_rules
        shortened = stack.shortened_rules
        diff_ok = True
        orig_lines = original.splitlines()
        short_lines = shortened.splitlines()
        if len(orig_lines) != len(short_lines):
            diff_ok = False
        else:
            for a, b in zip(orig_lines, short_lines):
                if a != b and not (a.strip().startswith("for:") and b.strip() == "for: 10s"):
                    diff_ok = False
                    break
        section("测试夹具：只缩短 for 时长")
        check("测试用 rules.yml 只改了 for", diff_ok, "unexpected difference")

        stack.start_all()
        if not stack.wait_http("http://127.0.0.1:%d/-/ready" % stack.port["prometheus"],
                               name="prometheus"):
            return 1
        if not stack.wait_http("http://127.0.0.1:%d/api/health" % stack.port["grafana"],
                               name="grafana", timeout=180):
            return 1

        check_promtool_rules(rules)
        check_rule_provisioning(stack, rules)
        # Grafana needs a moment to provision the dashboards after startup.
        deadline = time.time() + 60
        while time.time() < deadline:
            if stack.grafana("/api/search?type=dash-db&limit=100"):
                break
            time.sleep(2)
        check_baseline(stack, rules)
        check_dashboards(stack, rules)
        check_gpu_faults(stack, rules)
        check_xid(stack, rules)
        check_node_faults(stack, rules)
    finally:
        stack.cleanup()

    print("\nmonitoring: %d passed, %d failed, %d skipped" % (PASS, FAIL, SKIP))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
