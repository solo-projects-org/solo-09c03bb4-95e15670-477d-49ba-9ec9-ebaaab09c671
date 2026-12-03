# 供暖调查 · 跳题规则补访 + 规则质检覆盖 API（FastAPI + SQLite + Docker Compose）

供暖调查出数前，按跳题规则把“该答却未答”的住户漏答补齐：

- **导入**：用 FastAPI 导入一套跳题规则和匿名答卷，落入 SQLite。
- **跳题判定**：每道条件题只看一道更早的题；前题本身沿路径“该答”，且答案命中规则指定选项，本题才轮到作答（支持链式路径，如 `Q04 ← Q03 ← Q02 ← Q01`）。
- **按题领单**：调查员按题领取补访名单，只列“该答却未答”的匿名户，并为每户、每题生成一枚一次性回填凭据（含领单瞬间的跳题路径快照）。
- **质检更正**：更正原答后，名单始终按最新答案实时重算，并返回受影响条件题的“更正前/后是否该答”。
- **凭据回填**：回填时若跳题路径上任一前题在领单后被改过（版本/值变化），或本题已填，一律 `409` 退回；只改同户路径外无关题（如家庭人数 Q10）不拦截。
- **留痕**：导入、质检更正、回填全部写入审计表；凭据批次/状态可查。

问卷换了跳题规则后，质检员还要知道**哪些分支还得重测**（v1.1.0 新增）：

- **待覆盖分支**：读取现行题目和规则，每道条件题 × 前题每个选项 = 一条分支（前题出现且答该选项时，本题应出现/应跳过）。
- **样卷核对**：接收试填样卷（编号、答案、实测出现的题号），沿整条跳题路径核对；漏答、多答、答案无效、实测题号与规则不符的样卷列出编号与原因，**整份不计入覆盖**。
- **最少新卷**：沿用通过核对的样卷，为剩余未覆盖分支生成**精确最少**的新卷，每份给出所有应答题的答案和预期出现的题号；换规则后重新核对即可得到补测清单。

---

## 1. 题面要求与实现对照

