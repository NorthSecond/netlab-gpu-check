#!/usr/bin/env python3
"""Grafana -> Feishu (Lark) / WeCom (企业微信) notification relay.

Why this exists
---------------
Grafana has no native Feishu/Lark or WeCom contact point, and both bot APIs
accept only their own envelope:

    Feishu: {"msg_type": "text", "content": {"text": "..."}}
    WeCom:  {"msgtype": "text", "text": {"content": "..."}}

Grafana's webhook contact point sends its own JSON ({"receiver": ..., "alerts":
[...]}), which neither API accepts. This relay receives the Grafana payload,
renders a readable message and forwards it to one or more bots on either
platform. WeCom limits text content to 2048 UTF-8 bytes; Feishu messages are
truncated by characters instead.

It also replaces the old workflow: the Feishu "BotBuilder" trigger URLs
(https://www.feishu.cn/flow/api/trigger-webhook/...) were shut down by Feishu on
2026-06-30 and now answer HTTP 403 {"服务已下线"}. Custom bots live at
https://open.feishu.cn/open-apis/bot/v2/hook/<token> instead.

Configuration (environment)
---------------------------
FEISHU_WEBHOOK_URL   One or more custom-bot webhook URLs (comma separated).
FEISHU_SIGN_SECRET   Optional per-URL signature secrets ("加签"), same order;
                     use an empty slot for bots without signing.
FEISHU_KEYWORD       Optional per-URL keyword ("自定义关键词"), same order. The
                     message is prefixed with it, as Feishu requires the keyword
                     to appear in the text.
WECOM_WEBHOOK_URL    One or more WeCom bot webhook URLs (comma separated), e.g.
                     https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...
                     WeCom needs no separate signature or keyword setting.
LISTEN_PORT          Default 8080.

Endpoints
---------
POST /webhook   Grafana contact point target. The body must be a JSON object of
                at most MAX_BODY_BYTES; anything else is answered 400/413 and is
                never forwarded to a bot.
GET  /healthz   Liveness probe (200 when at least one bot URL is configured).
"""

import base64
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "8080"))
HTTP_TIMEOUT = float(os.environ.get("HTTP_TIMEOUT", "10"))
# Empty disables process enrichment (used by tests); compose points this at the
# Prometheus container so idle alerts can name the occupying containers.
PROMETHEUS_URL = os.environ.get("PROMETHEUS_URL", "").rstrip("/")
# Feishu rejects very long text messages; keep well below the limit.
MAX_TEXT_CHARS = 3000
# WeCom's text content limit is 2048 UTF-8 bytes, not characters.
WECOM_MAX_TEXT_BYTES = 2048
# Largest request body we are willing to read; checked before reading so a caller
# cannot make us buffer an arbitrary amount of data.
MAX_BODY_BYTES = 1 << 20


def _split(value):
    return [part.strip() for part in (value or "").split(",")]


def load_targets():
    """Return every configured bot, keeping its platform and Feishu options."""
    urls = [u for u in _split(os.environ.get("FEISHU_WEBHOOK_URL", "")) if u]
    secrets = _split(os.environ.get("FEISHU_SIGN_SECRET", ""))
    keywords = _split(os.environ.get("FEISHU_KEYWORD", ""))

    def pick(values, index):
        return values[index] if index < len(values) else ""

    targets = [
        {"kind": "feishu", "url": url, "secret": pick(secrets, i), "keyword": pick(keywords, i)}
        for i, url in enumerate(urls)
    ]
    targets.extend(
        {"kind": "wecom", "url": url}
        for url in _split(os.environ.get("WECOM_WEBHOOK_URL", "")) if url
    )
    return targets


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def _sign(secret):
    """Feishu custom-bot signature: base64(HmacSHA256(key=f"{ts}\\n{secret}", ""))"""
    timestamp = str(int(time.time()))
    string_to_sign = "%s\n%s" % (timestamp, secret)
    digest = hmac.new(
        string_to_sign.encode("utf-8"), digestmod=hashlib.sha256
    ).digest()
    return timestamp, base64.b64encode(digest).decode("utf-8")


