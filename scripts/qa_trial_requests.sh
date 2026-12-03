#!/usr/bin/env bash
# =============================================================================
# 跳题规则质检覆盖 —— 试跑请求（curl 版）
#
# 演示：问卷换了跳题规则后，质检员如何核对试填样卷、复用有效样卷、
#       并生成补齐覆盖所需的最少新卷（换规则后补测）。
#
# 用法：
#   1) 先拉起服务：  docker compose up --build        （或 bash scripts/run_dev.sh）
#   2) 再跑本脚本：  bash scripts/qa_trial_requests.sh
#   也可指定地址：   API_BASE=http://192.168.1.10:8000 bash scripts/qa_trial_requests.sh
#
# 依赖：curl、jq、python3（仅用于从 app/data/qa_samples.json 提取样卷 JSON）。
# 说明：完整断言版见 scripts/qa_trial.py（纯标准库，无需 jq）。
# =============================================================================
set -euo pipefail

BASE="${API_BASE:-http://127.0.0.1:8000}"
JQ="$(command -v jq || true)"
if [[ -z "${JQ}" ]]; then
  echo "缺少 jq，请先安装（Debian/Ubuntu: apt install jq），或直接运行 python3 scripts/qa_trial.py" >&2
  exit 2
fi

PASS=0; FAIL=0
ok()   { echo "  ✅ $*"; PASS=$((PASS+1)); }
bad()  { echo "  ❌ $*"; FAIL=$((FAIL+1)); }
assert_eq() {
  local desc="$1" actual="$2" expected="$3"
  if [[ "${actual}" == "${expected}" ]]; then ok "${desc} (= ${expected})";
  else bad "${desc}: 实际='${actual}' 期望='${expected}'"; fi
}

# req <METHOD> <PATH> [JSON_BODY] —— 响应体写入 BODY，HTTP 状态写入 CODE
req() {
  local method="$1" path="$2" body="${3:-}"
  echo ""
  echo "→ ${method} ${path}"
  if [[ -n "${body}" ]]; then
    echo "  body: $(printf '%s' "${body}" | head -c 220)..."
    RESP="$(curl -sS -w $'\n%{http_code}' -X "${method}" "${BASE}${path}" \
      -H 'Content-Type: application/json' -d "${body}")"
  else
    RESP="$(curl -sS -w $'\n%{http_code}' -X "${method}" "${BASE}${path}")"
  fi
  CODE="$(printf '%s' "${RESP}" | tail -n1)"
  BODY="$(printf '%s' "${RESP}" | sed '$d')"
  echo "← HTTP ${CODE}"
  printf '%s\n' "${BODY}" | "${JQ}" -C '.' 2>/dev/null | head -60 || printf '%s\n' "${BODY}" | head -60
}

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SAMPLES_PAYLOAD="$(python3 - "${SCRIPT_DIR}" <<'PY'
import json, sys
raw = json.load(open(f"{sys.argv[1]}/../app/data/qa_samples.json", encoding="utf-8"))
samples = [{k: v for k, v in s.items() if not k.startswith("_")} for s in raw["samples"]]
print(json.dumps({"samples": samples}, ensure_ascii=False))
PY
)"

echo "================ 跳题规则质检覆盖 curl 试跑，目标 ${BASE} ================"

# 0. 健康检查 + 重置演示库
req GET /health
assert_eq "health status" "$(printf '%s' "${BODY}" | jq -r '.status')" "ok"
req POST /api/admin/reset-demo
assert_eq "reset rules" "$(printf '%s' "${BODY}" | jq -r '.rules')" "7"

# 1. 读取现行题目与规则 -> 待覆盖分支
req GET /api/qa/branches
assert_eq "待覆盖分支数" "$(printf '%s' "${BODY}" | jq '.questionnaire.branch_count')" "28"
assert_eq "题量上限" "$(printf '%s' "${BODY}" | jq '.questionnaire.max_questions')" "40"
assert_eq "Q01=central->Q02 应出现" \
  "$(printf '%s' "${BODY}" | jq -r '.branches[] | select(.branch_id=="Q01=central->Q02") | .expected_behavior')" "appear"
assert_eq "Q01=gas->Q02 应跳过" \
  "$(printf '%s' "${BODY}" | jq -r '.branches[] | select(.branch_id=="Q01=gas->Q02") | .expected_behavior')" "skip"

# 2. 核对试填样卷（app/data/qa_samples.json，9 份）
req POST /api/qa/evaluate "${SAMPLES_PAYLOAD}"
assert_eq "有效样卷数" "$(printf '%s' "${BODY}" | jq '.samples.valid')" "4"
assert_eq "无效样卷数" "$(printf '%s' "${BODY}" | jq '.samples.invalid')" "5"
assert_eq "无效样卷编号" \
  "$(printf '%s' "${BODY}" | jq -r '[.invalid_samples[].sample_id] | join(" ")')" "S-105 S-106 S-107 S-108 S-109"
assert_eq "S-105 漏答" \
  "$(printf '%s' "${BODY}" | jq -r '.invalid_samples[] | select(.sample_id=="S-105") | [.reasons[].code] | join(",")')" \
  "MISSING_ANSWER,OBSERVED_MISMATCH"