| 题面要求 | 实现 | 验证 |
| --- | --- | --- |
| FastAPI 导入跳题规则与匿名答卷，存 SQLite | `POST /api/admin/import/rules`、`/responses`、`/bundle`；SQLAlchemy + SQLite（WAL、外键开）；样例数据在 `app/data/*.json`，首启自动播种 | `trial.py` 第 2 步；pytest `test_*` |
| 条件题只看一道更早的题，前题该答且答中指定选项才轮到 | `app/domain.py::is_due` 递归判定；`skip_rules.target_question_id` 唯一（一题一规则）；导入校验前题 `order_index` 更小、触发选项合法、无环 | selftest A 组 11 项领域断言 |
| 按题领名单，只列该答未答户，每户附本题回填凭据 | `GET /api/followups/{qid}/pending`（实时预览）、`POST /api/followups/claim`（建批次+凭据+路径快照） | trial 第 4–5 步 |
| 质检更正原答后按新答案出名单 | `POST /api/qc/correct`（版本 +1、审计）；名单实时重算；响应含 `affected_questions` 前后该答对比 | trial 第 6 步；pytest `test_qc_correction_reshapes_list` |
| 路径任一前题领单后改过 → 退回 | 凭据保存路径快照（值/版本/时间 + SHA256 指纹）；回填逐项比对版本与值，不一致返回 `409 PATH_CHANGED` 并列出被改前题 | trial 第 7 步（HH-010/Q03 v1→v2） |
| 本题已填 → 退回 | 回填前查当前答案/凭据状态，返回 `409 ALREADY_FILLED`；重复回填同样拒绝 | trial 第 10 步 |
| 只改同户无关题仍可回填 | 比对范围仅限跳题链上的前题；Q10 不在任何路径上，更正后 Q04 凭据仍可回填 | trial 第 8–9 步（HH-002/Q10） |
| Docker Compose 拉起 API，附试跑请求 | `Dockerfile` + `docker-compose.yml`（命名卷持久化 SQLite、健康检查、自动播种）；`scripts/trial.py`（45 断言）与 `scripts/trial_requests.sh`（curl+jq，22 断言） | 见第 8 节实测结果 |
| 交付前核对、自测、说明功能/结果/未完成项 | `scripts/selftest.py`（63 断言）、`tests/`（27 pytest）、本 README 第 8–10 节 | 已全部实跑 |
| **加 API：读取现行题目和规则，列出待核对分支** | `GET /api/qa/branches`：每道条件题 × 前题每个选项 = 一条分支（应出现/应跳过），`app/qa.py::compute_branches` | qa_trial 第 1 步；pytest `test_branches_listing` |
| **接收试填样卷（编号、答案、实测题号）并沿整条跳题路径核对** | `POST /api/qa/evaluate`：`app/qa.py::validate_sample` 先算该答集（含链式路径），再逐项比对答案与实测题号 | qa_trial 第 2 步；pytest `test_evaluate_*` |
| **漏答/多答/答案无效/实测题号不符 → 列出编号，整份不计入覆盖** | 四类原因码 `MISSING_ANSWER / EXTRA_ANSWER / OPTION_INVALID(含 UNKNOWN_QUESTION) / OBSERVED_MISMATCH`，一份样卷可列多条原因；无效样卷不进 `covered_by` | qa_trial 第 2 步（S-105~S-109）；selftest G 组 |
| **每道条件题试遍前题出现时的各个选项，核对本题出现还是跳过** | 分支模型即『前题每个选项 × 应出现/应跳过』；通过核对的样卷按前题实际答案覆盖对应分支 | `GET /api/qa/branches` 输出 28 条分支 |
| **沿用通过核对的样卷，生成补齐覆盖的最少新卷** | `POST /api/qa/plan`：有效样卷计入覆盖，剩余分支由 `app/qa.py::_minimal_new_sheets` 生成新卷；每份给出全部应答题答案 + 预期出现题号 | qa_trial 第 3–4 步（10 份新卷 → 28/28） |
| **换规则后补测** | 规则经 `/api/admin/import/rules` 整体替换后重发同一批样卷：仍有效的自动复用，失效的列出原因，plan 给出补测新卷 | qa_trial 第 5–7 步（31 分支、13 份新卷 → 31/31） |
| **限 40 道有选项单选题，不枚举整卷答法** | 超限 `422 QA_LIMIT_EXCEEDED`、非单选/无选项 `422 QA_UNSUPPORTED_QUESTION`；最少新卷用选项树递归（多项式），不枚举 ∏\|选项\| 的整卷答法 | pytest `test_limit_40_questions` 等 |

## 2. 目录结构

```
/workspace
├── Dockerfile                     # python:3.12-slim + 锁定依赖 + uvicorn
├── docker-compose.yml             # 一键拉起 API，SQLite 放命名卷 /data
├── requirements.txt               # 运行依赖（本机实测版本锁定）
├── requirements-dev.txt           # httpx / pytest（自测用）
├── .dockerignore / .gitignore
├── app/
│   ├── main.py                    # FastAPI 路由、异常处理、启动播种
│   ├── config.py                  # 环境变量配置（DB 路径/自动播种/重置开关）
│   ├── database.py                # 引擎、会话、SQLite PRAGMA、建表
│   ├── models.py                  # Question/SkipRule/Household/Answer/AnswerAudit/ListBatch/FollowupTicket
│   ├── schemas.py                 # Pydantic 请求模型
│   ├── domain.py                   # 路径链、is_due 递归、快照指纹、变更比对、选项校验
│   ├── services.py                # 导入/领单/更正/回填/审计/统计业务逻辑
│   ├── qa.py                      # 质检覆盖：样卷核对、分支覆盖、最少新卷（选项树递归）
│   ├── seed.py                    # 读取 app/data JSON 装载 / 重置演示库
│   └── data/
│       ├── questions.json          # 11 道供暖调查题（含选项）
│       ├── skip_rules.json        # 7 条跳题规则（每条条件题仅一个前题）
│       ├── responses.json          # 10 户匿名答卷、53 条答案（含 4 处刻意漏答）
│       └── qa_samples.json         # 9 份试填样卷（4 有效 + 5 份各含一类典型问题）
├── scripts/
│   ├── trial.py                   # 端到端试跑 + 45 项断言（纯标准库，系统 python3 可跑）
│   ├── trial_requests.sh           # 可照抄的 curl 试跑请求 + jq 断言（22 项）
│   ├── qa_trial.py                # 质检覆盖试跑 + 30 项断言（复用样卷 / 换规则补测）
│   ├── qa_trial_requests.sh        # 质检覆盖 curl 试跑请求 + jq 断言（22 项）
│   ├── selftest.py                # 临时库 + TestClient 交付自测（63 项）
│   └── run_dev.sh                 # 本地 uvicorn 启动脚本
└── tests/
    ├── test_flow.py               # pytest 端到端套件（12 用例）
    └── test_qa.py                 # pytest 质检覆盖套件（15 用例）
```

