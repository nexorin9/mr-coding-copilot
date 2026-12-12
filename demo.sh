#!/usr/bin/env bash
# ------------------------------------------------------------------
# 病案首页协同审核工作台 · 一键演示
#
#   bash demo.sh
#
# 步骤（全部退出码 0 才算通过，set -e 保证任何一步失败立即终止）：
#   1. bootstrap_dict  — 抓 ICD 字典（CMS_FETCH_URL 为空时落脱敏 fixture）
#   2. uvicorn 后台起  — 常驻 FastAPI 服务（演示端口 8099）
#   3. /docs 健康检查  — curl（无 curl 时用 python urllib 兜底）
#   4. e2e             — pytest tests/e2e/test_full_workflow.py -q
#   5. 周报 ZIP 导出   — python -m mr_coding_copilot.export --week <当前 ISO 周>
#   6. kill uvicorn    — 无论前面成败都收尾（trap EXIT）
#
# 环境变量：
#   PYTHON             — Python 解释器（默认 python）
#   HIS_NOTE_API_URL / HIS_NOTE_API_KEY / MR_PAGE_API_URL / MR_PAGE_API_TOKEN
#                      — 未设置时用**演示占位值**（*.invalid 域名，不会外发）；
#                        接真实 HIS / 病案首页库时请显式 export。
# ------------------------------------------------------------------
set -euo pipefail

cd "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

PY="${PYTHON:-python}"
PORT="${DEMO_PORT:-8099}"

# 演示占位凭据位（真实部署请提前 export 覆盖；.invalid 域名不可达 = 不会误连生产）
export HIS_NOTE_API_URL="${HIS_NOTE_API_URL:-https://demo.his.invalid/api}"
export HIS_NOTE_API_KEY="${HIS_NOTE_API_KEY:-demo-his-token}"
export MR_PAGE_API_URL="${MR_PAGE_API_URL:-https://demo.mrpage.invalid/cases}"
export MR_PAGE_API_TOKEN="${MR_PAGE_API_TOKEN:-demo-mr-token}"
export DICT_VERSION_DIR="${DICT_VERSION_DIR:-./var/dict/}"

UVICORN_PID=""
cleanup() {
  if [ -n "${UVICORN_PID}" ]; then
    echo "[demo] kill uvicorn pid=${UVICORN_PID}"
    kill "${UVICORN_PID}" 2>/dev/null || taskkill //PID "${UVICORN_PID}" //F 2>/dev/null || true
    wait "${UVICORN_PID}" 2>/dev/null || true
  fi
}
trap cleanup EXIT

echo "[demo 1/5] bootstrap ICD 字典"
"${PY}" -m mr_coding_copilot.bootstrap_dict

echo "[demo 2/5] 后台启动 uvicorn (127.0.0.1:${PORT})"
"${PY}" -m uvicorn mr_coding_copilot.app:app --host 127.0.0.1 --port "${PORT}" --log-level warning &
UVICORN_PID=$!
sleep 2

echo "[demo 3/5] 健康检查 /docs"
if command -v curl >/dev/null 2>&1; then
  curl -fsS "http://127.0.0.1:${PORT}/docs" -o /dev/null
else
  "${PY}" -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:${PORT}/docs', timeout=10).status == 200 else 1)"
fi
echo "docs 200 OK"

echo "[demo 4/5] 端到端测试（真实 HTTP 替身全链路）"
"${PY}" -m pytest tests/e2e/test_full_workflow.py -q

echo "[demo 5/5] 导出本周周报 ZIP"
WEEK="$("${PY}" -c 'from datetime import datetime, timezone; y, w, _ = datetime.now(timezone.utc).isocalendar(); print(f"{y}-W{w:02d}")')"
"${PY}" -m mr_coding_copilot.export --week "${WEEK}" --out "var/exports/${WEEK}.zip"
ls -l "var/exports/${WEEK}.zip"

echo "[demo] 全部步骤通过，退出码 0"
