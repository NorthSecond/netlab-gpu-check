#!/bin/bash
# Regenerate remote-install.sh from the real files in client/.
#
# remote-install.sh is a single self-contained file that needs no directory
# around it, so it embeds client/ as base64. Embedding by hand is what
# previously caused it to drift (it still installed the deprecated `pynvml`
# package and lacked the usedGpuMemory=None fix), so it is generated here and
# verified by scripts/check-embedded.sh.
#
# Layout: the payload is wrapped in `bash <<'MARKER'`, so the file works both as
# `sudo bash remote-install.sh` and pasted verbatim into an SSH session (the
# interactive shell only collects the heredoc). Base64 is wrapped at 76 columns
# because a 60 KB single line gets truncated by terminals and line editors.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
CLIENT_DIR="${REPO_DIR}/client"
OUT="${REPO_DIR}/remote-install.sh"

FILES="exporter.py install.sh gpu-exporter.service requirements.txt"

cat > "${OUT}" <<'HEADER'
#!/bin/bash
# GENERATED FILE - do not edit by hand.
# Regenerate with: scripts/embed-client.sh
# Verify it is in sync with: scripts/check-embedded.sh
#
# Single-file installer for GPU nodes (client/ embedded as base64). Either
# upload it (scp remote-install.sh node:/tmp/ && sudo bash /tmp/remote-install.sh)
# or paste the whole file into an SSH session on the node: everything runs in a
# child bash fed from the heredoc below, so the interactive shell is untouched.
#
# Re-running it upgrades an existing installation in place (same paths, same
# unit); install.sh removes the stale packages earlier installers left behind.
#
# Usage: sudo bash remote-install.sh [--port N]
bash -s -- "$@" <<'GPU_EXPORTER_INSTALLER'
set -euo pipefail

TMPDIR="$(mktemp -d /tmp/gpu-exporter-install.XXXXXX)"
cleanup() { rm -rf "${TMPDIR}"; }
trap cleanup EXIT INT TERM
cd "${TMPDIR}"

HEADER

for f in ${FILES}; do
    marker="EOF_$(echo "${f}" | tr '.-' '__')"
    {
        printf "base64 -d > %s <<'%s'\n" "${f}" "${marker}"
        base64 -w 76 < "${CLIENT_DIR}/${f}"
        printf "%s\n" "${marker}"
    } >> "${OUT}"
done

cat >> "${OUT}" <<'FOOTER'

echo "==> Files extracted to ${TMPDIR}"
if [ "$(id -u)" -eq 0 ]; then
    bash install.sh "$@"
else
    sudo bash install.sh "$@"
fi
echo "==> Done."
GPU_EXPORTER_INSTALLER
FOOTER

chmod +x "${OUT}"
echo "wrote ${OUT} ($(wc -l < "${OUT}") lines, $(wc -c < "${OUT}") bytes)"