## 3. 数据与规则模型

- **questions**：题目 id、标题、顺序、题型、选项 JSON（`value/label`）。
- **skip_rules**：`target_question_id` 唯一（保证每题只看一道前题），`predecessor_question_id`、`trigger_option`。
- **households**：匿名户（`HH-001…HH-010`，只有编号与匿名标签，无个人信息）。
- **answers**：一户一题唯一当前答案；`source ∈ {import, qc_correction, backfill}`；每次真实变更 `version+1`、刷新 `updated_at`。
- **answer_audit**：所有答案变更的旧值/新值/来源/操作人/原因/版本/时间。
- **list_batches**：一次按题领单的批次（题、调查员、时间、条数）。
- **followup_tickets**：回填凭据。`credential = bf_ + secrets.token_urlsafe(24)`；`path_snapshot_json` 记录领单时路径上每个前题的 `{question_id, value, version, updated_at}`；`path_fingerprint` 为 `qid=value@version` 串联后的 SHA256 前 32 位；状态 `open/filled/rejected`。

**该答判定（递归）**：

```python
def is_due(qid, answers, rules):
    edge = rules.get(qid)
    if edge is None:          # 无条件题恒该答
        return True
    return is_due(edge.predecessor, answers, rules) \
        and answers.get(edge.predecessor) == edge.trigger_option
```

样例规则链（触发条件）：

```
Q01 供暖方式 ──central──▶ Q02 计费方式 ──meter──▶ Q03 热量表状态 ──faulty──▶ Q04 故障报修
Q01 ──gas──▶ Q05 燃气设备 ──wall_hung──▶ Q06 安检维护
Q01 ──electric──▶ Q07 电暖设备 ──heater──▶ Q08 使用时长
Q10 人数 / Q11 保温改造 / Q12 费用区间：无条件题（其中 Q11 被安排了漏答户）
```

样例漏答分布（也是试跑剧本）：

| 题 | 该答且未答的户 | 设计用途 |
| --- | --- | --- |
| Q04 | HH-002、HH-010 | 主场景：路径最长（3 个前题）；HH-010 用于路径变更拒填，HH-002 用于无关题改动后成功回填 |
| Q06 | HH-006 | 燃气链领单+回填 |
| Q08 | HH-008 | 非法选项 422 → 合法回填 |
| Q11 | HH-009 | 无条件题（空路径快照）领单+回填 |

其余户/题构成“已答但路径不命中”的反例（如 HH-004 的 Q03=normal，Q04 不该答；HH-007 的 Q05=stove，Q06 不该答）。

**回填校验顺序**：凭据存在（404 `CREDENTIAL_INVALID`）→ 答案选项合法（422 `OPTION_INVALID`，不核销凭据）→ 目标题无现有答案且凭据未核销（否则 409 `ALREADY_FILLED`）→ 路径前题快照版本/值全部一致（否则 409 `PATH_CHANGED`，明细列出每个被改前题的快照/当前版本与值）→ 写入答案（`source=backfill`）、写审计、凭据置 `filled`。

> 变更判定以**版本号**为准：质检提交与原值相同的更正视为 no-op（`changed=false`，版本不增）；任何真实更正都使版本 +1，即使改回原值也属于“领单后改过”，旧凭据仍失效——符合题面“改过即退回”。