def _gpu_containers(alerts):
    """(node, gpu_index) -> container names, looked up once per notification.

    Failure to reach Prometheus only loses the optional annotation; it must
    never stop the alert itself.
    """
    if not PROMETHEUS_URL:
        return {}
    nodes = sorted({
        (alert.get("labels") or {}).get("node")
        for alert in alerts
        if (alert.get("labels") or {}).get("node")
    })
    if not nodes:
        return {}
    query = 'gpu_process_info{node=~"%s"}' % "|".join(nodes)
    url = "%s/api/v1/query?query=%s" % (PROMETHEUS_URL, urllib.parse.quote(query))
    try:
        with urllib.request.urlopen(url, timeout=min(HTTP_TIMEOUT, 3)) as resp:
            result = json.load(resp)
    except Exception as exc:  # noqa: BLE001 - enrichment is best effort
        log("cannot query process owners from Prometheus: %s" % exc)
        return {}
    if result.get("status") != "success":
        log("Prometheus process-owner query failed: %s" % result.get("error"))
        return {}
    owners = {}
    for sample in result.get("data", {}).get("result", []):
        labels = sample.get("metric") or {}
        node, gpu_index = labels.get("node"), labels.get("gpu_index")
        container = labels.get("container")
        if node and gpu_index is not None and container:
            owners.setdefault((node, gpu_index), set()).add(container)
    return owners


def render_messages(payload):
    """Split firing and resolved alerts into separate, concise messages.

    Each message is grouped by node: ``S53：GPU0 GPU1``. Annotations, timestamps
    and emoji are deliberately omitted; the node and card are the useful part.
    """
    alerts = payload.get("alerts") or []
    if not alerts:
        return []
    first_labels = alerts[0].get("labels") or {}
    alert_name = (
        (payload.get("commonLabels") or {}).get("alertname")
        or first_labels.get("alertname")
        or payload.get("title")
        or "GPU 告警"
    )
    title = alert_name
    summary = (alerts[0].get("annotations") or {}).get("summary") or ""
    # Rule summaries are usually "GPU 空转占卡: S53 GPU0"; keep the problem,
    # not the first card's identity, in the shared headline.
    problem = summary.replace("：", ":", 1).split(":", 1)[0].strip() if summary else title
    if problem != title:
        title = "%s（%s）" % (problem, title)
    owners = _gpu_containers(alerts) if alert_name == "GPU Idle Holding Lock" else {}
    messages = []
    for status, heading in (("firing", "【告警】"), ("resolved", "【恢复】")):
        selected = [
            alert for alert in alerts
            if (alert.get("status") or "firing") == status
        ]
        if not selected:
            continue
        grouped = {}
        for alert in selected:
            labels = alert.get("labels") or {}
            node = labels.get("node") or labels.get("instance") or "unknown"
            grouped.setdefault(node, set())
            if labels.get("gpu_index") is not None:
                grouped[node].add("GPU" + labels["gpu_index"])
        lines = ["%s%s（%d 项）" % (heading, title, len(selected))]
        for node in sorted(grouped):
            rendered = []
            for card in sorted(grouped[node], key=lambda card: int(card[3:])):
                containers = sorted(owners.get((node, card[3:]), set()))
                rendered.append(card + ("(%s)" % "/".join(containers) if containers else ""))
            lines.append("%s：%s" % (node, " ".join(rendered)) if rendered else node)
        link = next(
            (alert.get("generatorURL") for alert in selected if alert.get("generatorURL")),
            payload.get("externalURL") or "",
        )
        if link:
            lines.append("详情：%s" % link)
        messages.append("\n".join(lines))
    return messages


def _truncate_utf8(text, limit):
    """Truncate to at most ``limit`` UTF-8 bytes without splitting a character."""
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    suffix = "\n…（已截断）".encode("utf-8")
    return data[: max(0, limit - len(suffix))].decode("utf-8", "ignore") + suffix.decode()


