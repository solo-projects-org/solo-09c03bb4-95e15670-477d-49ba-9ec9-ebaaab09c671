#!/usr/bin/env python3
"""跳题规则质检覆盖 —— 端到端试跑脚本（仅用 Python 标准库）。

演示『问卷换了跳题规则后，质检员如何知道哪些分支还要重测』：
  0. 健康检查 / 重置演示库
  1. GET  /api/qa/branches    读取现行题目与规则 -> 28 条待覆盖分支
  2. POST /api/qa/evaluate    核对 9 份试填样卷 -> 4 份有效、5 份列出编号与原因
  3. POST /api/qa/plan        沿用 4 份有效样卷 -> 生成 10 份最少新卷
  4. 复用有效样卷 + 新卷再核对 -> 28/28 全覆盖（复用样卷演示）
  5. 换跳题规则（改 2 个触发项 + 新增 1 条规则）-> 31 条分支
  6. 原样卷重新核对 -> 仅 1 份仍有效（换规则后老样卷要重测）
  7. 再次 plan -> 13 份新卷；复用 + 新卷 -> 31/31 全覆盖（补测完成）

用法：
  python3 scripts/qa_trial.py                      # 默认 http://127.0.0.1:8000
  API_BASE=http://host:8000 python3 scripts/qa_trial.py
退出码：全部断言通过为 0，否则为 1。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "app" / "data"

try:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
except Exception:
    pass


class ApiClient:
    def __init__(self, base: str):
        self.base = base.rstrip("/")

    def call(self, method: str, path: str, body: dict | None = None):
        url = f"{self.base}{path}"
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = Request(url, data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=20) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else None)
        except HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {"raw": raw}
            return exc.code, payload
        except URLError as exc:
            raise SystemExit(
                f"\n[连接失败] 无法访问 {url}：{exc.reason}\n"
                "请先启动 API，例如：\n"
                "  docker compose up --build\n"
                "  或：bash scripts/run_dev.sh"
            )


PASS_COUNT = 0
FAIL_COUNT = 0
FAILURES: list[tuple[str, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASS_COUNT, FAIL_COUNT
    if condition:
        PASS_COUNT += 1
        print(f"    ✅ {name}")
    else:
        FAIL_COUNT += 1
        FAILURES.append((name, detail))
        print(f"    ❌ {name}  {detail}")


def section(title: str) -> None:
    print(f"\n{'=' * 78}\n{title}\n{'=' * 78}")


def show_request(method: str, path: str, body: dict | None = None) -> None:
    line = f"  → {method} {path}"
    if body is not None:
        compact = json.dumps(body, ensure_ascii=False)
        if len(compact) > 220:
            compact = compact[:217] + "..."
        line += f"  body={compact}"
    print(line)


def load_samples() -> list[dict]:
    raw = json.loads((DATA_DIR / "qa_samples.json").read_text(encoding="utf-8"))
    return [
        {k: v for k, v in s.items() if not k.startswith("_")}
        for s in raw["samples"]
    ]


# 换规则后的新规则集：Q06 触发项 wall_hung->stove、Q08 触发项 heater->ac，
# 并新增 Q12<-Q11(yes)（Q12 由无条件题变为条件题）。
NEW_RULES = [
    {"target_question_id": "Q02", "predecessor_question_id": "Q01", "trigger_option": "central"},
    {"target_question_id": "Q03", "predecessor_question_id": "Q02", "trigger_option": "meter"},
    {"target_question_id": "Q04", "predecessor_question_id": "Q03", "trigger_option": "faulty"},
    {"target_question_id": "Q05", "predecessor_question_id": "Q01", "trigger_option": "gas"},
    {"target_question_id": "Q06", "predecessor_question_id": "Q05", "trigger_option": "stove"},
    {"target_question_id": "Q07", "predecessor_question_id": "Q01", "trigger_option": "electric"},
    {"target_question_id": "Q08", "predecessor_question_id": "Q07", "trigger_option": "ac"},
    {"target_question_id": "Q12", "predecessor_question_id": "Q11", "trigger_option": "yes"},
]


def reason_codes(invalid_samples: list[dict], sample_id: str) -> list[str]:
    for item in invalid_samples:
        if item["sample_id"] == sample_id:
            return [r["code"] for r in item["reasons"]]
    return []


def main() -> int:
    parser = argparse.ArgumentParser(description="跳题规则质检覆盖 API 端到端试跑")
    parser.add_argument("--base", default=os.environ.get("API_BASE", "http://127.0.0.1:8000"))
    parser.add_argument("--no-reset", action="store_true", help="不调用 /api/admin/reset-demo")
    args = parser.parse_args()

    api = ApiClient(args.base)
    print(f"跳题规则质检覆盖 · 试跑目标：{args.base}")

    # 0. 健康检查 + 重置 ------------------------------------------------------
    section("0. 健康检查 / 重置演示库")
    status, health = api.call("GET", "/health")
    show_request("GET", "/health")
    check("GET /health 200 且 status=ok", status == 200 and health and health.get("status") == "ok")
    if not args.no_reset:
        status, reset = api.call("POST", "/api/admin/reset-demo")
        show_request("POST", "/api/admin/reset-demo")
        check("重置演示库 200，11 题 / 7 规则",
              status == 200 and reset and reset.get("questions") == 11 and reset.get("rules") == 7,
              detail=f"status={status} body={reset}")

    # 1. 待覆盖分支 ------------------------------------------------------------
    section("1. GET /api/qa/branches：读取现行题目与规则，列出待覆盖分支")
    status, br = api.call("GET", "/api/qa/branches")
    show_request("GET", "/api/qa/branches")
    meta = br.get("questionnaire", {}) if br else {}
    print(f"    ← HTTP {status}  {json.dumps(meta, ensure_ascii=False)}")
    check("11 题 / 7 规则 / 28 条待覆盖分支 / 上限 40 题",
          status == 200 and meta.get("questions") == 11 and meta.get("rules") == 7
          and meta.get("branch_count") == 28 and meta.get("max_questions") == 40,
          detail=json.dumps(meta, ensure_ascii=False))
    branches = br.get("branches", []) if br else []
    bmap = {b["branch_id"]: b for b in branches}
    check("分支示例：Q01=central->Q02 应出现；Q01=gas->Q02 应跳过",
          bmap.get("Q01=central->Q02", {}).get("expected_behavior") == "appear"
          and bmap.get("Q01=gas->Q02", {}).get("expected_behavior") == "skip",
          detail=json.dumps(bmap.get("Q01=central->Q02"), ensure_ascii=False))
    check("每道条件题都覆盖前题全部选项（Q02<-Q01 五条、Q04<-Q03 三条）",
          sum(1 for b in branches if b["target_question_id"] == "Q02") == 5
          and sum(1 for b in branches if b["target_question_id"] == "Q04") == 3)

    # 2. 核对试填样卷 ----------------------------------------------------------
    section("2. POST /api/qa/evaluate：沿整条跳题路径核对 9 份试填样卷")
    samples = load_samples()
    status, ev = api.call("POST", "/api/qa/evaluate", {"samples": samples})
    show_request("POST", "/api/qa/evaluate", {"samples": f"<{len(samples)} 份样卷>"})
    print(f"    ← HTTP {status}  samples={ev.get('samples')}  coverage={ev.get('coverage', {}).get('covered')}/{ev.get('coverage', {}).get('total')}")
    check("9 份样卷：4 份通过核对、5 份无效",
          status == 200 and ev["samples"] == {"total": 9, "valid": 4, "invalid": 5},
          detail=json.dumps(ev.get("samples"), ensure_ascii=False))
    check("有效样卷为 S-101~S-104",
          ev.get("valid_sample_ids") == ["S-101", "S-102", "S-103", "S-104"],
          detail=str(ev.get("valid_sample_ids")))
    inv = ev.get("invalid_samples", [])
    check("S-105 漏答（MISSING_ANSWER）且实测题号不符",
          reason_codes(inv, "S-105") == ["MISSING_ANSWER", "OBSERVED_MISMATCH"],
          detail=str(reason_codes(inv, "S-105")))
    check("S-106 多答（EXTRA_ANSWER）且实测题号不符",
          reason_codes(inv, "S-106") == ["EXTRA_ANSWER", "OBSERVED_MISMATCH"],
          detail=str(reason_codes(inv, "S-106")))
    check("S-107 答案无效（OPTION_INVALID）",
          reason_codes(inv, "S-107") == ["OPTION_INVALID"],
          detail=str(reason_codes(inv, "S-107")))
    check("S-108 实测题号与规则不符（OBSERVED_MISMATCH）",
          reason_codes(inv, "S-108") == ["OBSERVED_MISMATCH"],
          detail=str(reason_codes(inv, "S-108")))
    check("S-109 未知题号（UNKNOWN_QUESTION）",
          reason_codes(inv, "S-109") == ["UNKNOWN_QUESTION"],
          detail=str(reason_codes(inv, "S-109")))
    cov = ev.get("coverage", {})
    check("有效样卷覆盖 14/28 条分支，剩 14 条未覆盖",
          cov.get("covered") == 14 and cov.get("uncovered") == 14 and cov.get("total") == 28,
          detail=json.dumps(cov, ensure_ascii=False))
    s106_branch = next((b for b in ev["branches"] if b["branch_id"] == "Q05=stove->Q06"), None)
    check("无效样卷不计入覆盖：Q05=stove->Q06 仍显示未覆盖（S-106 虽答过但整份作废）",
          s106_branch is not None and s106_branch["covered"] is False and s106_branch["covered_by"] == [],
          detail=json.dumps(s106_branch, ensure_ascii=False))

    # 3. 最少新卷 --------------------------------------------------------------
    section("3. POST /api/qa/plan：沿用有效样卷，生成补齐覆盖的最少新卷")
    status, plan = api.call("POST", "/api/qa/plan", {"samples": samples})
    show_request("POST", "/api/qa/plan", {"samples": f"<{len(samples)} 份样卷>"})
    new_sheets = plan.get("new_sheets", []) if plan else []
    print(f"    ← HTTP {status}  new_sheet_count={plan.get('plan', {}).get('new_sheet_count')}")
    check("生成 10 份新卷（精确最少）",
          status == 200 and plan["plan"]["new_sheet_count"] == 10 and len(new_sheets) == 10,
          detail=json.dumps(plan.get("plan"), ensure_ascii=False))
    check("复用通过核对的 4 份样卷",
          plan["plan"]["reused_valid_samples"] == ["S-101", "S-102", "S-103", "S-104"])
    covered_by_new = set()
    for s in new_sheets:
        covered_by_new.update(s["covers_branches"])
    check("新卷合起来覆盖全部 14 条未覆盖分支，无遗漏",
          covered_by_new == set(ev["coverage"]["uncovered_branch_ids"])
          and plan["plan"]["remaining_uncovered_after_plan"] == [],
          detail=f"covers={sorted(covered_by_new)}")
    s01 = new_sheets[0] if new_sheets else {}
    check("每份新卷给出全部应答题答案与预期出现题号",
          bool(s01.get("answers")) and bool(s01.get("expected_questions"))
          and set(s01["answers"]) == set(s01["expected_questions"]),
          detail=json.dumps(s01, ensure_ascii=False))

    # 4. 复用样卷 + 新卷 -> 全覆盖 ---------------------------------------------
    section("4. 复用有效样卷 + 生成新卷，再核对 -> 应达 28/28 全覆盖")
    reuse = [s for s in samples if s["sample_id"] in plan["plan"]["reused_valid_samples"]]
    generated = [
        {"sample_id": s["sheet_id"], "answers": s["answers"], "observed": s["expected_questions"]}
        for s in new_sheets
    ]
    status, ev2 = api.call("POST", "/api/qa/evaluate", {"samples": reuse + generated})
    show_request("POST", "/api/qa/evaluate", {"samples": "<4 份复用 + 10 份新卷>"})
    check("复用+新卷全部通过核对（14 份全有效）",
          status == 200 and ev2["samples"] == {"total": 14, "valid": 14, "invalid": 0},
          detail=json.dumps(ev2.get("samples"), ensure_ascii=False))
    check("覆盖达 28/28，无未覆盖分支",
          ev2["coverage"]["covered"] == 28 and ev2["coverage"]["uncovered"] == 0,
          detail=json.dumps(ev2.get("coverage"), ensure_ascii=False))

    # 5. 换跳题规则 ------------------------------------------------------------
    section("5. 换跳题规则：改 Q06/Q08 触发项 + 新增 Q12<-Q11(yes)")
    status, qresp = api.call("GET", "/api/questions")
    q_payload = [
        {"id": q["id"], "title": q["title"], "order_index": q["order_index"],
         "qtype": q["qtype"], "options": q["options"]}
        for q in qresp.get("questions", [])
    ]
    status, imp = api.call("POST", "/api/admin/import/rules",
                           {"questions": q_payload, "rules": NEW_RULES})
    show_request("POST", "/api/admin/import/rules", {"rules": f"<{len(NEW_RULES)} 条新规则>"})
    check("新规则集导入成功（8 条整体替换）",
          status == 200 and imp and imp.get("import", {}).get("rules_replaced") == 8,
          detail=f"status={status} body={imp}")
    status, br2 = api.call("GET", "/api/qa/branches")
    check("换规则后待覆盖分支变为 31 条（新增 Q12<-Q11 的 3 条）",
          status == 200 and br2["questionnaire"]["branch_count"] == 31
          and br2["questionnaire"]["rules"] == 8,
          detail=json.dumps(br2.get("questionnaire"), ensure_ascii=False))

    # 6. 换规则后重测原样卷 ----------------------------------------------------
    section("6. 换规则后用原样卷重新核对：哪些老样卷还能复用")
    status, ev3 = api.call("POST", "/api/qa/evaluate", {"samples": samples})
    show_request("POST", "/api/qa/evaluate", {"samples": "<原 9 份样卷>"})
    print(f"    ← HTTP {status}  valid={ev3.get('valid_sample_ids')}  coverage={ev3.get('coverage', {}).get('covered')}/{ev3.get('coverage', {}).get('total')}")
    check("仅 S-101 仍有效可复用",
          status == 200 and ev3.get("valid_sample_ids") == ["S-101"],
          detail=str(ev3.get("valid_sample_ids")))
    inv3 = ev3.get("invalid_samples", [])
    check("S-102 因新规则 Q12<-Q11 变成多答（Q11=no 时 Q12 不该答）",
          "EXTRA_ANSWER" in reason_codes(inv3, "S-102"),
          detail=str(reason_codes(inv3, "S-102")))
    check("S-103 因 Q06 触发项改为 stove 变成多答（Q05=wall_hung 时 Q06 不该答）",
          "EXTRA_ANSWER" in reason_codes(inv3, "S-103"),
          detail=str(reason_codes(inv3, "S-103")))
    check("S-104 因 Q08 触发项改为 ac 变成多答（Q07=heater 时 Q08 不该答）",
          "EXTRA_ANSWER" in reason_codes(inv3, "S-104"),
          detail=str(reason_codes(inv3, "S-104")))
    check("换规则后仅剩 6/31 条分支被覆盖",
          ev3["coverage"]["covered"] == 6 and ev3["coverage"]["total"] == 31,
          detail=json.dumps(ev3.get("coverage"), ensure_ascii=False))

    # 7. 换规则后的补测计划 ----------------------------------------------------
    section("7. 换规则后的补测：plan 生成最少新卷 -> 31/31 全覆盖")
    status, plan2 = api.call("POST", "/api/qa/plan", {"samples": samples})
    show_request("POST", "/api/qa/plan", {"samples": "<原 9 份样卷>"})
    new2 = plan2.get("new_sheets", []) if plan2 else []
    check("补测需 13 份新卷（精确最少）",
          status == 200 and plan2["plan"]["new_sheet_count"] == 13 and len(new2) == 13,
          detail=json.dumps(plan2.get("plan"), ensure_ascii=False))
    check("补测计划仍复用 S-101",
          plan2["plan"]["reused_valid_samples"] == ["S-101"])
    reuse2 = [s for s in samples if s["sample_id"] in plan2["plan"]["reused_valid_samples"]]
    generated2 = [
        {"sample_id": s["sheet_id"], "answers": s["answers"], "observed": s["expected_questions"]}
        for s in new2
    ]
    status, ev4 = api.call("POST", "/api/qa/evaluate", {"samples": reuse2 + generated2})
    check("复用 S-101 + 13 份新卷 -> 31/31 全覆盖（补测完成）",
          status == 200 and ev4["coverage"]["covered"] == 31
          and ev4["coverage"]["uncovered"] == 0
          and ev4["samples"]["invalid"] == 0,
          detail=json.dumps(ev4.get("coverage"), ensure_ascii=False))

    # 汇总 ---------------------------------------------------------------------
    section("试跑汇总")
    print(f"PASS={PASS_COUNT}  FAIL={FAIL_COUNT}")
    if FAILURES:
        print("失败项：")
        for name, detail in FAILURES:
            print(f"  - {name}  {detail}")
        return 1
    print("✅ 跳题规则质检覆盖试跑全部通过：样卷核对 / 复用 / 最少新卷 / 换规则补测")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