## 4. 跳题规则质检覆盖（v1.1.0 新增：换规则后哪些分支还要重测）

**覆盖模型**：每道条件题 T（规则 target）对其前题 P 的**每个选项 o** 构成一条待覆盖分支——
『P 出现且答 o 时，T 应出现（o 命中触发项）或应跳过（o 未命中）』。
种子规则共 28 条分支（Q02←Q01 五条、Q03←Q02 四条、Q04←Q03 三条、Q05/Q07←Q01 各五条、Q06←Q05 三条、Q08←Q07 三条）。

**样卷核对**（`POST /api/qa/evaluate`，每份样卷 = 编号 + 答案 + 实测出现的题号）：

1. 先按现行规则由答案递推『该答集』（沿整条跳题路径，含链式规则；前题该答未答时，后续题记『无法判定』，不重复记错）；
2. 逐项核对并**收集全部原因**（不是遇错即停）：

| 原因码 | 含义 | 题面措辞 |
| --- | --- | --- |
| `MISSING_ANSWER` | 该答的题没有答案 | 漏答 |
| `EXTRA_ANSWER` | 不该出现的题却有答案 | 多答 |
| `OPTION_INVALID` / `UNKNOWN_QUESTION` | 答案值不在选项内 / 题号不在现行问卷 | 答案无效 |
| `OBSERVED_MISMATCH` | 实测出现题号 ≠ 按规则应出现题号（明细列出多出现/未出现的题） | 实测题号与规则不符 |
| `OBSERVED_DUPLICATE` / `SAMPLE_ID_DUPLICATE` | 实测题号重复 / 批内编号重复 | 数据质量（附加） |

任一命中 → 响应列出样卷编号与全部原因，**整份不计入覆盖**；通过核对的样卷按『前题出现且实际答案』覆盖对应分支（一份样卷可同时覆盖共用同一前题的多条分支）。

**最少新卷**（`POST /api/qa/plan`）：沿用通过核对的样卷，对剩余未覆盖分支生成新卷，每份给出**所有应答题的答案**和**预期出现的题号**（`answers` + `expected_questions`），并标明覆盖哪些分支。

- 算法（精确最少，不枚举整卷答法）：把未覆盖分支映射到**选项树**——节点 = (题, 选项)，父节点 = 使该题出现的触发选择。每个规则连通分量内递归：子题各选项的需求**取和**（一份卷只能给子题一个答案）、兄弟子题的需求**取 max**（一份卷同时回答多道子题）、节点自身被任一卷免费覆盖——该递归给出分量内最少卷数（下界与构造相同，可证精确最小）；各分量题目互不相交，全局最少卷数 = 各分量的**最大值**（按位循环合并）。
- 复杂度：分支数 ≤ Σ|选项| ≤ 40×K，整卷答法组合是 ∏|选项|（指数级）；本算法只在选项树上做线性递归与合并，**不枚举整卷所有答法**。
- 题面约束：超过 40 题 → `422 QA_LIMIT_EXCEEDED`；题目不是有选项的单选题 → `422 QA_UNSUPPORTED_QUESTION`。

**换规则后补测**：规则经 `/api/admin/import/rules` 整体替换后，把同一批样卷重新 POST 给 `/api/qa/plan` 即可——仍通过核对的样卷自动复用，失效样卷列出编号与新原因（如触发项变更导致的『多答』），返回的新卷即补测清单。

## 5. API 一览

