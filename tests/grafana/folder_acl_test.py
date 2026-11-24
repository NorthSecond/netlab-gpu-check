#!/usr/bin/env python3
"""folder-acl.py keeps "Admin 目录匿名不可见" reproducible.

Folder permissions live in grafana.db, not in the provisioning files, so a fresh
volume silently loses them. This suite proves three things against a real Grafana
container (no mocks):

  * the repository's default really is wide open (anonymous sees the Admin
    folder) - that is the state a rebuilt volume falls back to;
  * running the job hides it, idempotently, and re-applies it after drift;
  * the job is not a data-plane control: an anonymous visitor can still query
    the Prometheus datasource for any metric.

Requirements: docker + python3 (stdlib). Image: grafana/grafana:13.0.1.
"""

import base64
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
PROVISIONING = os.path.join(REPO, "server", "grafana", "provisioning")
JOB = os.path.join(REPO, "server", "grafana", "folder-acl.py")
CONFIG = os.path.join(REPO, "server", "grafana", "folder-acl.json")

GRAFANA_IMAGE = os.environ.get("GRAFANA_IMAGE", "grafana/grafana:13.0.1")
PROM_IMAGE = os.environ.get("PROMETHEUS_IMAGE", "prom/prometheus:v3.11.3")
PROM_CONFIG = os.path.join(REPO, "server", "prometheus.yml")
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


def run(cmd, timeout=180):
    return subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=timeout)


class Grafana:
    def __init__(self):
        self.run_id = "%d-%d" % (os.getpid(), int(time.time()) % 100000)
        self.net = "gpucheck-acl-net-%s" % self.run_id
        self.name = "gpucheck-acl-grafana-%s" % self.run_id
        self.prom = "gpucheck-acl-prom-%s" % self.run_id
        self.volume = "gpucheck-acl-data-%s" % self.run_id
        self.port = None

    def start(self):
        run(["docker", "network", "create", self.net])
        run(["docker", "volume", "create", self.volume])
        result = run(
            [
                "docker", "run", "-d", "--name", self.name, "--network", self.net,
                "--label", "gpucheck.acl=%s" % self.run_id,
                "-p", "127.0.0.1:0:3000",
                "-e", "ALERT_RELAY_URL=http://relay:8080/webhook",
                "-e", "GF_AUTH_ANONYMOUS_ENABLED=true",
                "-e", "GF_AUTH_ANONYMOUS_ORG_ROLE=Viewer",
                "-e", "GF_SECURITY_ADMIN_PASSWORD=admin",
                "-v", "%s:/etc/grafana/provisioning:ro" % PROVISIONING,
                "-v", "%s:/var/lib/grafana" % self.volume,
                GRAFANA_IMAGE,
            ]
        )
        if result.returncode != 0:
            raise RuntimeError(result.stderr)
        # A real datasource backend, so "anonymous can query" is a 200 and not a
        # 400 caused by an unreachable Prometheus.
        run([
            "docker", "run", "-d", "--name", self.prom, "--network", self.net,
            "--network-alias", "prometheus",
            "--label", "gpucheck.acl=%s" % self.run_id,
            "-v", "%s:/etc/prometheus/prometheus.yml:ro" % PROM_CONFIG,
            PROM_IMAGE, "--config.file=/etc/prometheus/prometheus.yml",
        ])
        out = run(["docker", "port", self.name, "3000/tcp"]).stdout.strip()
        self.port = int(out.splitlines()[0].rsplit(":", 1)[1])

    def cleanup(self):
        run(["docker", "rm", "-f", self.prom])
        run(["docker", "rm", "-f", self.name])
        run(["docker", "volume", "rm", "-f", self.volume])
        run(["docker", "network", "rm", self.net])

    # ---------------------------------------------------------------- helpers
    def url(self, path):
        return "http://127.0.0.1:%d%s" % (self.port, path)

    def request(self, path, method="GET", payload=None, user=None, password="admin"):
        data = json.dumps(payload).encode() if payload is not None else None
        request = urllib.request.Request(self.url(path), data=data, method=method)
        if user:
            token = base64.b64encode(("%s:%s" % (user, password)).encode()).decode()
            request.add_header("Authorization", "Basic " + token)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(request, timeout=10) as resp:
            body = resp.read().decode()
        return json.loads(body) if body.strip() else {}

    def anon_status(self, path):
        try:
            self.request(path)
            return 200
        except urllib.error.HTTPError as exc:
            return exc.code

    def wait_ready(self, timeout=180):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                self.request("/api/health")
                folders = self.request("/api/folders", user="admin")
                if any(f.get("title") == "Admin" for f in folders):
                    return True
            except Exception:  # noqa: BLE001
                pass
            time.sleep(1)
        return False

    def admin_folder_uid(self):
        for folder in self.request("/api/folders", user="admin"):
            if folder.get("title") == "Admin":
                return folder["uid"]
        raise RuntimeError("Admin folder missing")

    def reset_acl_to_default(self):
        """What a fresh Grafana gives a new folder: org roles can view it."""
        uid = self.admin_folder_uid()
        self.request(
            "/api/folders/%s/permissions" % uid,
            method="POST",
            payload={
                "items": [
                    {"role": "Admin", "permission": 4},
                    {"role": "Editor", "permission": 2},
                    {"role": "Viewer", "permission": 1},
                ]
            },
            user="admin",
        )

    def create_service_account_token(self):
        """Real service account + token, the recommended way to authenticate."""
        account = self.request(
            "/api/serviceaccounts",
            method="POST",
            payload={"name": "gpu-acl-test", "role": "Admin", "isDisabled": False},
            user="admin",
        )
        token = self.request(
            "/api/serviceaccounts/%s/tokens" % account["id"],
            method="POST",
            payload={"name": "t1"},
            user="admin",
        )
        return token["key"]

    def run_job(self, config=CONFIG, password="admin", token=None):
        return run(
            [
                "docker", "run", "--rm", "--network", self.net,
                "-v", "%s:/app/folder-acl.py:ro" % JOB,
                "-v", "%s:/app/folder-acl.json:ro" % config,
                "-e", "GRAFANA_URL=http://%s:3000" % self.name,
                "-e", "GRAFANA_USER=admin",
                "-e", "GRAFANA_PASSWORD=%s" % password,
                "-e", "GRAFANA_TOKEN=%s" % (token or ""),
                "-e", "STARTUP_TIMEOUT=60",
                PYTHON_IMAGE, "python", "-u", "/app/folder-acl.py",
            ]
        )


