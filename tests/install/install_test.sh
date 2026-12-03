#!/bin/sh
# Integration test for client/install.sh.
#
# Runs *inside* an alpine container that imitates a GPU node: a stub
# nvidia-smi, a stub systemctl that really launches the exporter, and the mock
# NVML module (which shadows the installed nvidia-ml-py because it sits next to
# exporter.py). Verifies a real install, idempotency, the preflight failures and
# argument handling.
set -u
SUITE_NAME="install"
TESTS_DIR="${TESTS_DIR:-/tests}"
CLIENT_DIR="${CLIENT_DIR:-/client}"
# shellcheck source=/dev/null
. "$TESTS_DIR/common.sh"

[ -f "$CLIENT_DIR/install.sh" ] || { echo "ERROR: $CLIENT_DIR/install.sh missing" >&2; exit 2; }
require_cmd python3

PORT=${INSTALL_TEST_PORT:-19800}

# ---------------------------------------------------------------- fake node
mkdir -p /usr/local/bin /opt/gpu-exporter /etc/systemd/system
cat > /usr/local/bin/systemctl <<'STUB'
#!/bin/bash
UNIT=/etc/systemd/system/gpu-exporter.service
case "$1" in
  restart)
    pkill -f 'exporter.py' 2>/dev/null
    sleep 0.2
    PORT=$(sed -n 's/.*--port \([0-9][0-9]*\).*/\1/p' "$UNIT")
    nohup /opt/gpu-exporter/venv/bin/python /opt/gpu-exporter/exporter.py --port "$PORT" \
      >> /tmp/exporter.log 2>&1 &
    sleep 0.5
    ;;
  is-active)
    if pgrep -f 'exporter.py' >/dev/null; then echo active; exit 0; else echo inactive; exit 3; fi
    ;;
  enable|daemon-reload) : ;;
esac
STUB
cat > /usr/local/bin/journalctl <<'STUB'
#!/bin/bash
echo "(journal stub)"; cat /tmp/exporter.log 2>/dev/null
STUB
cat > /usr/local/bin/nvidia-smi <<'STUB'
#!/bin/bash
echo "GPU 0: Mock P4 (UUID: GPU-mock)"
STUB
chmod +x /usr/local/bin/systemctl /usr/local/bin/journalctl /usr/local/bin/nvidia-smi

cp "$TESTS_DIR/exporter/mock/pynvml.py" /opt/gpu-exporter/pynvml.py
cat > /tmp/scenario.json <<'JSON'
{"gpus":[{"name":"Mock P4","uuid":"GPU-mock","mem_total":8589934592,"mem_used":1048576,
          "procs":[{"pid":1,"mem":1048576}]}]}
JSON
export MOCK_NVML_SCENARIO=/tmp/scenario.json

section "正常安装"
if bash "$CLIENT_DIR/install.sh" --port "$PORT" > /tmp/install.log 2>&1; then
    ok "install.sh 退出码 0"
else
    bad "install.sh 失败"; tail -20 /tmp/install.log | sed 's/^/       /'
fi
assert_contains "健康检查确认有 gpu_info 上报" "$(cat /tmp/install.log)" "metrics endpoint OK, 1 GPU"
assert_contains "报告服务 active" "$(cat /tmp/install.log)" "Done: active"
[ -x /opt/gpu-exporter/venv/bin/python ] && ok "venv 已创建" || bad "venv 缺失"
[ -s /opt/gpu-exporter/requirements.lock ] && ok "requirements.lock 已生成" || bad "requirements.lock 缺失"
assert_contains "service 使用指定端口" "$(cat /etc/systemd/system/gpu-exporter.service)" "--port $PORT"
check "指标端点可访问" "$(curl -s --max-time 3 "http://127.0.0.1:$PORT/metrics" | grep -c '^gpu_up{')" "1"

section "升级：旧版安装器留下的废弃 pynvml 包必须被清除"
if /opt/gpu-exporter/venv/bin/pip install -q pynvml >/dev/null 2>&1; then
    ok "已装入住旧版安装器会装的废弃包 pynvml"