交互文档：服务启动后访问 `http://localhost:8000/docs`（OpenAPI）。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 + 全局统计 |
| GET | `/api/questions` | 题目（含选项与规则摘要） |
| GET | `/api/skip-rules` | 全部跳题规则（含触发选项中文标签） |
| POST | `/api/admin/import/rules` | 导入题目 + 一套规则（规则整表替换，带完整性校验） |
| POST | `/api/admin/import/responses` | 导入匿名户 + 答卷（同值幂等，异值留审计） |
| POST | `/api/admin/import/bundle` | 一次性导入 `{questions, rules, households, answers}` |
| POST | `/api/admin/reset-demo` | 删表重建并装入样例（试跑重复执行；`ALLOW_RESET=0` 时关闭） |
| GET | `/api/followups/{qid}/pending` | 实时名单：该答未答户 + 跳题路径（不发凭据） |
| POST | `/api/followups/claim` | 按题领单：`{question_id, investigator?}` → 批次 + 每户凭据/快照 |
| GET | `/api/followups/tickets/{credential}` | 查凭据状态与快照 |
| POST | `/api/qc/correct` | 质检更正：`{household_id, question_id, value, operator?, reason?}` |
| POST | `/api/backfill` | 凭据回填：`{credential, value, investigator?}` |
| GET | `/api/households/{hid}/answers` | 某户当前全部答案 |
| GET | `/api/audit?household_id=&question_id=` | 变更审计 |
| GET | `/api/stats` | 题/规则/户/答案/凭据状态/审计计数 |
| GET | `/api/debug/due/{qid}/{hid}` | 某户某题的逐跳判定明细（排查用） |
| GET | `/api/qa/branches` | 读取现行题目和规则，列出全部待覆盖分支（每道条件题 × 前题各选项） |
| POST | `/api/qa/evaluate` | 核对试填样卷：`{samples:[{sample_id, answers, observed}]}` → 无效样卷编号+原因、各分支覆盖情况 |
| POST | `/api/qa/plan` | 同上，并沿用有效样卷生成补齐覆盖的最少新卷（每份含全部应答题答案与预期出现题号） |

关键请求/响应示例：

```bash
# 领单（Q04）
curl -s -X POST http://localhost:8000/api/followups/claim \
  -H 'Content-Type: application/json' \
  -d '{"question_id":"Q04","investigator":"王调查员"}'
# → {"ok":true,"batch_id":"B-...","item_count":2,"items":[
#   {"household_id":"HH-002","credential":"bf_...","path_snapshot":[
#      {"question_id":"Q03","value":"faulty","version":1}, ...]}, ...]}

# 质检更正路径前题
curl -s -X POST http://localhost:8000/api/qc/correct \
  -H 'Content-Type: application/json' \
  -d '{"household_id":"HH-010","question_id":"Q03","value":"normal","operator":"质检-李"}'

# 旧凭据回填 → 409 PATH_CHANGED
curl -s -X POST http://localhost:8000/api/backfill \
  -H 'Content-Type: application/json' \
  -d '{"credential":"bf_...","value":"reported"}'
# → {"ok":false,"error":{"code":"PATH_CHANGED",
#     "details":{"changed_predecessors":[{"question_id":"Q03",
#        "snapshot_value":"faulty","snapshot_version":1,
#        "current_value":"normal","current_version":2}]}}}

# 质检覆盖：读取现行题目和规则，列出待覆盖分支
curl -s http://localhost:8000/api/qa/branches
# → {"ok":true,"questionnaire":{"questions":11,"rules":7,"branch_count":28,...},
#    "branches":[{"branch_id":"Q01=central->Q02","expected_behavior":"appear",...}, ...]}

# 核对试填样卷（漏答/多答/答案无效/实测题号不符 → 整份不计入覆盖）
curl -s -X POST http://localhost:8000/api/qa/evaluate \
  -H 'Content-Type: application/json' \
  -d '{"samples":[{"sample_id":"S-105",
       "answers":{"Q01":"central","Q02":"meter","Q03":"faulty","Q10":"s2","Q11":"yes","Q12":"lt1000"},
       "observed":["Q01","Q02","Q03","Q10","Q11","Q12"]}]}'
# → {"ok":true,"samples":{"total":1,"valid":0,"invalid":1},
#    "invalid_samples":[{"sample_id":"S-105","reasons":[
#      {"code":"MISSING_ANSWER","details":{"missing_questions":["Q04"]}},
#      {"code":"OBSERVED_MISMATCH","details":{"missing_in_observed":["Q04"],...}}]}], ...}

# 沿用有效样卷，生成补齐覆盖的最少新卷
curl -s -X POST http://localhost:8000/api/qa/plan \
  -H 'Content-Type: application/json' \
  -d @qa_samples_payload.json
# → {"ok":true,...,"new_sheets":[{"sheet_id":"NEW-01",
#     "answers":{"Q01":"central","Q02":"meter","Q03":"normal","Q10":"s1","Q11":"yes","Q12":"lt1000"},
#     "expected_questions":["Q01","Q02","Q03","Q10","Q11","Q12"],
#     "covers_branches":["Q03=normal->Q04"]}, ...],
#    "plan":{"new_sheet_count":10,"remaining_uncovered_after_plan":[], ...}}
```

