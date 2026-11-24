#!/usr/bin/env python3
"""Apply the folder permissions declared in folder-acl.json.

Why this exists
---------------
Grafana's file provisioning creates folders and dashboards but *cannot* set
folder permissions - those live in grafana.db, i.e. in the `grafana-data` volume.
Without this job, "the Admin folder is invisible to anonymous visitors" is a
hand-made setting: rebuilding the volume or moving to a new server silently
drops it and every dashboard becomes public again.

The job is declarative and idempotent: it compares the current ACL with the
config and only writes when they differ, so it is safe to run on every
`docker compose up`. It is not a data-plane control - an anonymous Viewer can
still query the Prometheus datasource, whatever the folder permissions say.

Environment
-----------
GRAFANA_URL        default http://grafana:3000
GRAFANA_TOKEN      optional service-account token (preferred: independent of the
                   admin password, which only applies on first DB init)
GRAFANA_USER       default admin (used when no token is given)
GRAFANA_PASSWORD   default admin
FOLDER_ACL_CONFIG  default /app/folder-acl.json
STARTUP_TIMEOUT    seconds to wait for Grafana/folders (default 120)

Exit codes: 0 applied or already up to date, 1 failure (message says what to do).
"""

import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE_URL = os.environ.get("GRAFANA_URL", "http://grafana:3000").rstrip("/")
TOKEN = os.environ.get("GRAFANA_TOKEN", "").strip()
USER = os.environ.get("GRAFANA_USER", "admin")
PASSWORD = os.environ.get("GRAFANA_PASSWORD", "admin")
CONFIG = os.environ.get("FOLDER_ACL_CONFIG", "/app/folder-acl.json")
STARTUP_TIMEOUT = float(os.environ.get("STARTUP_TIMEOUT", "120"))

PERMISSIONS = {"view": 1, "edit": 2, "admin": 4}


def log(msg):
    print(msg, flush=True)


def call(path, method="GET", payload=None, timeout=10):
    """Grafana HTTP API call with basic auth. Raises urllib errors upwards."""
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(BASE_URL + path, data=data, method=method)
    if TOKEN:
        request.add_header("Authorization", "Bearer " + TOKEN)
    else:
        token = base64.b64encode(("%s:%s" % (USER, PASSWORD)).encode()).decode()
        request.add_header("Authorization", "Basic " + token)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(request, timeout=timeout) as resp:
        body = resp.read().decode("utf-8", "replace")
    return json.loads(body) if body.strip() else {}


def verify_credentials():
    """Make sure the basic-auth user is really the configured one.

    With GF_AUTH_ANONYMOUS_ENABLED=true Grafana does not answer 401 for a wrong
    password - it falls back to the anonymous user, who sees fewer folders. That
    would look like "folder not found", so check the login name explicitly.
    """
    try:
        me = call("/api/user", timeout=5)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403) and TOKEN:
            fail(
                "Grafana rejected GRAFANA_TOKEN (HTTP %d).\n"
                "    The service-account token is wrong, expired or revoked. Create a new\n"
                "    one in Grafana (Administration -> Users and access -> Service accounts)\n"
                "    and put it in server/.env as GRAFANA_ACL_TOKEN, then re-run:\n"
                "    docker compose up -d grafana-acl" % exc.code
            )
        if exc.code in (401, 403):
            die_auth(exc)
        raise
    login = me.get("login")
    if TOKEN:
        if not login:
            fail("GRAFANA_TOKEN did not authenticate: Grafana answered as an anonymous user")
        log("==> authenticated as %s (service account)" % login)
        return
    if login != USER:
        fail(
            "Grafana answered as %r instead of %r: the admin password is wrong.\n"
            "    GF_SECURITY_ADMIN_PASSWORD only applies when the database is first\n"
            "    initialised; if it was changed later, put the current password in\n"
            "    server/.env (or reset it with: docker compose exec grafana grafana cli\n"
            "    admin reset-admin-password <new>), then re-run: docker compose up -d grafana-acl"
            % (login, USER)
        )


def wait_until_ready():
    deadline = time.time() + STARTUP_TIMEOUT
    last = "no answer"
    while time.time() < deadline:
        try:
            call("/api/health", timeout=5)
            return
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                die_auth(exc)
            last = "HTTP %d" % exc.code
        except Exception as exc:  # noqa: BLE001 - connection refused while booting
            last = str(exc)
        time.sleep(2)
    fail("Grafana did not become ready within %ds (%s)" % (STARTUP_TIMEOUT, last))


