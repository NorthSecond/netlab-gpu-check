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
NODE_OUT="${REPO_DIR}/remote-node-install.sh"
ALL_OUT="${REPO_DIR}/remote-all-install.sh"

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

# The node_exporter installer gets the same paste-safe treatment. It is a
# separate payload so upgrading the GPU exporter and installing node_exporter
# remain independent operations on a node.
cat > "${NODE_OUT}" <<'NODE_HEADER'
#!/bin/bash
# GENERATED FILE - do not edit by hand.
# Regenerate with: scripts/embed-client.sh
# Verify it is in sync with: scripts/check-embedded.sh
#
# Single-file node_exporter installer. Paste the entire file into an SSH session
# on the node; the heredoc below runs it in a child bash. No upload is needed.
# Usage: sudo bash remote-node-install.sh [--listen-address :9100]
bash -s -- "$@" <<'NODE_EXPORTER_INSTALLER'
set -euo pipefail
TMPDIR="$(mktemp -d /tmp/node-exporter-install.XXXXXX)"
cleanup() { rm -rf "${TMPDIR}"; }
trap cleanup EXIT INT TERM
cd "${TMPDIR}"
base64 -d > install-node-exporter.sh <<'EOF_install_node_exporter_sh'
NODE_HEADER
base64 -w 76 < "${CLIENT_DIR}/install-node-exporter.sh" >> "${NODE_OUT}"
cat >> "${NODE_OUT}" <<'NODE_FOOTER'
EOF_install_node_exporter_sh
if [ "$(id -u)" -eq 0 ]; then
    bash install-node-exporter.sh "$@"
else
    sudo bash install-node-exporter.sh "$@"
fi
NODE_EXPORTER_INSTALLER
NODE_FOOTER
chmod +x "${NODE_OUT}"
echo "wrote ${NODE_OUT} ($(wc -l < "${NODE_OUT}") lines, $(wc -c < "${NODE_OUT}") bytes)"

# Fleet installer: upgrade the GPU exporter and install node_exporter in one
# paste. It intentionally takes no options; non-default ports remain available
# through the two individual installers.
cat > "${ALL_OUT}" <<'ALL_HEADER'
#!/bin/bash
# GENERATED FILE - do not edit by hand.
# Regenerate with: scripts/embed-client.sh
# Verify it is in sync with: scripts/check-embedded.sh
#
# Paste the entire file into a node's SSH session. It upgrades the GPU exporter
# and then installs node_exporter (default ports :9745 and :9100). No upload.
bash <<'GPU_AND_NODE_EXPORTER_INSTALLER'
set -euo pipefail
if [ "$#" -ne 0 ]; then
    echo "usage: no arguments (use the individual installers for custom ports)" >&2
    exit 2
fi
TMPDIR="$(mktemp -d /tmp/gpu-node-install.XXXXXX)"
cleanup() { rm -rf "${TMPDIR}"; }
trap cleanup EXIT INT TERM
cd "${TMPDIR}"
ALL_HEADER
for f in ${FILES} install-node-exporter.sh; do
    marker="EOF_$(echo "${f}" | tr '.-' '__')"
    {
        printf "base64 -d > %s <<'%s'\n" "${f}" "${marker}"
        base64 -w 76 < "${CLIENT_DIR}/${f}"
        printf "%s\n" "${marker}"
    } >> "${ALL_OUT}"
done
cat >> "${ALL_OUT}" <<'ALL_FOOTER'
run_as_root() {
    if [ "$(id -u)" -eq 0 ]; then
        bash "$@"
    else
        sudo bash "$@"
    fi
}
echo "==> [1/2] GPU exporter"
run_as_root install.sh
echo "==> [2/2] node_exporter"
run_as_root install-node-exporter.sh
echo "==> Both installers completed."
GPU_AND_NODE_EXPORTER_INSTALLER
ALL_FOOTER
chmod +x "${ALL_OUT}"
echo "wrote ${ALL_OUT} ($(wc -l < "${ALL_OUT}") lines, $(wc -c < "${ALL_OUT}") bytes)"