## 6. 启动方式

### 方式 A：Docker Compose（交付主推）

```bash
docker compose up --build          # 首次构建并启动；首启自动导入样例数据
docker compose ps                  # 健康检查通过后访问
curl http://localhost:8000/health  # {"status":"ok", ...}

# 另开终端跑试跑请求（二选一或都跑）
python3 scripts/trial.py                     # 补访流程：纯标准库断言版（默认会先 reset 演示库）
bash   scripts/trial_requests.sh             # 补访流程：curl + jq 清单版

# 跳题规则质检覆盖（复用样卷 / 换规则后补测）
python3 scripts/qa_trial.py                  # 纯标准库断言版
bash   scripts/qa_trial_requests.sh          # curl + jq 清单版
```

- 端口：`8000:8000`；SQLite 文件在命名卷 `heating-data` 的 `/data/heating.db`，`docker compose down` 不删卷；加 `-v` 才清空。
- 环境变量：`HEATING_DB_PATH=/data/heating.db`、`AUTO_SEED=1`、`ALLOW_RESET=1`（试跑脚本需要重置接口；生产可置 `ALLOW_RESET=0`）。
- 镜像内自带健康检查（标准库探测 `/health`，不依赖 curl）。
- 若宿主机没有 jq，curl 脚本会提示改用 `trial.py`。

### 方式 B：本地 Python（无 Docker 时）

```bash
# 任选其一准备依赖
python3 -m pip install -r requirements.txt        # 系统 Python（需 pip）
# 或本机已验证的 uv：
uv venv .venv && uv pip install --python .venv/bin/python -r requirements.txt

bash scripts/run_dev.sh                            # 默认 0.0.0.0:8000，自动播种
python3 scripts/trial.py
python3 scripts/qa_trial.py                        # 质检覆盖试跑
# 交付自测（临时库 + TestClient，不碰开发库）
python3 scripts/selftest.py
.venv/bin/python -m pytest tests/ -q
```

`trial.py` / `qa_trial.py` 常用参数：`--base http://localhost:8000`、`--no-reset`（保留当前库状态）；`trial.py` 另有 `--skip-import`；也可用环境变量 `API_BASE`。

## 7. 试跑剧本与预期（脚本已自动化断言）

1. `GET /health`；`POST /api/admin/reset-demo` 回到 11 题/7 规则/10 户/53 答案的标准状态；`POST /api/admin/import/bundle` 再导一次（同值 → 53 条 unchanged，验证导入幂等）。
2. `GET /api/followups/Q04/pending` → 恰为 `HH-002、HH-010`，路径 `[Q03,Q02,Q01]`。
3. `POST /claim Q04`（王调查员）→ 2 枚 `bf_` 凭据，快照三前题版本均为 1。
4. Q06/Q08/Q11 名单分别只有 `HH-006/HH-008/HH-009`；Q02 无漏答。
5. 质检把 `HH-010/Q03` 由 `faulty` 更正为 `normal`（版本 1→2）；影响分析显示 Q04 由该答变不该答；Q04 实时名单收缩为仅 `HH-002`。
6. 用 HH-010 旧凭据回填 `reported` → **409 PATH_CHANGED**，明细定位 Q03 v1→v2；HH-010/Q04 仍空。
7. 质检把 `HH-002/Q10`（路径外人数题）`s2→s3`，影响题列表为空；用 HH-002 原凭据回填 Q04=`pending` → **200**，答案来源 `backfill`、凭据 `filled`。
8. 同一凭据再回填 → **409 ALREADY_FILLED**，且成功凭据状态不被覆盖。
9. 重新领 Q04 → 0 户；Q06 回填 `done` 成功；Q08 先提交非法值 → **422 OPTION_INVALID** 且凭据仍 `open`，再提交 `gt8` 成功；Q11（无条件）凭据空路径快照，回填 `yes` 成功。
10. 伪造凭据 → **404 CREDENTIAL_INVALID**；审计接口可查到 Q03 质检事件与 Q04 回填事件；`/api/stats` 核对凭据状态 `filled=4, rejected=1`。

