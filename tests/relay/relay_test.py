#!/usr/bin/env python3
"""Tests for server/feishu-relay/relay.py.

Runs the relay as a subprocess against a mock Feishu endpoint, so it exercises
the real HTTP behaviour: message rendering, truncation, the optional 加签
signature and keyword, error propagation (a Feishu rejection must surface as
5xx so Grafana marks the notification failed), multi-target fan-out, and that
malformed requests (bad Content-Length, oversized or non-object bodies) are
rejected before anything reaches Feishu.

No network access and no Feishu credentials required.
"""

import base64
import hashlib
import hmac
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
RELAY = os.path.join(REPO, "server", "feishu-relay", "relay.py")

PASS = 0
FAIL = 0
SKIP = 0
RELAY_PORT = 0
FEISHU_PORT = 0
PROM_PORT = 0
received = []
FEISHU_MODE = {"mode": "ok"}


def ok(name):
    global PASS
    print("  PASS  %s" % name, flush=True)
    PASS += 1


def bad(name, detail=""):
    global FAIL
    print("  FAIL  %s  %s" % (name, detail), flush=True)
    FAIL += 1


def check(name, condition, detail=""):
    ok(name) if condition else bad(name, detail)


def section(title):
    print("\n== %s " % title, flush=True)


class MockFeishu(BaseHTTPRequestHandler):
    """Stands in for https://open.feishu.cn/open-apis/bot/v2/hook/<token>."""

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            received.append(json.loads(body))
        except ValueError:
            received.append({"__raw__": body.decode("utf-8", "replace")})

        if self.path.startswith("/cgi-bin/webhook/send"):
            rejected = FEISHU_MODE["mode"] == "wecom_reject"
            payload = json.dumps({"errcode": 93000 if rejected else 0,
                                  "errmsg": "invalid webhook" if rejected else "ok"}).encode()
            self.send_response(200)
        elif FEISHU_MODE["mode"] == "reject":
            payload = json.dumps({"code": 19021, "msg": "sign match fail"}).encode()
            self.send_response(200)
        elif FEISHU_MODE["mode"] == "http500":
            payload = b"boom"
            self.send_response(500)
        else:
            payload = json.dumps({"code": 0, "msg": "success"}).encode()
            self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *a):
        pass