assert_eq "S-107 答案无效" \
  "$(printf '%s' "${BODY}" | jq -r '.invalid_samples[] | select(.sample_id=="S-107") | .reasons[0].code')" "OPTION_INVALID"
assert_eq "已覆盖分支" "$(printf '%s' "${BODY}" | jq '.coverage.covered')" "14"

# 3. 沿用有效样卷，生成补齐覆盖的最少新卷
req POST /api/qa/plan "${SAMPLES_PAYLOAD}"
assert_eq "最少新卷数" "$(printf '%s' "${BODY}" | jq '.plan.new_sheet_count')" "10"
assert_eq "复用的有效样卷" \
  "$(printf '%s' "${BODY}" | jq -r '.plan.reused_valid_samples | join(" ")')" "S-101 S-102 S-103 S-104"
assert_eq "生成后无未覆盖分支" "$(printf '%s' "${BODY}" | jq '.plan.remaining_uncovered_after_plan | length')" "0"
echo "  新卷示例（每份含全部应答题答案与预期出现题号）："
printf '%s\n' "${BODY}" | jq -c '.new_sheets[0] | {sheet_id, answers, expected_questions, covers_branches}'

# 4. 复用样卷 + 新卷 -> 全覆盖（复用样卷演示）
COMBINED="$(printf '%s' "${BODY}" | jq -c --argjson orig "${SAMPLES_PAYLOAD}" '
  . as $p
  | {samples: (
      [$orig.samples[] | select(.sample_id as $id | $p.plan.reused_valid_samples | index($id))]
      + [$p.new_sheets[] | {sample_id: .sheet_id, answers: .answers, observed: .expected_questions}]
    )}')"
req POST /api/qa/evaluate "${COMBINED}"
assert_eq "复用+新卷全覆盖" "$(printf '%s' "${BODY}" | jq -r '"\(.coverage.covered)/\(.coverage.total)"')" "28/28"

# 5. 换跳题规则：改 Q06/Q08 触发项 + 新增 Q12<-Q11(yes)
NEW_RULES='{"questions": [], "rules": [
  {"target_question_id":"Q02","predecessor_question_id":"Q01","trigger_option":"central"},
  {"target_question_id":"Q03","predecessor_question_id":"Q02","trigger_option":"meter"},
  {"target_question_id":"Q04","predecessor_question_id":"Q03","trigger_option":"faulty"},
  {"target_question_id":"Q05","predecessor_question_id":"Q01","trigger_option":"gas"},
  {"target_question_id":"Q06","predecessor_question_id":"Q05","trigger_option":"stove"},
  {"target_question_id":"Q07","predecessor_question_id":"Q01","trigger_option":"electric"},
  {"target_question_id":"Q08","predecessor_question_id":"Q07","trigger_option":"ac"},
  {"target_question_id":"Q12","predecessor_question_id":"Q11","trigger_option":"yes"}
]}'
req POST /api/admin/import/rules "${NEW_RULES}"
assert_eq "新规则集替换为 8 条" "$(printf '%s' "${BODY}" | jq '.import.rules_replaced')" "8"
req GET /api/qa/branches
assert_eq "换规则后分支数" "$(printf '%s' "${BODY}" | jq '.questionnaire.branch_count')" "31"

# 6. 换规则后用原样卷重新核对：哪些还能复用
req POST /api/qa/evaluate "${SAMPLES_PAYLOAD}"
assert_eq "换规则后仍有效的样卷" \
  "$(printf '%s' "${BODY}" | jq -r '.valid_sample_ids | join(" ")')" "S-101"
assert_eq "S-103 因 Q06 触发项变更判为多答" \
  "$(printf '%s' "${BODY}" | jq -r '.invalid_samples[] | select(.sample_id=="S-103") | [.reasons[].code] | contains(["EXTRA_ANSWER"])')" "true"

# 7. 换规则后的补测计划
req POST /api/qa/plan "${SAMPLES_PAYLOAD}"
assert_eq "补测最少新卷数" "$(printf '%s' "${BODY}" | jq '.plan.new_sheet_count')" "13"
COMBINED2="$(printf '%s' "${BODY}" | jq -c --argjson orig "${SAMPLES_PAYLOAD}" '
  . as $p
  | {samples: (
      [$orig.samples[] | select(.sample_id as $id | $p.plan.reused_valid_samples | index($id))]
      + [$p.new_sheets[] | {sample_id: .sheet_id, answers: .answers, observed: .expected_questions}]
    )}')"
req POST /api/qa/evaluate "${COMBINED2}"
assert_eq "换规则补测后全覆盖" "$(printf '%s' "${BODY}" | jq -r '"\(.coverage.covered)/\(.coverage.total)"')" "31/31"

echo ""
echo "================ 断言结果：PASS=${PASS} FAIL=${FAIL} ================"
if [[ "${FAIL}" -ne 0 ]]; then
  echo "❌ curl 试跑存在失败断言，请查看上方输出" >&2
  exit 1
fi
echo "✅ curl 试跑全部通过"
