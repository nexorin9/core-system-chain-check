#!/usr/bin/env bash
#
# 端到端验收脚本：安装 → 起服务 → 投批次 → 看断点 → 确认开单 → 出报告
#
# 目的：**README 的「快速开始」必须真的能跑**。这个脚本把 README 里写的
# 那组命令依次执行一遍，每步打印结果，最后给一张「替身验证 / 正式对接」
# 对照表——哪一段这次是在替身上验的、哪一段要指到院内真系统才生效，一眼看清。
#
# 用法：
#
#     bash scripts/verify.sh                    # 全量验收（装依赖 + 跑全部测试 + 跑全链）
#     bash scripts/verify.sh --fast             # 两分钟快验（只跑竖切与常驻服务相关的测试）
#     bash scripts/verify.sh --skip-tests       # 只跑链路（脚本自检、CI 里复用时用）
#     bash scripts/verify.sh --skip-install     # 不装依赖（.venv 已就绪时）
#     bash scripts/verify.sh --port 9000        # 换端口（默认 8765，被占用时用）
#     bash scripts/verify.sh --keep             # 保留运行目录 data/verify/（默认也保留产物，删中间件）
#
# 退出码：0 = 全部步骤通过；1 = 有步骤失败（失败原因逐条打印）。
#
# —— 与 README「快速开始」逐字一致的命令清单 ——
# 改这里就要同步改 README.md 的「快速开始」小节；
# tests/test_verify_script.py 会逐行比对两处，不一致就红。
#
# BEGIN README-COMMANDS
#   python3 -m venv .venv
#   pip install -e .
#   pip install -r requirements-dev.txt
#   pytest tests/ -q
#   python -m csqc.service --port 8765 --db data/verify/csqc.db --batch-dir data/verify/batch/
#   curl -sS http://127.0.0.1:8765/api/breaks
#   python -m csqc.cli weekly --db data/verify/csqc.db --out-dir out/verify/
# END README-COMMANDS
#
# 上面的清单用默认路径写成；脚本实际执行时允许用环境变量改运行目录
# （CSQC_VERIFY_RUN_DIR / CSQC_VERIFY_PORT），产品代码与正式对接路径不变。

set -euo pipefail

# ---------------------------------------------------------------------------
# 路径与默认值
# ---------------------------------------------------------------------------

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${PROJECT_ROOT}"

#: 验证运行目录：库、批次投递目录、快照、服务日志都落这里，不碰正式数据。
RUN_DIR="${CSQC_VERIFY_RUN_DIR:-data/verify}"
#: 常驻服务端口。
PORT="${CSQC_VERIFY_PORT:-8765}"
#: 本地库路径。
DB_PATH="${RUN_DIR}/csqc.db"
#: 批次投递目录（服务监听的目录）。
BATCH_DIR="${RUN_DIR}/batch"
#: 核查表输出目录。
OUT_DIR="out/verify"
#: 虚拟环境目录。
VENV_DIR="${PROJECT_ROOT}/.venv"

#: 整改单替身基址（启动后回填）。
ISSUE_BASE_URL=""
#: 服务进程号。
SERVICE_PID=""
#: 替身进程号。
STANDIN_PID=""

#: 失败步骤数。
FAILURES=0
#: 已完成步骤数。
STEPS=0

# ---------------------------------------------------------------------------
# 输出helpers
# ---------------------------------------------------------------------------

step_begin() {
    STEPS=$((STEPS + 1))
    printf '\n\033[1m[%d/8] %s\033[0m\n' "${STEPS}" "$1"
}

step_ok() {
    printf '  \033[32m✔\033[0m %s\n' "$1"
}

step_fail() {
    printf '  \033[31m✘\033[0m %s\n' "$1"
    FAILURES=$((FAILURES + 1))
}

info() {
    printf '    %s\n' "$1"
}

cleanup() {
    if [[ -n "${SERVICE_PID}" ]] && kill -0 "${SERVICE_PID}" 2>/dev/null; then
        kill -TERM "${SERVICE_PID}" 2>/dev/null || true
        wait "${SERVICE_PID}" 2>/dev/null || true
    fi
    if [[ -n "${STANDIN_PID}" ]] && kill -0 "${STANDIN_PID}" 2>/dev/null; then
        kill -TERM "${STANDIN_PID}" 2>/dev/null || true
        wait "${STANDIN_PID}" 2>/dev/null || true
    fi
}
trap cleanup EXIT