def main():
    def _terminate(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, _terminate)
    if not shutil.which("docker"):
        print("  SKIP  docker 不可用")
        print("\ngrafana-acl: 0 passed, 0 failed, 1 skipped")
        return 0

    tmp = tempfile.mkdtemp(prefix="gpu-acl-test-")
    grafana = Grafana()
    try:
        section("起一个真实 Grafana（仓库 provisioning + 匿名 Viewer）")
        grafana.start()
        if not grafana.wait_ready():
            bad("Grafana 未就绪")
            return 1
        ok("Grafana 就绪，Admin 目录已 provision")

        section("仓库默认状态：目录权限默认放开（重建 volume 会回到这里）")
        boards = [b["uid"] for b in grafana.request("/api/search?type=dash-db")]
        check("匿名能列出 Admin 目录的看板", "gpu-overview-v2" in boards, boards)
        check("匿名能打开 Admin 看板", grafana.anon_status("/api/dashboards/uid/gpu-overview-v2") == 200)
        check("匿名能打开 Public 看板", grafana.anon_status("/api/dashboards/uid/gpu-public-v1") == 200)

        section("跑一次 folder-acl 作业")
        result = grafana.run_job()
        check("退出码 0", result.returncode == 0, (result.stdout + result.stderr)[-500:])
        check("报告已应用", "permissions applied" in result.stdout, result.stdout[-300:])

        section("应用后：Admin 目录对匿名关闭，Public 不受影响")
        boards = [b["uid"] for b in grafana.request("/api/search?type=dash-db")]
        check("匿名列表里没有 Admin 看板", "gpu-overview-v2" not in boards, boards)
        check("新增的 node-detail 也一并在内", "node-detail" not in boards, boards)
        check("匿名打开 Admin 看板被拒", grafana.anon_status("/api/dashboards/uid/gpu-overview-v2") == 403,
              grafana.anon_status("/api/dashboards/uid/gpu-overview-v2"))
        check("匿名打开 node-detail 被拒", grafana.anon_status("/api/dashboards/uid/node-detail") == 403,
              grafana.anon_status("/api/dashboards/uid/node-detail"))
        check("匿名打开 Public 看板仍为 200", grafana.anon_status("/api/dashboards/uid/gpu-public-v1") == 200)
        acl = grafana.request("/api/folders/%s/permissions" % grafana.admin_folder_uid(), user="admin")
        check("ACL 只剩声明的那一条", [(e.get("role"), e.get("permissionName")) for e in acl if not e.get("inherited")],
              [("Admin", "Admin")])

        section("幂等：再跑一次不改东西")
        result = grafana.run_job()
        check("退出码 0", result.returncode == 0, (result.stdout + result.stderr)[-500:])
        check("识别为已一致", "already matches" in result.stdout, result.stdout[-300:])

        section("漂移：有人手工放开了权限，下一次 up 会纠正")
        grafana.reset_acl_to_default()
        check("手工放开后匿名又能看到", grafana.anon_status("/api/dashboards/uid/gpu-overview-v2") == 200)
        result = grafana.run_job()
        check("作业退出码 0", result.returncode == 0, (result.stdout + result.stderr)[-300:])
        check("漂移已被纠正", grafana.anon_status("/api/dashboards/uid/gpu-overview-v2") == 403)

        section("作业不是数据面控制（目录权限挡不住查询；这是已接受的决策）")
        status = None
        try:
            grafana.request(
                "/api/ds/query",
                method="POST",
                payload={
                    "queries": [
                        {
                            "refId": "A",
                            "datasource": {"uid": "prometheus", "type": "prometheus"},
                            "expr": "count(gpu_process_info)",
                            "instant": True,
                            "range": False,
                        }
                    ],
                    "from": "now-5m",
                    "to": "now",
                },
            )
            status = 200
        except urllib.error.HTTPError as exc:
            status = exc.code
        check("匿名仍可 POST /api/ds/query（已接受的数据面暴露，见 README 决策记录）", status == 200, status)

        section("失败路径：管理员口令不对")
        result = grafana.run_job(password="wrong-password")
        check("退出码非 0", result.returncode != 0, result.returncode)
        check("提示了密码只在首次初始化的坑", "GF_SECURITY_ADMIN_PASSWORD" in result.stderr,
              result.stderr[-300:])

        section("服务账号 token：不依赖管理员口令（推荐）")
        token = grafana.create_service_account_token()
        grafana.reset_acl_to_default()
        check("先确保匿名又能看到", grafana.anon_status("/api/dashboards/uid/gpu-overview-v2") == 200)
        result = grafana.run_job(password="stale-password", token=token)
        check("口令是错的也能成功（token 优先）", result.returncode == 0,
              (result.stdout + result.stderr)[-400:])
        check("报告已应用", "permissions applied" in result.stdout, result.stdout[-200:])
        check("ACL 已生效", grafana.anon_status("/api/dashboards/uid/gpu-overview-v2") == 403)

        section("失败路径：token 无效")
        result = grafana.run_job(token="glsa_definitely-not-a-real-token")
        check("退出码非 0", result.returncode != 0, result.returncode)
        check("提示 token 无效/过期", "GRAFANA_TOKEN" in result.stderr, result.stderr[-300:])

        section("失败路径：配置里写了不存在的权限名")
        bad_config = os.path.join(tmp, "bad.json")
        with open(bad_config, "w") as handle:
            json.dump({"folders": {"Admin": {"items": [{"role": "Admin", "permission": "GOD"}]}}}, handle)
        result = grafana.run_job(config=bad_config)
        check("退出码非 0", result.returncode != 0, result.returncode)
        check("指出非法权限名", "unknown permission" in result.stderr, result.stderr[-300:])

        section("失败路径：配置里写了不存在的 team（Grafana 拒绝创建）")
        missing_team = os.path.join(tmp, "missing-team.json")
        with open(missing_team, "w") as handle:
            json.dump({"folders": {"Admin": {"items": [{"team": "no-such-team", "permission": "View"}]}}},
                      handle)
        result = grafana.run_job(config=missing_team)
        check("退出码非 0（读回校验失败）", result.returncode != 0, result.returncode)
        check("说明 Grafana 拒绝了该 ACL", "applying ACL" in result.stderr, result.stderr[-400:])
    finally:
        grafana.cleanup()
        shutil.rmtree(tmp, ignore_errors=True)

    print("\ngrafana-acl: %d passed, %d failed, %d skipped" % (PASS, FAIL, SKIP))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
