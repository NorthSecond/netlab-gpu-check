#!/bin/bash
# Verify that remote-install.sh embeds exactly the current files in client/.
#
# This is the guard against the bug where remote-install.sh silently shipped an
# older exporter (missing the usedGpuMemory=None fix) and the deprecated
# `pynvml` dependency. Run it in CI or before tagging a release.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
CLIENT_DIR="${REPO_DIR}/client"
REMOTE="${REPO_DIR}/remote-install.sh"

[ -f "${REMOTE}" ] || { echo "missing ${REMOTE}" >&2; exit 1; }

rc=0
for f in exporter.py install.sh gpu-exporter.service requirements.txt; do
    marker="EOF_$(echo "${f}" | tr '.-' '__')"
    if sed -n "/^base64 -d > ${f} <<'${marker}'$/,/^${marker}$/p" "${REMOTE}" \
        | sed '1d;$d' | base64 -d | cmp -s - "${CLIENT_DIR}/${f}"; then
        echo "ok: client/${f} matches the embedded copy"
    else
        echo "STALE: remote-install.sh does not embed the current client/${f}" >&2
        rc=1
    fi
done

# The file is meant to be pasted into a terminal: long lines get cut off there.
if awk 'length > 100 { exit 1 }' "${REMOTE}"; then
    echo "ok: no line longer than 100 columns (safe to paste)"
else
    echo "STALE: remote-install.sh has a line longer than 100 columns" >&2
    rc=1
fi

if [ "${rc}" -ne 0 ]; then
    echo "" >&2
    echo "Run scripts/embed-client.sh to regenerate remote-install.sh." >&2
fi
exit "${rc}"