# ---------------------------------------------------------------------------
# 参数
# ---------------------------------------------------------------------------

SKIP_INSTALL=0
SKIP_TESTS=0
FAST=0
KEEP=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --skip-install) SKIP_INSTALL=1 ;;
        --skip-tests) SKIP_TESTS=1 ;;
        --fast) FAST=1 ;;
        --keep) KEEP=1 ;;
        --port)
            PORT="$2"
            shift
            ;;
        --run-dir)
            RUN_DIR="$2"
            DB_PATH="${RUN_DIR}/csqc.db"
            BATCH_DIR="${RUN_DIR}/batch"
            shift
            ;;
        -h|--help)
            sed -n '2,40p' "${BASH_SOURCE[0]}"
            exit 0
            ;;
        *)
            printf '未知参数：%s（用 --help 看用法）\n' "$1" >&2
            exit 2
            ;;
    esac
    shift
done

printf '\033[1m核心制度执行链核查系统 · 端到端验收\033[0m\n'
printf '项目目录 %s\n' "${PROJECT_ROOT}"
printf '运行目录 %s｜端口 %s\n' "${RUN_DIR}" "${PORT}"
mkdir -p "${RUN_DIR}"

# ---------------------------------------------------------------------------
# 每次验收都从干净状态开始（不进「八步」计数）
# ---------------------------------------------------------------------------
# 上一轮跑批留下的状态会污染下一轮：断点已经「已开单」，再点确认就会撞
# 「整改单已开出，不允许撤回」（HTTP 409），脚本第二跑必挂。所以每次运行先
# 清掉本地库、快照与已投递的清单，只把上轮的日志留著供回看。
rm -f "${DB_PATH}" "${DB_PATH}-wal" "${DB_PATH}-shm"
rm -rf "${RUN_DIR}/snapshots"
rm -f "${BATCH_DIR}"/*.xlsx
printf '运行状态已重置（本地库 / 快照 / 已投递清单），本轮从零开始\n'

# ---------------------------------------------------------------------------
# 步骤 1：虚拟环境
# ---------------------------------------------------------------------------

step_begin "准备 Python 虚拟环境"

if [[ ! -x "${VENV_DIR}/bin/python" ]]; then
    info "创建虚拟环境 ${VENV_DIR}"
    if python3 -m venv "${VENV_DIR}"; then
        step_ok "虚拟环境就绪"
    else
        step_fail "虚拟环境创建失败（检查 python3 是否可用）"
        printf '\n验收未通过：第 1 步就断了，后续步骤不再执行。\n'
        exit 1
    fi
else
    step_ok "复用已有虚拟环境 ${VENV_DIR}"
fi
PY="${VENV_DIR}/bin/python"

# ---------------------------------------------------------------------------
# 步骤 2：依赖
# ---------------------------------------------------------------------------

step_begin "安装依赖"

if [[ "${SKIP_INSTALL}" -eq 1 ]]; then
    step_ok "按参数跳过安装（--skip-install）"
else
    # 生产依赖装进项目本身；对照测试的依赖单独装（torch 等大包，缺了只跳对照用例）。
    if "${PY}" -m pip install --disable-pip-version-check -q -e . --no-build-isolation; then
        step_ok "生产依赖安装完成（requirements.txt）"
    else
        step_fail "生产依赖安装失败（离线环境请先备好 wheel：pip download -r requirements.txt -d wheels）"
    fi
    if "${PY}" -m pip install --disable-pip-version-check -q pytest; then
        step_ok "测试依赖安装完成（pytest）"
    else
        step_fail "pytest 安装失败"
    fi
    if "${PY}" -m pip install --disable-pip-version-check -q -r requirements-dev.txt; then
        step_ok "对照测试依赖安装完成（requirements-dev.txt）"
    else
        info "对照测试依赖（torch / torch-geometric / scipy）未装上："
        info "  离线环境常见；本次会跳过依赖它们的图算子对照用例，其余用例照跑。"
    fi
fi

# ---------------------------------------------------------------------------
# 步骤 3：测试
# ---------------------------------------------------------------------------

step_begin "跑测试"

if [[ "${SKIP_TESTS}" -eq 1 ]]; then
    step_ok "按参数跳过测试（--skip-tests）"
else
    PYTEST_ARGS=(tests/ -q)
    if [[ "${FAST}" -eq 1 ]]; then
        PYTEST_ARGS=(
            tests/test_vertical_slice.py
            tests/test_service.py
            tests/test_issues_client.py
            tests/test_report_weekly.py
            -q
        )
        info "快验模式：只跑竖切与常驻服务相关的测试文件"
    elif ! "${PY}" -c "import torch, torch_geometric, scipy" >/dev/null 2>&1; then
        # 没装对照依赖时，图算子对照用例没法跑——明确点名跳过哪几个文件，不闷头跑。
        PYTEST_ARGS=(
            tests/ -q
            --ignore=tests/test_graph_subgraph.py
            --ignore=tests/test_judge_operators.py
        )
        info "未检测到对照测试依赖（torch / torch-geometric / scipy）："
        info "  本次跳过 tests/test_graph_subgraph.py 与 tests/test_judge_operators.py，其余用例照跑。"
    fi
    info "命令：${PY} -m pytest ${PYTEST_ARGS[*]}"
    if "${PY}" -m pytest "${PYTEST_ARGS[@]}" > "${RUN_DIR}/pytest.log" 2>&1; then
        step_ok "测试全绿（日志：${RUN_DIR}/pytest.log）"
    else
        step_fail "测试有失败（详见 ${RUN_DIR}/pytest.log 末尾）"
        tail -20 "${RUN_DIR}/pytest.log" || true
    fi
fi

# ---------------------------------------------------------------------------
# 步骤 4：整改单替身 + 常驻服务
# ---------------------------------------------------------------------------

step_begin "起整改单替身与常驻服务"

mkdir -p "${RUN_DIR}" "${BATCH_DIR}" "${OUT_DIR}"
URL_FILE="${RUN_DIR}/qc-issue-url"

# 上一轮写下的地址不能直接用：那一轮的替身进程已经退出，端口早换了人。
# 先把旧地址文件删掉，只认这一轮替身自己写回来的地址。
rm -f "${URL_FILE}"

# 替身只作验证层：把 QC_ISSUE_BASE_URL 指到它，正式对接时指到院内真系统。
"${PY}" scripts/stand_in_qc_issue.py --port 0 --url-file "${URL_FILE}" \
    > "${RUN_DIR}/stand-in.log" 2>&1 &
STANDIN_PID=$!

for _ in $(seq 1 40); do
    [[ -s "${URL_FILE}" ]] && break
    sleep 0.25
done
if [[ -s "${URL_FILE}" ]]; then
    ISSUE_BASE_URL="$(cat "${URL_FILE}")"
    # 地址写回来还不够，得确认它真在应答——否则常驻服务会拿着一个死端口
    # 去开整改单，报出来的是「服务不可用」而不是「地址指错了」。
    STANDIN_UP=0
    for _ in $(seq 1 40); do
        STANDIN_CODE="$(curl -sS -o /dev/null -w '%{http_code}' \
            "${ISSUE_BASE_URL%/}/health" 2>/dev/null || echo 000)"
        if [[ "${STANDIN_CODE}" == "200" ]]; then
            STANDIN_UP=1
            break
        fi
        sleep 0.25
    done
    if [[ "${STANDIN_UP}" -eq 1 ]]; then
        step_ok "整改单替身已启动（${ISSUE_BASE_URL}）"
    else
        step_fail "整改单替身没起来（详见 ${RUN_DIR}/stand-in.log）"
        ISSUE_BASE_URL=""
    fi
else
    step_fail "整改单替身没起来（详见 ${RUN_DIR}/stand-in.log）"
    ISSUE_BASE_URL=""
fi

SERVICE_LOG="${RUN_DIR}/service.log"
CSQC_BATCH_DIR="${BATCH_DIR}" \
CSQC_DB_PATH="${DB_PATH}" \
CSQC_SNAPSHOT_DIR="${RUN_DIR}/snapshots" \
CSQC_LOG_PATH="${RUN_DIR}/csqc.log" \
QC_ISSUE_BASE_URL="${ISSUE_BASE_URL}" \
QC_ISSUE_TOKEN="verify-stand-in-token" \
    "${PY}" -m csqc.service \
        --host 127.0.0.1 \
        --port "${PORT}" \
        --db "${DB_PATH}" \
        --batch-dir "${BATCH_DIR}" \
        --watch-interval 1 \
        > "${SERVICE_LOG}" 2>&1 &
SERVICE_PID=$!

SERVICE_UP=0
for _ in $(seq 1 60); do
    if curl -sS -o /dev/null "http://127.0.0.1:${PORT}/api/health" 2>/dev/null; then
        SERVICE_UP=1
        break
    fi
    sleep 0.5
done
if [[ "${SERVICE_UP}" -eq 1 ]]; then
    step_ok "常驻服务已启动（http://127.0.0.1:${PORT}/，日志：${SERVICE_LOG}）"
else
    step_fail "常驻服务没起来（端口 ${PORT} 可能被占用；日志：${SERVICE_LOG}）"
    tail -20 "${SERVICE_LOG}" || true
fi

# ---------------------------------------------------------------------------
# 步骤 5：投批次清单
# ---------------------------------------------------------------------------

step_begin "投一份样例批次清单"

BATCH_FILE="${PROJECT_ROOT}/tests/samples/batch_sample.xlsx"
if [[ ! -f "${BATCH_FILE}" ]]; then
    step_fail "样例批次清单不在（${BATCH_FILE}）"
else
    cp "${BATCH_FILE}" "${BATCH_DIR}/verify-batch.xlsx"
    TOTAL=0
    for _ in $(seq 1 60); do
        TOTAL="$(
            curl -sS "http://127.0.0.1:${PORT}/api/breaks?limit=1" 2>/dev/null \
                | "${PY}" -c 'import json,sys; print(json.load(sys.stdin).get("total", 0))' \
                2>/dev/null || echo 0
        )"
        [[ "${TOTAL}" -gt 0 ]] && break
        sleep 0.5
    done
    if [[ "${TOTAL}" -gt 0 ]]; then
        step_ok "批次已自动入链判定，产出 ${TOTAL} 条断点"
    else
        step_fail "投了批次但没等到断点（服务日志：${SERVICE_LOG}）"
    fi
fi

# ---------------------------------------------------------------------------
# 步骤 6：curl 断点清单
# ---------------------------------------------------------------------------

step_begin "curl 断点清单"

BREAKS_JSON="${RUN_DIR}/breaks.json"
if curl -sS "http://127.0.0.1:${PORT}/api/breaks?limit=5" -o "${BREAKS_JSON}"; then
    if "${PY}" - "${BREAKS_JSON}" <<'PYEOF'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    payload = json.load(handle)
total = payload.get("total", 0)
items = payload.get("items", [])
assert total > 0, f"断点清单为空（total={total}）"
first = items[0]
for field in (
    "visit_no",
    "rule_code",
    "rule_clause",
    "node_kind",
    "doc_id",
    "doc_time",
    "expected_time_field",
    "verdict",
    "basis_clause",
):
    assert field in first, f"断点缺字段 {field}"
assert first["basis_clause"], "断点缺依据原文"
print(f"    断点 {total} 条；首条 {first['visit_no']} / {first['rule_code']} / "
      f"{first['verdict']} / 依据 {first['rule_clause']}")
PYEOF
    then
        step_ok "断点清单可查、字段与依据原文齐全"
    else
        step_fail "断点清单字段不齐（详见 ${BREAKS_JSON}）"
    fi
else
    step_fail "断点清单查不到（服务可能没起来）"
fi

# ---------------------------------------------------------------------------
# 步骤 7：确认并开出整改单
# ---------------------------------------------------------------------------

step_begin "质控岗确认并开出整改单"

if [[ -s "${BREAKS_JSON}" ]]; then
    CONFIRM_BODY="$(
        "${PY}" - "${BREAKS_JSON}" <<'PYEOF'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    payload = json.load(handle)
item = payload["items"][0]
print(json.dumps(
    {
        "visit_no": item["visit_no"],
        "rule_code": item["rule_code"],
        "node_kind": item["node_kind"],
        "doc_id": item["doc_id"],
    },
    ensure_ascii=False,
))
PYEOF
    )"
    CONFIRM_CODE="$(curl -sS -o "${RUN_DIR}/confirm.json" -w '%{http_code}' \
        -X POST "http://127.0.0.1:${PORT}/api/breaks/confirm" \
        -H 'Content-Type: application/json' \
        -H 'X-Auth-User: Q-VERIFY-001' \
        -H 'X-Auth-Roles: qc_officer' \
        -H 'X-Auth-Name: 质控专员' \
        -d "${CONFIRM_BODY}" || echo 000)"
    if [[ "${CONFIRM_CODE}" == "200" ]]; then
        step_ok "断点已确认（状态：已确认）"
        ISSUE_CODE="$(curl -sS -o "${RUN_DIR}/issue.json" -w '%{http_code}' \
            -X POST "http://127.0.0.1:${PORT}/api/breaks/issue" \
            -H 'Content-Type: application/json' \
            -H 'X-Auth-User: Q-VERIFY-001' \
            -H 'X-Auth-Roles: qc_officer' \
            -H 'X-Auth-Name: 质控专员' \
            -d "${CONFIRM_BODY}" || echo 000)"
        if [[ "${ISSUE_CODE}" == "200" ]]; then
            RECEIPT="$(
                "${PY}" - "${RUN_DIR}/issue.json" <<'PYEOF'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    payload = json.load(handle)
receipt = payload.get("receipt_no", "")
assert receipt, f"开单响应里没有回执号：{payload}"
print(receipt)
PYEOF
            )"
            step_ok "整改单已开出，回执号 ${RECEIPT}（替身上验，正式对接换环境变量即可）"
        else
            step_fail "开整改单失败（HTTP ${ISSUE_CODE}，详见 ${RUN_DIR}/issue.json）"
        fi
    else
        step_fail "确认断点失败（HTTP ${CONFIRM_CODE}，详见 ${RUN_DIR}/confirm.json）"
    fi
else
    step_fail "没有断点可确认，跳过"
fi

# ---------------------------------------------------------------------------
# 步骤 8：导出核查表
# ---------------------------------------------------------------------------

step_begin "导出《核心制度执行链核查表》"

if "${PY}" -m csqc.cli weekly --db "${DB_PATH}" --out-dir "${OUT_DIR}" \
    > "${RUN_DIR}/weekly.log" 2>&1; then
    TABLE="${OUT_DIR}/weekly-check-table.xlsx"
    if [[ -f "${TABLE}" ]]; then
        step_ok "核查表已导出：${TABLE}"
        info "$(grep -E '统计口径|脱敏规则' "${RUN_DIR}/weekly.log" | head -2 | tr '\n' ' ')"
    else
        step_fail "核查表没落盘（${TABLE}）"
    fi
else
    step_fail "导出核查表失败（详见 ${RUN_DIR}/weekly.log）"
    tail -10 "${RUN_DIR}/weekly.log" || true
fi

# ---------------------------------------------------------------------------
# 收尾：停服务 + 对照表
# ---------------------------------------------------------------------------

cleanup
SERVICE_PID=""
STANDIN_PID=""

printf '\n\033[1m验收对照表\033[0m\n'
cat <<'TABLE_EOF'
通道                 本次验证方式（替身验证）                        正式对接（把环境变量指过去即可）
-------------------- --------------------------------------------- ----------------------------------------------
批次清单投递         替身验证：样例 xlsx（真实形态脏数据）           正式对接：质控科把导出表放进 inbox/batch/
HIS/EMR 只读视图     未接（凭据未提供，本轮不装配该源）              正式对接：$HIS_DB_DSN / $HIS_DB_USER / $HIS_DB_PASSWORD
院内主数据 MDM       未接（凭据未提供，本轮不装配该源）              正式对接：$MDM_BASE_URL / $MDM_TOKEN
医务科整改单系统     替身验证：本机回环 HTTP 替身（真协议真字段）    正式对接：$QC_ISSUE_BASE_URL / $QC_ISSUE_TOKEN
浏览器实时页         替身验证：真 uvicorn + curl 取数                正式对接：浏览器打开 http://127.0.0.1:8765/
TABLE_EOF

if [[ "${KEEP}" -eq 0 && -d "${RUN_DIR}" ]]; then
    info ""
    info "中间件留在 ${RUN_DIR}/（跑批产物在 ${OUT_DIR}/，一并保留供核对）"
fi

printf '\n'
if [[ "${FAILURES}" -eq 0 ]]; then
    printf '\033[32m验收通过\033[0m：%d 步全绿。\n' "${STEPS}"
    exit 0
fi
printf '\033[31m验收未通过\033[0m：%d 步失败（共 %d 步）。\n' "${FAILURES}" "${STEPS}"
exit 1