def die_auth(exc):
    fail(
        "Grafana rejected the admin credentials (HTTP %d).\n"
        "    GF_SECURITY_ADMIN_PASSWORD only applies when the database is first\n"
        "    initialised; if the password was changed later, put the current one in\n"
        "    server/.env (or reset it with: docker compose exec grafana grafana cli\n"
        "    admin reset-admin-password <new>), then re-run: docker compose up -d grafana-acl"
        % exc.code
    )


def fail(msg):
    print("error: " + msg, file=sys.stderr, flush=True)
    sys.exit(1)


def permission_value(raw):
    if isinstance(raw, int):
        return raw
    value = PERMISSIONS.get(str(raw).lower())
    if value is None:
        fail("unknown permission %r (use View/Edit/Admin)" % (raw,))
    return value


def desired_payload(items):
    out = []
    for item in items:
        entry = {"permission": permission_value(item.get("permission"))}
        if item.get("role"):
            entry["role"] = item["role"]
        elif item.get("team"):
            entry["team"] = item["team"]
        elif item.get("userLogin"):
            entry["userLogin"] = item["userLogin"]
        else:
            fail("each ACL item needs one of role/team/userLogin: %r" % (item,))
        out.append(entry)
    return out


def acl_key(entry):
    """Comparable form of one permission entry (works for config and API)."""
    if entry.get("role"):
        who = ("role", str(entry["role"]).lower())
    elif entry.get("team") or entry.get("teamId"):
        who = ("team", str(entry.get("team") or entry["teamId"]).lower())
    elif entry.get("userLogin") or entry.get("userId"):
        who = ("user", str(entry.get("userLogin") or entry["userId"]).lower())
    else:
        who = ("?", "")
    permission = entry.get("permission")
    if isinstance(permission, str):
        permission = permission_value(permission)
    return (who, permission)


def find_folder(title):
    deadline = time.time() + STARTUP_TIMEOUT
    while time.time() < deadline:
        try:
            folders = call("/api/folders")
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                die_auth(exc)
            folders = []
        for folder in folders:
            if folder.get("title") == title:
                return folder["uid"]
        # The provisioning provider creates the folder on startup; wait for it.
        time.sleep(2)
    fail("folder %r not found (is the dashboard provider running?)" % title)


def current_acl(uid):
    entries = call("/api/folders/%s/permissions" % uid)
    return {
        acl_key(entry)
        for entry in entries
        if not entry.get("inherited")
    }


def main():
    try:
        with open(CONFIG) as handle:
            config = json.load(handle)
    except (OSError, ValueError) as exc:
        fail("cannot read %s: %s" % (CONFIG, exc))
    folders = config.get("folders") or {}
    if not folders:
        fail("%s declares no folders" % CONFIG)

    wait_until_ready()
    verify_credentials()

    failures = 0
    for title, spec in folders.items():
        items = desired_payload((spec or {}).get("items") or [])
        uid = find_folder(title)
        want = {acl_key(item) for item in items}
        try:
            have = current_acl(uid)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                die_auth(exc)
            fail("cannot read permissions of folder %r (HTTP %d)" % (title, exc.code))

        if have == want:
            log("==> folder %r already matches %s" % (title, CONFIG))
            continue

        # POST replaces the whole ACL of the folder (PUT does not exist in v13).
        try:
            call("/api/folders/%s/permissions" % uid, method="POST",
                 payload={"items": items})
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")[:200]
            print(
                "error: applying ACL for %r failed (HTTP %d): %s\n"
                "    an unknown team/user is refused by Grafana - check the spelling in %s"
                % (title, exc.code, body, CONFIG),
                file=sys.stderr,
            )
            failures += 1
            continue

        try:
            after = current_acl(uid)
        except urllib.error.HTTPError as exc:
            fail("applied ACL for %r but cannot read it back (HTTP %d)" % (title, exc.code))
        if after == want:
            log("==> folder %r permissions applied (%d item(s))" % (title, len(items)))
        else:
            print(
                "error: folder %r permissions did not stick: wanted %s got %s\n"
                "    (an unknown team/user is silently ignored by Grafana)"
                % (title, sorted(want), sorted(after)),
                file=sys.stderr,
            )
            failures += 1

    if failures:
        fail("%d folder(s) could not be applied" % failures)
    return 0


if __name__ == "__main__":
    sys.exit(main())