**跳题规则质检覆盖剧本（`scripts/qa_trial.py`，30 项断言）：**

1. `GET /api/qa/branches` → 28 条待覆盖分支（每道条件题 × 前题各选项，标明应出现/应跳过）。
2. `POST /api/qa/evaluate` 提交 `app/data/qa_samples.json` 的 9 份样卷 → S-101~S-104 通过核对；S-105 漏答、S-106 多答、S-107 答案无效、S-108 实测题号不符、S-109 未知题号，均列出编号与原因、整份不计入覆盖；有效样卷覆盖 14/28 条分支。
3. `POST /api/qa/plan` → 沿用 4 份有效样卷，生成 **10 份最少新卷**（每份含全部应答题答案与预期出现题号）。
4. 把『4 份复用样卷 + 10 份新卷』重新提交 evaluate → 全部通过、覆盖 **28/28**（复用样卷演示）。
5. 换跳题规则：`POST /api/admin/import/rules` 整体替换为 8 条（Q06 触发项 `wall_hung→stove`、Q08 触发项 `heater→ac`、新增 `Q12←Q11(yes)`）→ 分支变 31 条。
6. 原 9 份样卷重新核对 → 仅 S-101 仍有效（S-102 因新规则 `Q12←Q11` 变多答、S-103/S-104 因触发项变更变多答），覆盖跌至 6/31。
7. 再次 plan → **13 份新卷**；『S-101 + 13 份新卷』重新核对 → **31/31** 全覆盖（换规则后补测完成）。

## 8. 实测结果（本环境 2026-12-03 实跑）

| 验证手段 | 命令 | 结果 |
| --- | --- | --- |
| 语法编译 | `python -m compileall app scripts` | OK |
| 交付自测（临时 SQLite + TestClient + 领域断言） | `.venv/bin/python scripts/selftest.py` | **PASS=63 / FAIL=0，退出码 0**（含 G 组 21 项质检覆盖断言） |
| pytest 套件 | `.venv/bin/python -m pytest tests/ -q` | **27 passed**（test_flow 12 + test_qa 15） |
| 真实 HTTP 端到端（uvicorn + 锁定依赖） | `.venv/bin/python scripts/trial.py` | **45 项断言全过，退出码 0**；终态统计 `answers=57`（import 51 / qc 2 / backfill 4），`tickets filled=4 rejected=1`，审计 59 条 |
| 质检覆盖端到端（uvicorn，系统 Python 标准库） | `python3 scripts/qa_trial.py` | **30 项断言全过，退出码 0**：9 样卷 → 4 有效 + 10 新卷 → 28/28；换规则 → 1 有效 + 13 新卷 → 31/31 |
| 系统 Python 标准库跑试跑 | `/usr/bin/python3 scripts/trial.py` | **45/45 通过**（无需第三方包） |
| curl+jq 试跑清单 | `bash scripts/trial_requests.sh` | **PASS=22 / FAIL=0，退出码 0** |
| curl+jq 质检覆盖清单 | `bash scripts/qa_trial_requests.sh` | **PASS=22 / FAIL=0，退出码 0** |
| OpenAPI / 文档 | `GET /openapi.json`、`/docs` | 20 个路径全部注册（含 3 个 `/api/qa/*`），`/docs` 200；`/api/debug/due/Q04/HH-002` 逐跳判定正确 |
| Compose/Dockerfile 静态校验 | PyYAML 解析 `docker-compose.yml` | YAML 合法，服务/端口/卷/健康检查齐备；Dockerfile 指令完整（`app/qa.py` 与 `app/data/qa_samples.json` 随 `COPY app` 进镜像，无需改动） |

