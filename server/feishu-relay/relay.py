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
MAX_ALERTS_PER_MSG   Default 8; the rest are summarised.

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
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "8080"))
HTTP_TIMEOUT = float(os.environ.get("HTTP_TIMEOUT", "10"))
MAX_ALERTS_PER_MSG = int(os.environ.get("MAX_ALERTS_PER_MSG", "8"))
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


def _icon(status):
    return "🔥" if status == "firing" else "✅"


def _alert_block(alert):
    status = alert.get("status") or "firing"
    labels = alert.get("labels") or {}
    annotations = alert.get("annotations") or {}

    name = labels.get("alertname") or "Alert"
    targets = []
    for key in ("node", "instance", "gpu_index", "job", "severity"):
        if labels.get(key):
            field = "GPU" + labels[key] if key == "gpu_index" else labels[key]
            targets.append(field)
    header = "%s %s%s" % (
        _icon(status),
        name,
        ("（%s）" % " / ".join(targets)) if targets else "",
    )

    lines = [header]
    summary = annotations.get("summary")
    description = annotations.get("description")
    if summary and summary != name:
        lines.append("    %s" % summary)
    if description:
        lines.append("    %s" % description)
    if status == "firing" and alert.get("startsAt"):
        lines.append("    开始: %s" % alert["startsAt"])
    if status != "firing" and alert.get("endsAt") and not alert["endsAt"].startswith("0001"):
        lines.append("    恢复: %s" % alert["endsAt"])
    return "\n".join(lines)


def render_message(payload):
    """Turn a Grafana webhook payload into a Feishu text message."""
    status = payload.get("status") or "firing"
    title = payload.get("title") or ""
    alerts = payload.get("alerts") or []

    headline = "%s %s" % (
        "【告警触发】" if status == "firing" else "【告警恢复】",
        title or ("%d 条告警" % len(alerts)),
    )
    blocks = [headline]

    for alert in alerts[:MAX_ALERTS_PER_MSG]:
        blocks.append(_alert_block(alert))
    remaining = len(alerts) - MAX_ALERTS_PER_MSG
    if remaining > 0:
        blocks.append("… 另有 %d 条告警未展开" % remaining)

    if not alerts:
        # Grafana may send a test notification without an alerts list.
        message = payload.get("message")
        if message:
            blocks.append(str(message))

    text = "\n".join(blocks)
    if len(text) > MAX_TEXT_CHARS:
        text = text[: MAX_TEXT_CHARS - 12] + "\n…（已截断）"
    return text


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

        text = render_message(payload)

        failures = []
        for index, target in enumerate(targets):
            try:
                send_to_target(target, text)
            except RuntimeError as exc:
                failures.append("target[%d] (%s): %s" % (index, target["kind"], exc))
                log("%s send failed %s" % (target["kind"], failures[-1]))

        if failures:
            self._respond(502, {"ok": False, "reason": "; ".join(failures)})
            return

        log("forwarded %s to %d target(s)" % (payload.get("title") or "-", len(targets)))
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
