#!/bin/bash
# Verify that the generated single-file installers embed exactly the current
# files in client/. This is the guard against shipping an older exporter or the
# deprecated `pynvml` dependency. Run it in CI or before tagging a release.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
CLIENT_DIR="${REPO_DIR}/client"
REMOTE="${REPO_DIR}/remote-install.sh"
NODE_REMOTE="${REPO_DIR}/remote-node-install.sh"
ALL_REMOTE="${REPO_DIR}/remote-all-install.sh"

rc=0

check_payload() {
    local generated="$1" name="$2"
    local marker="EOF_$(echo "${name}" | tr '.-' '__')"
    if sed -n "/^base64 -d > ${name} <<'${marker}'$/,/^${marker}$/p" "${generated}" \
        | sed '1d;$d' | base64 -d | cmp -s - "${CLIENT_DIR}/${name}"; then
        echo "ok: $(basename "${generated}") embeds the current client/${name}"
    else
        echo "STALE: ${generated} does not embed the current client/${name}" >&2
        rc=1
    fi
}

for generated in "${REMOTE}" "${NODE_REMOTE}" "${ALL_REMOTE}"; do
    [ -f "${generated}" ] || { echo "missing ${generated}" >&2; exit 1; }
done

for name in exporter.py install.sh gpu-exporter.service requirements.txt; do
    check_payload "${REMOTE}" "${name}"
    check_payload "${ALL_REMOTE}" "${name}"
done
check_payload "${NODE_REMOTE}" install-node-exporter.sh
check_payload "${ALL_REMOTE}" install-node-exporter.sh

# These files are meant to be pasted into a terminal: long lines get cut off.
for generated in "${REMOTE}" "${NODE_REMOTE}" "${ALL_REMOTE}"; do
    if awk 'length > 100 { exit 1 }' "${generated}"; then
        echo "ok: $(basename "${generated}") has no line longer than 100 columns (safe to paste)"
    else
        echo "STALE: ${generated} has a line longer than 100 columns" >&2
        rc=1
    fi
done

if [ "${rc}" -ne 0 ]; then
    echo "" >&2
    echo "Run scripts/embed-client.sh to regenerate the installers." >&2
fi
exit "${rc}"
