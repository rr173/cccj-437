#!/usr/bin/env bash
# 可复跑的工具箱调度端到端演示：重置独立数据目录 -> 起服务 -> 跑工具箱 HTTP 剧本 -> 关停。
# 用法: bash scripts/run_toolbox_demo.sh [port]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${1:-8013}"
DATA_DIR="${ROOT}/data-toolbox"
mkdir -p "${DATA_DIR}"

if command -v curl >/dev/null 2>&1 && curl -fsS "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then
  echo "端口 ${PORT} 上已有服务在运行；如要全新复跑请先停止它，或换端口: bash scripts/run_toolbox_demo.sh 8014" >&2
  exit 2
fi

echo "[run_toolbox_demo] 启动结算服务 (port=${PORT}, data=${DATA_DIR}, --reset)"
PYTHONPATH="${ROOT}" python3 -m voucher_service.server \
  --host 127.0.0.1 --port "${PORT}" --data-dir "${DATA_DIR}" --reset \
  >"${DATA_DIR}/server.log" 2>&1 &
SERVER_PID=$!

cleanup() {
  if kill -0 "${SERVER_PID}" 2>/dev/null; then
    kill "${SERVER_PID}" 2>/dev/null || true
    wait "${SERVER_PID}" 2>/dev/null || true
  fi
}
trap cleanup EXIT

for i in $(seq 1 50); do
  if python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:${PORT}/health', timeout=1)" 2>/dev/null; then
    break
  fi
  sleep 0.2
  if ! kill -0 "${SERVER_PID}" 2>/dev/null; then
    echo "[run_toolbox_demo] 服务启动失败，见 ${DATA_DIR}/server.log" >&2
    tail -50 "${DATA_DIR}/server.log" >&2 || true
    exit 1
  fi
done

echo "[run_toolbox_demo] 运行工具箱 HTTP 剧本，输出同时写入 ${ROOT}/toolbox_demo_output.txt"
set +e
PYTHONPATH="${ROOT}" python3 -m voucher_service.toolbox_demo_client \
  --base-url "http://127.0.0.1:${PORT}" \
  --out "${DATA_DIR}/toolbox_report.json" 2>&1 | tee "${ROOT}/toolbox_demo_output.txt"
CLIENT_RC=${PIPESTATUS[0]}
set -e

echo "[run_toolbox_demo] 客户端退出码 ${CLIENT_RC}；报告: ${DATA_DIR}/toolbox_report.json；日志: ${DATA_DIR}/server.log"
exit "${CLIENT_RC}"