else
    skip "PyPI 不可达，跳过废弃包场景"
fi

section "幂等重跑（不重建 venv，端口回落默认）"
INODE_BEFORE=$(stat -c %i /opt/gpu-exporter/venv/bin/python)
if bash "$CLIENT_DIR/install.sh" > /tmp/install2.log 2>&1; then
    ok "重跑退出码 0"
else
    bad "重跑失败"; tail -20 /tmp/install2.log | sed 's/^/       /'
fi
check "venv 未被重建" "$(stat -c %i /opt/gpu-exporter/venv/bin/python)" "$INODE_BEFORE"
assert_contains "端口回到默认 9745" "$(cat /etc/systemd/system/gpu-exporter.service)" "--port 9745"
grep -q "Creating Python venv" /tmp/install2.log && bad "重跑时又创建了 venv" || ok "重跑未重复创建 venv"
assert_contains "日志记录了清除废弃包" "$(cat /tmp/install2.log)" "Removing stale package: pynvml"
if /opt/gpu-exporter/venv/bin/pip show pynvml >/dev/null 2>&1; then bad "废弃包 pynvml 仍存在"; else ok "废弃包 pynvml 已移除"; fi
assert_contains "钉死的 nvidia-ml-py 版本仍在" "$(/opt/gpu-exporter/venv/bin/pip show nvidia-ml-py 2>/dev/null)" "Version: 12.570.86"
if (cd / && /opt/gpu-exporter/venv/bin/python -c 'import pynvml, prometheus_client' >/dev/null 2>&1); then
    ok "venv 里的绑定可导入（清除没有带走模块文件）"
else
    bad "venv 里的绑定导入失败"
fi

section "前置检查：缺少 NVIDIA 驱动要明确报错"
rm -f /usr/local/bin/nvidia-smi
bash "$CLIENT_DIR/install.sh" > /tmp/install3.log 2>&1
check "退出码" "$?" "1"
assert_contains "提示可操作" "$(cat /tmp/install3.log)" "install the NVIDIA driver"

section "参数处理"
bash "$CLIENT_DIR/install.sh" --bogus > /tmp/install4.log 2>&1
check "未知参数退出码" "$?" "2"
bash "$CLIENT_DIR/install.sh" --port > /tmp/install5.log 2>&1
[ "$?" -ne 0 ] && ok "--port 缺值时失败退出" || bad "--port 缺值未失败"

section "单文件安装器 remote-install.sh：像粘贴那样从 stdin 读入也能装"
if [ ! -f /remote-install.sh ]; then
    skip "remote-install.sh 未挂载，跳过"
else
    rm -f /usr/local/bin/nvidia-smi
    cat > /usr/local/bin/nvidia-smi <<'STUB'
#!/bin/bash
echo "GPU 0: Mock P4 (UUID: GPU-mock)"
STUB
    chmod +x /usr/local/bin/nvidia-smi
    # -i -s: an interactive bash reading the file from stdin, i.e. a paste.
    if bash -is -- --port "$PORT" < /remote-install.sh > /tmp/install6.log 2>&1; then
        ok "粘贴式安装退出码 0"
    else
        bad "粘贴式安装失败"; tail -20 /tmp/install6.log | sed 's/^/       /'
    fi
    assert_contains "报告 exporter 版本" "$(cat /tmp/install6.log)" "exporter version: 1.7.0"
    assert_contains "unit 使用指定端口" "$(cat /etc/systemd/system/gpu-exporter.service)" "--port $PORT"
    check "指标端点可访问" "$(curl -s --max-time 3 "http://127.0.0.1:$PORT/metrics" | grep -c '^gpu_exporter_build_info{version=\"1.7.0\"}')" "1"
    check "临时目录已清理" "$(ls -d /tmp/gpu-exporter-install.* 2>/dev/null | wc -l)" "0"
fi

finish