def send_to_target(target, text):
    """POST one message to one bot. Raises RuntimeError on failure."""
    if target["kind"] == "wecom":
        body = {"msgtype": "text", "text": {"content": _truncate_utf8(text, WECOM_MAX_TEXT_BYTES)}}
    else:
        if len(text) > MAX_TEXT_CHARS:
            text = text[: MAX_TEXT_CHARS - 12] + "\n…（已截断）"
        if target["keyword"]:
            text = "%s\n%s" % (target["keyword"], text)
        body = {"msg_type": "text", "content": {"text": text}}
        if target["secret"]:
            timestamp, sign = _sign(target["secret"])
            body["timestamp"] = timestamp
            body["sign"] = sign

    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        target["url"],
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise RuntimeError("HTTP %s: %s" % (exc.code, detail))
    except Exception as exc:  # noqa: BLE001 - surface any transport failure
        raise RuntimeError(str(exc))

    # Feishu answers {"code":0,...}; WeCom answers {"errcode":0,...}.
    try:
        parsed = json.loads(raw)
    except ValueError:
        return
    if target["kind"] == "wecom":
        code, message = parsed.get("errcode"), parsed.get("errmsg")
    else:
        code, message = parsed.get("code"), parsed.get("msg")
    if code not in (0, None):
        raise RuntimeError("%s code=%s msg=%s" % (target["kind"], code, message))


class Handler(BaseHTTPRequestHandler):
    server_version = "feishu-relay/1"

    def _respond(self, status, body):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.split("?")[0] in ("/healthz", "/health"):
            targets = load_targets()
            if not targets:
                self._respond(503, {"ok": False, "reason": "no webhook URL is configured"})
            else:
                self._respond(200, {"ok": True, "targets": len(targets)})
            return
        self._respond(404, {"ok": False, "reason": "not found"})

    def do_POST(self):
        if self.path.split("?")[0] not in ("/webhook", "/", "/grafana"):
            self._respond(404, {"ok": False, "reason": "not found"})
            return

        length_header = (self.headers.get("Content-Length") or "").strip()
        if length_header:
            # isdigit() alone also accepts e.g. "²", which int() then rejects.
            if not (length_header.isascii() and length_header.isdigit()):
                self._respond(400, {"ok": False, "reason": "invalid Content-Length: %r" % length_header})
                return
            if int(length_header) > MAX_BODY_BYTES:
                # Do not read the body; it is discarded when the connection closes.
                self._respond(413, {"ok": False, "reason": "body exceeds %d bytes" % MAX_BODY_BYTES})
                return
        length = int(length_header or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw or b"{}")
        except ValueError as exc:
            self._respond(400, {"ok": False, "reason": "invalid json: %s" % exc})
            return
        if not isinstance(payload, dict):
            self._respond(400, {"ok": False, "reason": "payload must be a JSON object"})
            return

        targets = load_targets()
        if not targets:
            # Answer 5xx so Grafana records the notification as failed instead of
            # silently dropping it.
            self._respond(500, {"ok": False, "reason": "no webhook URL is configured"})
            return

        messages = render_messages(payload)
        if not messages:
            self._respond(200, {"ok": True, "ignored": "no alert entries"})
            return

        failures = []
        for text in messages:
            for index, target in enumerate(targets):
                try:
                    send_to_target(target, text)
                except RuntimeError as exc:
                    failures.append("target[%d] (%s): %s" % (index, target["kind"], exc))
                    log("%s send failed %s" % (target["kind"], failures[-1]))

        if failures:
            self._respond(502, {"ok": False, "reason": "; ".join(failures)})
            return

        log("forwarded %s as %d message(s) to %d target(s)" % (
            payload.get("title") or "-", len(messages), len(targets)))
        self._respond(200, {"ok": True})

    def log_message(self, fmt, *args):  # keep the journal readable
        log("%s - %s" % (self.address_string(), fmt % args))


def main():
    targets = load_targets()
    if not targets:
        log("warning: no webhook URL is configured - the relay will reject all alerts")
    else:
        counts = {}
        for target in targets:
            counts[target["kind"]] = counts.get(target["kind"], 0) + 1
        log("relay configured with %d target(s): %s" % (len(targets), counts))
    server = ThreadingHTTPServer(("0.0.0.0", LISTEN_PORT), Handler)
    log("listening on :%d" % LISTEN_PORT)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