> 关键拒绝路径均拿到真实 HTTP 响应并被脚本断言：`PATH_CHANGED`（含被改前题版本明细）、`ALREADY_FILLED`、`OPTION_INVALID`、`CREDENTIAL_INVALID`、导入侧 `QUESTION_NOT_FOUND / TRIGGER_OPTION_INVALID / RULE_ORDER_INVALID / RULE_SELF_REFERENCE`；质检覆盖侧 `MISSING_ANSWER / EXTRA_ANSWER / OPTION_INVALID / UNKNOWN_QUESTION / OBSERVED_MISMATCH / OBSERVED_DUPLICATE / SAMPLE_ID_DUPLICATE` 与约束侧 `QA_LIMIT_EXCEEDED / QA_UNSUPPORTED_QUESTION`。

## 9. 交付前改动核对

- 仓库基线为初始归档提交（`716e9b9`），工作区新增全部为本项目文件；`.gitignore` 已排除 `.venv/`、`data/`、`*.db*`、`__pycache__/`，`git status` 中不含依赖与运行库。
- 本次新增：`app/qa.py`（质检覆盖核心逻辑）、`app/data/qa_samples.json`（演示样卷）、`scripts/qa_trial.py` / `scripts/qa_trial_requests.sh`（试跑）、`tests/test_qa.py`（15 用例）；改动：`app/main.py`（3 个 `/api/qa/*` 路由）、`app/schemas.py`（样卷请求模型）、`app/config.py`（版本 1.1.0）、`scripts/selftest.py`（G 组断言）、`README.md`。
- 依赖版本在本机虚拟环境实装并验证：`fastapi 0.165.0`、`uvicorn 0.55.0`、`sqlalchemy 2.1.9`、`pydantic 2.14.4`、`httpx 0.29.0`（与 `requirements.txt` 锁定一致；`requirements-dev.txt` 另锁 `pytest 8.4.2`）。**质检覆盖未引入任何新第三方依赖**（仅标准库 + 既有 SQLAlchemy）。
- 试跑后本地 uvicorn 日志无 error/traceback，启动时自动播种日志正常。

## 10. 未完成项 / 限制（如实说明）

1. **Docker Compose 未在本沙箱实际执行**：该环境没有 `docker`/`docker compose` CLI，也没有 `/var/run/docker.sock`（且无 sudo）。已完成 Compose/YAML 与 Dockerfile 的静态核对，并用同一套锁定依赖在本地 uvicorn 上完成全部 HTTP 实测；在有 Docker 的机器上按第 6 节 A 即可拉起。镜像构建需访问 PyPI 拉取依赖。
2. **无登录与角色权限**：调查员/质检员目前只是请求里的署名标签，凭据为不透明随机串但明文存库（演示尺度）。生产化需加认证、角色（调查员/质检/管理员）、凭据哈希存储、HTTPS 与操作鉴权。
3. **无前端页面**：交付物为 API + Swagger 文档 + 可执行试跑脚本；领单/回填的可视化界面未做（题面要求的是 FastAPI 导入与流程能力）。
4. **导入格式仅 JSON API**：未提供 Excel/CSV 导入与批量导出；`app/data` 的 JSON 既是样例也是导入载荷模板（`_comment` 注解行会被装载/试跑脚本过滤）。
5. **单机 SQLite、未做并发压测**：已开 WAL 与 `busy_timeout`，适合调查批次规模；多进程/多实例部署应换 PostgreSQL。
6. **重置接口为试跑便利项**：`/api/admin/reset-demo` 可删库重建，默认在镜像中开放（`ALLOW_RESET=1`）；正式部署请设 `ALLOW_RESET=0` 或移除该路由。
7. **质检覆盖为无状态计算**：`/api/qa/*` 不写库，样卷核对结果与补测计划不落库、不留审计；多轮试填的批次管理（哪轮交了哪些样卷）需调用方自行保存。『最少新卷』在选项树模型下为精确最小，但只保证分支覆盖最少，不优化新卷之间的答案多样性（未约束题一律取首个选项）。
8. 未添加 GitHub Actions / CI 工作流；自测命令已齐备，可直接接入 CI（`selftest.py` 与 `pytest` 均为零外部服务依赖）。