class MockPrometheus(BaseHTTPRequestHandler):
    """Minimal /api/v1/query responder for gpu_process_info enrichment."""

    def do_GET(self):
        result = [
            {"metric": {"__name__": "gpu_process_info", "node": "S53", "gpu_index": "0",
                        "pid": "382656", "container": "liangquanfeng", "command": "pt_main_thread"},
             "value": [0, "1"]},
            {"metric": {"__name__": "gpu_process_info", "node": "S53", "gpu_index": "1",
                        "pid": "382675", "container": "luowang", "command": "pt_main_thread"},
             "value": [0, "1"]},
        ]
        payload = json.dumps({"status": "success", "data": {"resultType": "vector", "result": result}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *a):
        pass


def is_free(port):
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def pick_port(start):
    for port in range(start, start + 60):
        if is_free(port):
            return port
    raise RuntimeError("no free port near %d" % start)


def start_relay(**env_overrides):
    env = dict(os.environ)
    env.update({
        "LISTEN_PORT": str(RELAY_PORT),
        "FEISHU_WEBHOOK_URL": "http://127.0.0.1:%d/open-apis/bot/v2/hook/test" % FEISHU_PORT,
        "HTTP_TIMEOUT": "5",
    })
    env.update(env_overrides)
    proc = subprocess.Popen(
        [sys.executable, RELAY],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    for _ in range(120):
        try:
            with socket.create_connection(("127.0.0.1", RELAY_PORT), timeout=0.2):
                return proc
        except OSError:
            if proc.poll() is not None:
                raise RuntimeError("relay exited early: %s" % proc.stdout.read())
            time.sleep(0.05)
    raise RuntimeError("relay did not start")


def stop(proc):
    proc.send_signal(signal.SIGINT)
    try:
        out = proc.communicate(timeout=5)[0]
    except subprocess.TimeoutExpired:
        proc.kill()
        out = ""
    return out or ""


def post(payload, path="/webhook"):
    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        "http://127.0.0.1:%d%s" % (RELAY_PORT, path),
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, raw


def post_raw(content_length, body=b""):
    """POST /webhook over a hand-built request so Content-Length can be malformed.

    Returns (status, parsed-body) like post(); a missing/unreadable response is
    reported as status 0 so the calling check fails instead of the suite crashing.
    """
    request = (
        "POST /webhook HTTP/1.1\r\n"
        "Host: 127.0.0.1\r\n"
        "Content-Type: application/json\r\n"
        "Content-Length: %s\r\n\r\n" % content_length
    ).encode() + body
    try:
        with socket.create_connection(("127.0.0.1", RELAY_PORT), timeout=5) as s:
            s.sendall(request)
            data = b""
            while True:  # relay speaks HTTP/1.0, so it closes after the response
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
    except OSError as exc:
        return 0, {"reason": "no response: %s" % exc}
    try:  # a crashed handler closes the socket without any response
        head, _, response = data.partition(b"\r\n\r\n")
        return int(head.split(b" ")[1]), json.loads(response.decode())
    except (IndexError, ValueError):
        return 0, {"reason": "empty or malformed response", "raw": data[:200].decode("utf-8", "replace")}


GRAFANA_FIRING = {
    "receiver": "gpu-webhook",
    "status": "firing",
    "alerts": [{
        "status": "firing",
        "labels": {"alertname": "GPU Node Down", "instance": "10.0.0.10:9745",
                   "job": "gpu-nodes", "node": "S12", "severity": "critical"},
        "annotations": {"summary": "GPU 节点离线: 10.0.0.10:9745",
                        "description": "节点 10.0.0.10:9745 已超过 1 分钟无法连接，GPU 监控中断。"},
        "startsAt": "2026-11-17T15:18:15Z",
        "endsAt": "0001-01-01T00:00:00Z",
        "fingerprint": "19fab50",
        # Mock link only; real links use Grafana's GF_SERVER_ROOT_URL.
        "generatorURL": "http://grafana:3000/alerting/grafana/gpu-node-down/view",
    }],
    "groupLabels": {},
    "commonLabels": {"alertname": "GPU Node Down"},
    "commonAnnotations": {},
    "externalURL": "http://grafana:3000",
    "version": "1",
    "title": "[FIRING:1] GPU Node Down",
    "state": "alerting",
    "message": "GPU 节点离线",
}


def clone(obj):
    return json.loads(json.dumps(obj))


def long_payload():
    """Enough long UTF-8 node names to exceed both bots' text limits."""
    payload = clone(GRAFANA_FIRING)
    payload["alerts"] = []
    for i in range(100):
        alert = clone(GRAFANA_FIRING["alerts"][0])
        alert["labels"]["node"] = "节点%03d-%s" % (i, "长" * 30)
        payload["alerts"].append(alert)
    return payload


def main():
    global RELAY_PORT, FEISHU_PORT, PROM_PORT
    if not os.path.isfile(RELAY):
        print("ERROR: relay not found at %s" % RELAY, file=sys.stderr)
        return 2

    RELAY_PORT = int(os.environ.get("RELAY_TEST_PORT") or pick_port(18800))
    FEISHU_PORT = pick_port(RELAY_PORT + 1)
    PROM_PORT = pick_port(FEISHU_PORT + 1)
    if not (is_free(RELAY_PORT) and is_free(FEISHU_PORT)):
        print("ERROR: ports %d/%d busy" % (RELAY_PORT, FEISHU_PORT), file=sys.stderr)
        return 2

    feishu = ThreadingHTTPServer(("127.0.0.1", FEISHU_PORT), MockFeishu)
    threading.Thread(target=feishu.serve_forever, daemon=True).start()
    prometheus = ThreadingHTTPServer(("127.0.0.1", PROM_PORT), MockPrometheus)
    threading.Thread(target=prometheus.serve_forever, daemon=True).start()

    # ------------------------------------------------------------ rendering
    section("消息渲染")
    proc = start_relay()
    code, body = post(GRAFANA_FIRING)
    check("firing 转发返回 200", code == 200, str(body))
    check("飞书收到 1 条", len(received) == 1, str(len(received)))
    msg = received[0]
    check("msg_type 为 text", msg.get("msg_type") == "text", str(list(msg)))
    text = msg["content"]["text"]
    check("含【告警】", "【告警】" in text, text[:60])
    check("含 alertname", "GPU Node Down" in text)
    check("含 node 标签", "S12" in text)
    check("含问题摘要", "GPU 节点离线" in text, text)
    check("含 Grafana 详情链接", "详情：http://grafana:3000/alerting/grafana/gpu-node-down/view" in text, text)
    check("不展开 description", "GPU 监控中断" not in text)
    check("无 emoji 和未渲染模板变量", "🔥" not in text and "{{" not in text and "$labels" not in text)

    received.clear()
    resolved = clone(GRAFANA_FIRING)
    resolved["status"] = "resolved"
    resolved["alerts"][0]["status"] = "resolved"
    resolved["alerts"][0]["endsAt"] = "2026-11-17T15:19:15Z"
    resolved["title"] = "[RESOLVED] GPU Node Down"
    code, body = post(resolved)
    check("resolved 也发送", code == 200 and len(received) == 1, "%s %s" % (code, body))
    text = received[0]["content"]["text"]
    check("恢复消息使用【恢复】且不展开说明", "【恢复】" in text and "GPU 监控中断" not in text, text)
    check("恢复消息带节点且无 emoji", "S12" in text and "✅" not in text, text)
    check("恢复消息也带详情链接", "详情：http://grafana:3000/alerting/grafana/gpu-node-down/view" in text, text)

    received.clear()
    mixed = clone(GRAFANA_FIRING)
    recovered = clone(GRAFANA_FIRING["alerts"][0])
    recovered["status"] = "resolved"
    recovered["labels"].update(node="S750", gpu_index="6")
    firing = clone(GRAFANA_FIRING["alerts"][0])
    firing["labels"].update(node="S53", gpu_index="2")
    mixed["alerts"] = [firing, recovered]
    post(mixed)
    check("混合载荷拆成两条消息", len(received) == 2, str(len(received)))
    firing_texts = [m["content"]["text"] for m in received if "【告警】" in m["content"]["text"]]
    resolved_texts = [m["content"]["text"] for m in received if "【恢复】" in m["content"]["text"]]
    check("触发和恢复各一条", len(firing_texts) == 1 and len(resolved_texts) == 1,
          str([m["content"]["text"][:20] for m in received]))
    if firing_texts and resolved_texts:
        check("触发消息不含恢复节点", "S53" in firing_texts[0] and "S750" not in firing_texts[0], firing_texts[0])
        check("恢复消息不含触发节点", "S750" in resolved_texts[0] and "S53" not in resolved_texts[0], resolved_texts[0])

    received.clear()
    grouped = clone(GRAFANA_FIRING)
    grouped["alerts"] = []
    for gpu_index in ("0", "1", "3"):
        alert = clone(GRAFANA_FIRING["alerts"][0])
        alert["labels"].update(node="S38", gpu_index=gpu_index)
        grouped["alerts"].append(alert)
    post(grouped)
    text = received[0]["content"]["text"]
    check("同节点多卡合并为一行", "S38：GPU0 GPU1 GPU3" in text, text)
    check("节点名不重复", text.count("S38") == 1, text)

    section("多条与超长消息")
    received.clear()
    many = clone(GRAFANA_FIRING)
    many["alerts"] = []
    for i in range(20):
        alert = clone(GRAFANA_FIRING["alerts"][0])
        alert["labels"]["node"] = "S%d" % i
        many["alerts"].append(alert)
    post(many)
    text = received[0]["content"]["text"]
    check("所有告警节点都保留", "S0" in text and "S19" in text, text[-100:])
    check("不按 8 条截断且不汇总", "另有" not in text and "🔥" not in text, text[-100:])

    received.clear()
    post(long_payload())
    text = received[0]["content"]["text"]
    check("超长被截断", len(text) <= 3000 and text.endswith("（已截断）"), str(len(text)))
    stop(proc)

    # -------------------------------------------------------------- signing
    section("加签（机器人安全设置）")
    secret = "SIGN_SECRET_ABC"
    received.clear()
    proc = start_relay(FEISHU_SIGN_SECRET=secret)
    post(GRAFANA_FIRING)
    msg = received[0]
    ts, sign = msg.get("timestamp"), msg.get("sign")
    expected = base64.b64encode(
        hmac.new(("%s\n%s" % (ts, secret)).encode(), digestmod=hashlib.sha256).digest()
    ).decode()
    check("带 timestamp", bool(ts), str(ts))
    check("签名与飞书文档算法一致", sign == expected, "%s vs %s" % (sign, expected))
    stop(proc)

    section("自定义关键词")
    received.clear()
    proc = start_relay(FEISHU_KEYWORD="GPU监控")
    post(GRAFANA_FIRING)
    check("消息以关键词开头", received[0]["content"]["text"].startswith("GPU监控"))
    stop(proc)

    # --------------------------------------------------------------- errors
    section("错误处理")
    FEISHU_MODE["mode"] = "reject"
    proc = start_relay()
    code, body = post(GRAFANA_FIRING)
    check("飞书 code!=0 -> relay 502", code == 502, "%s %s" % (code, body))
    check("拒绝原因透传", "sign match fail" in json.dumps(body, ensure_ascii=False), str(body))
    stop(proc)

    FEISHU_MODE["mode"] = "http500"
    proc = start_relay()
    code, _ = post(GRAFANA_FIRING)
    check("飞书 HTTP 500 -> relay 502", code == 502, str(code))
    stop(proc)
    FEISHU_MODE["mode"] = "ok"

    proc = start_relay()
    code, _ = post(GRAFANA_FIRING, path="/nope")
    check("未知路径 404", code == 404, str(code))
    code, _ = post(GRAFANA_FIRING)
    check("正常路径不受影响", code == 200, str(code))

    section("畸形请求必须被 400/413 拒绝且不触达飞书")
    received.clear()

    code, body = post_raw("abc")
    check("Content-Length 非数字 -> 400",
          code == 400 and "Content-Length" in body.get("reason", ""), "%s %s" % (code, body))
    code, body = post_raw("-5")
    check("Content-Length 为负 -> 400", code == 400, "%s %s" % (code, body))
    # No body is sent at all: the relay must answer from the header alone, not
    # wait for bytes that never come (a wrong implementation times out -> status 0).
    code, body = post_raw((1 << 20) + 1)
    check("Content-Length 超过 1 MiB -> 413 且不等待 body",
          code == 413 and "1048576" in body.get("reason", ""), "%s %s" % (code, body))
    for name, body in (("JSON 数组", b"[1,2,3]"), ("JSON 字符串", b'"x"')):
        code, resp = post_raw(len(body), body)
        check("%s -> 400（必须是 JSON object）" % name,
              code == 400 and "JSON object" in resp.get("reason", ""), "%s %s" % (code, resp))
    check("被拒绝的请求都未触达飞书", len(received) == 0, str(received))

    code, _ = post(GRAFANA_FIRING)
    check("relay 仍然存活且正常转发", code == 200 and len(received) == 1,
          "%s received=%d" % (code, len(received)))
    out = stop(proc)
    check("畸形请求未在日志留下 Traceback", "Traceback" not in out, out[-400:])
    received.clear()

    section("未配置机器人地址")
    proc = start_relay(FEISHU_WEBHOOK_URL="")
    code, _ = post(GRAFANA_FIRING)
    check("POST 返回 500（Grafana 会记为失败）", code == 500, str(code))
    try:
        with urllib.request.urlopen(
            "http://127.0.0.1:%d/healthz" % RELAY_PORT, timeout=5
        ) as resp:
            hcode = resp.status
    except urllib.error.HTTPError as exc:
        hcode = exc.code
    check("/healthz 返回 503", hcode == 503, str(hcode))
    stop(proc)

    section("多目标（两个群）")
    received.clear()
    good = "http://127.0.0.1:%d/hook-a" % FEISHU_PORT
    dead = "http://127.0.0.1:1/hook-b"
    proc = start_relay(FEISHU_WEBHOOK_URL="%s,%s" % (good, dead))
    code, _ = post(GRAFANA_FIRING)
    check("一成功一失败 -> 502", code == 502, str(code))
    check("成功目标确实收到", len(received) == 1, str(len(received)))
    stop(proc)

    received.clear()
    proc = start_relay(FEISHU_WEBHOOK_URL="%s,%s" % (good, good))
    code, _ = post(GRAFANA_FIRING)
    check("两目标都成功 -> 200", code == 200, str(code))
    check("各收到 1 条", len(received) == 2, str(len(received)))
    out = stop(proc)
    check("启动日志报告目标数", "2 target(s)" in out and "'feishu': 2" in out, out[:160])

    section("企业微信（WeCom）")
    received.clear()
    wecom = "http://127.0.0.1:%d/cgi-bin/webhook/send?key=test" % FEISHU_PORT
    proc = start_relay(FEISHU_WEBHOOK_URL="", WECOM_WEBHOOK_URL=wecom)
    code, body = post(GRAFANA_FIRING)
    check("企微转发返回 200", code == 200, str(body))
    check("企微收到 1 条", len(received) == 1, str(len(received)))
    msg = received[0]
    check("msgtype 为 text", msg.get("msgtype") == "text", str(list(msg)))
    check("企微信封是 text.content", "content" in msg.get("text", {}), str(msg))
    check("不是飞书信封", "msg_type" not in msg and "content" not in msg, str(list(msg)))
    text = msg["text"]["content"]
    check("含告警标题和节点", "GPU Node Down" in text and "S12" in text, text[:100])

    post(long_payload())
    text = received[-1]["text"]["content"]
    check("企微文本不超过 2048 个 UTF-8 字节", len(text.encode("utf-8")) <= 2048,
          str(len(text.encode("utf-8"))))
    check("企微截断保留提示且不切断汉字", text.endswith("（已截断）"), text[-30:])

    FEISHU_MODE["mode"] = "wecom_reject"
    code, body = post(GRAFANA_FIRING)
    check("企微 errcode!=0 -> relay 502", code == 502, str(code))
    check("企微拒绝原因透传", "invalid webhook" in json.dumps(body), str(body))
    FEISHU_MODE["mode"] = "ok"
    out = stop(proc)
    check("启动日志包含企微目标", "'wecom': 1" in out, out[:160])
    received.clear()

    section("空转告警补充占卡容器")
    proc = start_relay(PROMETHEUS_URL="http://127.0.0.1:%d" % PROM_PORT)
    idle = clone(GRAFANA_FIRING)
    idle["commonLabels"]["alertname"] = "GPU Idle Holding Lock"
    idle["alerts"] = []
    for gpu_index in ("0", "1"):
        alert = clone(GRAFANA_FIRING["alerts"][0])
        alert["labels"].update(node="S53", gpu_index=gpu_index)
        idle["alerts"].append(alert)
    post(idle)
    text = received[0]["content"]["text"]
    check("GPU0 标注占卡容器", "GPU0(liangquanfeng)" in text, text)
    check("GPU1 标注占卡容器", "GPU1(luowang)" in text, text)
    stop(proc)

    received.clear()
    proc = start_relay(PROMETHEUS_URL="http://127.0.0.1:1")
    code, _ = post(idle)
    check("Prometheus 不可达不阻断告警", code == 200 and len(received) == 1, str(code))
    check("查不到容器时保留卡号", "GPU0" in received[0]["content"]["text"], received[0]["content"]["text"])
    stop(proc)
    prometheus.shutdown()

    feishu.shutdown()
    print("\nrelay: %d passed, %d failed, %d skipped" % (PASS, FAIL, SKIP))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
