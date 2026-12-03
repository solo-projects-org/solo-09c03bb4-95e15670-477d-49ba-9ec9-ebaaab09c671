"""跳题规则质检覆盖：试填样卷核对、分支覆盖统计、最少补测新卷生成。

业务背景：供暖问卷的跳题规则变更后，质检员需要知道哪些『条件题分支』
还没有被试填样卷覆盖；本模块读取现行题目与规则，核对试填样卷，并沿用
通过核对的样卷生成补齐覆盖所需的最少新卷。

覆盖模型
--------
- 每道条件题 T（规则 target）对其前题 P 的每个选项 o 构成一条待覆盖分支：
  『P 出现且答 o 时，T 应出现（o 命中触发项）或应跳过（o 未命中）』。
- 样卷 = {编号, 答案, 实测出现题号}。沿整条跳题路径核对：
  漏答 / 多答 / 答案无效 / 实测题号与规则不符 —— 任一命中，整份不计入覆盖。
- 补测新卷（精确最少，多项式算法，不枚举整卷答法）：
  把未覆盖分支映射到『选项树』——节点 = (题, 选项)，父节点 = 使该题出现的
  触发选择。一份样卷在选项树上对应『每个出现的题各选一个选项』的闭包。
  每个规则连通分量内，用递归 g(v) 求覆盖子树全部未覆盖分支所需的最少
  选择数（对子节点各选项的需求取和、对兄弟子题的需求取 max，可证精确最小）；
  各分量之间按最大 sheet 数对齐合并（分量间题目不相交，可自由组合）。
  全局最少新卷数 = 各分量最少 sheet 数的最大值。

复杂度：分支数 ≤ Σ|选项| ≤ 40×K（K = 单题最大选项数），整卷答法组合是
∏|选项|（指数级），本算法只在选项树上做线性递归与按位合并，不枚举整卷答法。
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from app import models
from app.domain import ApiError, RuleEdge, question_options, rules_map

# 题面约束：仅限 40 道有选项的单选题；单次请求样卷数也设上限，防止滥用。
MAX_QUESTIONS = 40
MAX_SAMPLES_PER_REQUEST = 1000


# --------------------------------------------------------------------------- #
# 数据结构
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class QAQuestion:
    id: str
    title: str
    order_index: int
    options: tuple[str, ...]


@dataclass(frozen=True)
class Branch:
    """一条待覆盖分支：前题答 option 时，目标题应出现（appear）或应跳过（skip）。"""

    target: str
    predecessor: str
    trigger: str
    option: str
    expected: str  # "appear" | "skip"

    @property
    def id(self) -> str:
        return f"{self.predecessor}={self.option}->{self.target}"


class Questionnaire:
    """现行题目 + 跳题规则的快照（QA 计算的无状态输入）。"""

    def __init__(self, questions: list[QAQuestion], rules: dict[str, RuleEdge]):
        self.questions = questions  # order_index 升序
        self.qmap = {q.id: q for q in questions}
        self.rules = rules  # target -> RuleEdge
        self.options = {q.id: q.options for q in questions}
        # 每个前题的出边：predecessor -> [以它为前题的规则]
        self.out_edges: dict[str, list[RuleEdge]] = defaultdict(list)
        for edge in rules.values():
            self.out_edges[edge.predecessor].append(edge)


# --------------------------------------------------------------------------- #
# 读取现行题目与规则（含题面约束校验）
# --------------------------------------------------------------------------- #
def load_questionnaire(db: Session) -> Questionnaire:
    rows = (
        db.query(models.Question)
        .order_by(models.Question.order_index.asc(), models.Question.id.asc())
        .all()
    )
    if not rows:
        raise ApiError(
            409,
            "QA_NO_QUESTIONNAIRE",
            "尚未导入题目与跳题规则，请先调用 /api/admin/import/rules 或 /api/admin/import/bundle",
        )
    if len(rows) > MAX_QUESTIONS:
        raise ApiError(
            422,
            "QA_LIMIT_EXCEEDED",
            f"现行问卷共 {len(rows)} 题，超过质检覆盖上限 {MAX_QUESTIONS} 题；"
            "请拆分问卷后再做分支覆盖核对",
            details={"questions": len(rows), "max_questions": MAX_QUESTIONS},
        )
    questions: list[QAQuestion] = []
    for q in rows:
        opts = tuple(str(o.get("value")) for o in question_options(q))
        if q.qtype != "single_choice" or not opts:
            raise ApiError(
                422,
                "QA_UNSUPPORTED_QUESTION",
                f"题目 {q.id}（{q.title}）不是『有选项的单选题』"
                f"（qtype={q.qtype}，选项数={len(opts)}），质检覆盖仅支持有选项的单选题",
                details={"question_id": q.id, "qtype": q.qtype, "option_count": len(opts)},
            )
        questions.append(QAQuestion(q.id, q.title, q.order_index, opts))

    rules = rules_map(db)
    # 双保险：规则引用的题目/触发项必须与现行题目一致（导入接口已校验，此处防脏数据）
    for edge in rules.values():
        if edge.target not in {q.id for q in questions} or edge.predecessor not in {q.id for q in questions}:
            raise ApiError(
                409,
                "QA_RULE_STALE",
                f"规则 {edge.target}<-{edge.predecessor} 引用了不存在的题目，请重新导入规则",
            )
        if edge.trigger_option not in (qn_opts := dict((q.id, q.options) for q in questions))[edge.predecessor]:
            raise ApiError(
                409,
                "QA_RULE_STALE",
                f"规则 {edge.target} 的触发选项 '{edge.trigger_option}' 不在前题 "
                f"{edge.predecessor} 的现行选项 {sorted(qn_opts)} 中，请重新导入规则",
            )
    return Questionnaire(questions, rules)


# --------------------------------------------------------------------------- #
# 待覆盖分支
# --------------------------------------------------------------------------- #
def compute_branches(qn: Questionnaire) -> list[Branch]:
    """每道条件题 × 其前题的每个选项 = 一条待覆盖分支（按题序、选项序输出）。"""
    branches: list[Branch] = []
    for q in qn.questions:
        edge = qn.rules.get(q.id)
        if edge is None:
            continue
        for opt in qn.options[edge.predecessor]:
            branches.append(
                Branch(
                    target=q.id,
                    predecessor=edge.predecessor,
                    trigger=edge.trigger_option,
                    option=opt,
                    expected="appear" if opt == edge.trigger_option else "skip",
                )
            )
    return branches


def branch_dict(b: Branch, covered_by: list[str] | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "branch_id": b.id,
        "target_question_id": b.target,
        "predecessor_question_id": b.predecessor,
        "option": b.option,
        "trigger_option": b.trigger,
        "expected_behavior": b.expected,
        "meaning": (
            f"前题 {b.predecessor} 出现且答「{b.option}」时，"
            f"条件题 {b.target} 应{'出现' if b.expected == 'appear' else '跳过'}"
        ),
    }
    if covered_by is not None:
        data["covered"] = bool(covered_by)
        data["covered_by"] = covered_by
    return data


# --------------------------------------------------------------------------- #
# 沿整条跳题路径核对样卷
# --------------------------------------------------------------------------- #
def analyze_answers(answers: dict[str, str], qn: Questionnaire) -> tuple[set[str], set[str]]:
    """按现行规则由答案推出 (确定该答题集, 无法判定题集)。

    无法判定：跳题链上某前题该答却未答，导致其后续题是否该出现无从核对
    （此时样卷已因漏答被判无效，后续题不再重复记漏答/多答）。
    """
    due: set[str] = set()
    undetermined: set[str] = set()
    for q in qn.questions:
        edge = qn.rules.get(q.id)
        if edge is None:
            due.add(q.id)
            continue
        pred = edge.predecessor
        if pred in undetermined:
            undetermined.add(q.id)
        elif pred not in due:
            pass  # 前题确定不该答 -> 本题确定不该答
        elif pred not in answers:
            undetermined.add(q.id)  # 前题该答未答 -> 本题无法判定
        elif answers[pred] == edge.trigger_option:
            due.add(q.id)
    return due, undetermined


def validate_sample(sample: Any, qn: Questionnaire) -> list[dict[str, Any]]:
    """核对一份样卷，返回全部问题原因（空列表 = 通过核对）。"""
    reasons: list[dict[str, Any]] = []
    answers: dict[str, str] = {str(k): str(v) for k, v in sample.answers.items()}
    observed: list[str] = [str(x) for x in sample.observed]
    known = set(qn.qmap)
    order_of = {q.id: i for i, q in enumerate(qn.questions)}

    def ordered(qids: Any) -> list[str]:
        return sorted(qids, key=lambda x: order_of.get(x, 1 << 30))

    # 1) 答案/实测引用了现行问卷之外的题号（答案无效类）
    unknown_answers = sorted(set(answers) - known)
    unknown_observed = sorted(set(observed) - known)
    if unknown_answers or unknown_observed:
        reasons.append(
            {
                "code": "UNKNOWN_QUESTION",
                "message": "样卷引用了现行问卷之外的题号（答案无效）",
                "details": {
                    "unknown_in_answers": unknown_answers,
                    "unknown_in_observed": unknown_observed,
                },
            }
        )

    # 2) 答案值不在题目选项内（答案无效类）
    invalid_options = [
        {"question_id": qid, "value": v, "allowed": list(qn.options[qid])}
        for qid, v in answers.items()
        if qid in qn.options and v not in qn.options[qid]
    ]
    if invalid_options:
        reasons.append(
            {
                "code": "OPTION_INVALID",
                "message": "存在不在题目选项内的答案（答案无效）",
                "details": {"invalid_answers": invalid_options},
            }
        )

    # 3) 漏答：沿路径该答的题没有答案
    due, undetermined = analyze_answers(answers, qn)
    missing = ordered(q for q in due if q not in answers)
    if missing:
        reasons.append(
            {
                "code": "MISSING_ANSWER",
                "message": "按跳题路径该答的题未作答（漏答）",
                "details": {"missing_questions": missing},
            }
        )

    # 4) 多答：按规则不该出现的题却有答案
    extra = ordered(q for q in answers if q in known and q not in due and q not in undetermined)
    if extra:
        reasons.append(
            {
                "code": "EXTRA_ANSWER",
                "message": "按跳题规则不该出现的题却有答案（多答）",
                "details": {"extra_questions": extra},
            }
        )

    # 5) 实测题号与规则不符：实测出现集合必须等于按答案推出的该出现集合
    dup = sorted(q for q, c in Counter(observed).items() if c > 1)
    if dup:
        reasons.append(
            {
                "code": "OBSERVED_DUPLICATE",
                "message": "实测出现题号存在重复",
                "details": {"duplicated_questions": dup},
            }
        )
    obs_set = set(observed) & known
    not_shown = ordered(due - obs_set)
    unexpected = ordered(obs_set - due - undetermined)
    if not_shown or unexpected:
        reasons.append(
            {
                "code": "OBSERVED_MISMATCH",
                "message": "实测出现的题号与按规则应出现的题号不一致",
                "details": {
                    "expected_questions": ordered(due),
                    "missing_in_observed": not_shown,
                    "unexpected_observed": unexpected,
                    "undetermined_questions": ordered(undetermined),
                },
            }
        )
    return reasons


# --------------------------------------------------------------------------- #
# 覆盖统计
# --------------------------------------------------------------------------- #
def evaluate(db: Session, samples: list[Any]) -> dict[str, Any]:
    """核对样卷并统计分支覆盖：无效样卷列出编号与原因，整份不计入覆盖。"""
    qn = load_questionnaire(db)
    branches = compute_branches(qn)
    covered_by: dict[str, list[str]] = {b.id: [] for b in branches}

    invalid_samples: list[dict[str, Any]] = []
    valid_ids: list[str] = []
    seen_ids: set[str] = set()
    for s in samples:
        reasons = validate_sample(s, qn)
        if s.sample_id in seen_ids:
            reasons.append(
                {
                    "code": "SAMPLE_ID_DUPLICATE",
                    "message": f"样卷编号 {s.sample_id} 在本次请求中重复",
                    "details": {"sample_id": s.sample_id},
                }
            )
        seen_ids.add(s.sample_id)
        if reasons:
            invalid_samples.append({"sample_id": s.sample_id, "reasons": reasons})
            continue
        valid_ids.append(s.sample_id)
        answers = {str(k): str(v) for k, v in s.answers.items()}
        due, _ = analyze_answers(answers, qn)
        for b in branches:
            if b.predecessor in due and answers.get(b.predecessor) == b.option:
                covered_by[b.id].append(s.sample_id)

    covered = sum(1 for b in branches if covered_by[b.id])
    return {
        "questionnaire": _questionnaire_meta(qn, branches),
        "samples": {
            "total": len(samples),
            "valid": len(valid_ids),
            "invalid": len(invalid_samples),
        },
        "valid_sample_ids": valid_ids,
        "invalid_samples": invalid_samples,
        "coverage": {
            "total": len(branches),
            "covered": covered,
            "uncovered": len(branches) - covered,
            "uncovered_branch_ids": [b.id for b in branches if not covered_by[b.id]],
        },
        "branches": [branch_dict(b, covered_by[b.id]) for b in branches],
    }


def _questionnaire_meta(qn: Questionnaire, branches: list[Branch]) -> dict[str, Any]:
    return {
        "questions": len(qn.questions),
        "rules": len(qn.rules),
        "branch_count": len(branches),
        "max_questions": MAX_QUESTIONS,
        "question_type": "single_choice（有选项的单选题）",
    }


def branch_requirements(db: Session) -> dict[str, Any]:
    """GET /api/qa/branches：读取现行题目与规则，列出全部待覆盖分支。"""
    qn = load_questionnaire(db)
    branches = compute_branches(qn)
    return {
        "questionnaire": _questionnaire_meta(qn, branches),
        "branches": [branch_dict(b) for b in branches],
        "note": "每条分支 = 前题某选项出现时条件题应出现/应跳过；"
        "需用通过核对的试填样卷逐条覆盖，规则变更后应重新核对覆盖",
    }


# --------------------------------------------------------------------------- #
# 最少补测新卷生成（精确最小，不枚举整卷答法）
# --------------------------------------------------------------------------- #
def plan(db: Session, samples: list[Any]) -> dict[str, Any]:
    """沿用通过核对的样卷，生成补齐覆盖所需的最少新卷。"""
    qn = load_questionnaire(db)
    result = evaluate(db, samples)
    branches = compute_branches(qn)
    covered_ids = {b["branch_id"] for b in result["branches"] if b["covered"]}
    uncovered = [b for b in branches if b.id not in covered_ids]
    new_sheets = _minimal_new_sheets(qn, uncovered)
    result["new_sheets"] = new_sheets
    result["plan"] = {
        "reused_valid_samples": result["valid_sample_ids"],
        "uncovered_before_plan": len(uncovered),
        "new_sheet_count": len(new_sheets),
        "remaining_uncovered_after_plan": [] if new_sheets else result["coverage"]["uncovered_branch_ids"],
        "minimality": (
            "新卷数为精确最少：每个规则连通分量内，未覆盖分支在选项树上的"
            "最少选择覆盖数（子题各选项需求取和、兄弟子题取 max）给出下界，"
            "生成算法达到该下界；全局取各分量最大值。未枚举整卷答法组合。"
        ),
    }
    if new_sheets:
        covered_after = set()
        for sheet in new_sheets:
            covered_after.update(sheet["covers_branches"])
        result["plan"]["remaining_uncovered_after_plan"] = sorted(
            b.id for b in uncovered if b.id not in covered_after
        )
    return result


def _minimal_new_sheets(qn: Questionnaire, uncovered: list[Branch]) -> list[dict[str, Any]]:
    """把未覆盖分支转成选项树上的最少 sheet 集合，并补全为完整新卷。"""
    if not uncovered:
        return []
    # 同一 (前题, 选项) 可能对应多条分支（多道条件题共用一个前题）
    node_branches: dict[tuple[str, str], list[str]] = defaultdict(list)
    for b in uncovered:
        node_branches[(b.predecessor, b.option)].append(b.id)
    required = set(node_branches)

    comp_of, comp_root = _rule_components(qn)
    req_by_comp: dict[int, set[tuple[str, str]]] = defaultdict(set)
    for node in required:
        req_by_comp[comp_of[node[0]]].add(node)

    # 每个分量独立求最少 sheet 集合（偏序约束互不相交）
    comp_sheets: list[list[dict[str, str]]] = []
    for cid, req in req_by_comp.items():
        comp_sheets.append(_component_sheets(qn, comp_root[cid], req))

    # 分量间题目不相交：按最大 sheet 数对齐合并，循环复用较小分量的 sheet
    total = max(len(sheets) for sheets in comp_sheets)
    out: list[dict[str, Any]] = []
    for j in range(total):
        merged: dict[str, str] = {}
        for sheets in comp_sheets:
            merged.update(sheets[j % len(sheets)])
        answers, expected = _complete_sheet(qn, merged)
        covers = sorted(
            branch_id
            for (pred, opt), branch_ids in node_branches.items()
            if answers.get(pred) == opt
            for branch_id in branch_ids
        )
        out.append(
            {
                "sheet_id": f"NEW-{j + 1:02d}",
                "answers": answers,
                "expected_questions": expected,
                "covers_branches": covers,
            }
        )
    return out


def _rule_components(qn: Questionnaire) -> tuple[dict[str, int], dict[int, str]]:
    """规则森林的连通分量：qid -> 分量号，分量号 -> 根题（无入边规则的题）。"""
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        root = x
        while parent[root] != root:
            root = parent[root]
        while parent[x] != root:
            parent[x], x = root, parent[x]
        return root

    for edge in qn.rules.values():
        parent[find(edge.target)] = find(edge.predecessor)

    comp_of: dict[str, int] = {}
    comp_ids: dict[str, int] = {}
    for edge in qn.rules.values():
        for qid in (edge.target, edge.predecessor):
            root = find(qid)
            if root not in comp_ids:
                comp_ids[root] = len(comp_ids)
            comp_of[qid] = comp_ids[root]

    comp_root: dict[int, str] = {}
    for qid, cid in comp_of.items():
        if qid not in qn.rules:  # 无入边规则 -> 分量根（每分量恰一个，规则无环）
            comp_root[cid] = qid
    return comp_of, comp_root


def _component_sheets(
    qn: Questionnaire, root: str, required: set[tuple[str, str]]
) -> list[dict[str, str]]:
    """单个规则分量内，覆盖全部 required 节点的最少部分答案集合列表。

    选项树节点 = (题, 选项)；g(v) 递归：对子题各选项的需求取和（一份卷
    只能给子题一个答案），对兄弟子题的需求取 max（一份卷同时回答多道
    子题），v 自身被任一 sheet 免费覆盖。该递归给出精确最小值。
    """
    has_req_cache: dict[tuple[str, str], bool] = {}

    def has_req(qid: str, opt: str) -> bool:
        key = (qid, opt)
        if key in has_req_cache:
            return has_req_cache[key]
        if key in required:
            has_req_cache[key] = True
            return True
        for edge in qn.out_edges.get(qid, []):
            if edge.trigger_option == opt:  # 该选项会触发子题出现
                if any(has_req(edge.target, o2) for o2 in qn.options[edge.target]):
                    has_req_cache[key] = True
                    return True
        has_req_cache[key] = False
        return False

    def build(qid: str, opt: str) -> list[dict[str, str]]:
        """返回覆盖 (qid,opt) 子树内全部 required 的最少部分答案集列表。"""
        pools: list[list[dict[str, str]]] = []
        for edge in qn.out_edges.get(qid, []):
            if edge.trigger_option != opt:
                continue  # 该子题在此选项下不出现，其分支不在本子树
            pool: list[dict[str, str]] = []
            for o2 in qn.options[edge.target]:
                if has_req(edge.target, o2):
                    pool.extend(build(edge.target, o2))
            if pool:
                pools.append(pool)
        need = max([len(p) for p in pools] + ([1] if (qid, opt) in required else [0]))
        sheets: list[dict[str, str]] = []
        for j in range(need):
            assignment = {qid: opt}
            for pool in pools:
                assignment.update(pool[j % len(pool)])
            sheets.append(assignment)
        return sheets

    sheets: list[dict[str, str]] = []
    for opt in qn.options[root]:
        if has_req(root, opt):
            sheets.extend(build(root, opt))
    return sheets


def _complete_sheet(
    qn: Questionnaire, constraints: dict[str, str]
) -> tuple[dict[str, str], list[str]]:
    """把部分答案（分支约束）补全为完整新卷：该答题必答，未约束的取首个选项。

    返回 (全部应答题答案, 预期出现的题号)。约束来自选项树路径，保证每个
    被约束的题在补全后确实该答；按题序单趟推进，无需枚举整卷答法。
    """
    answers: dict[str, str] = {}
    expected: list[str] = []
    for q in qn.questions:
        edge = qn.rules.get(q.id)
        due = edge is None or answers.get(edge.predecessor) == edge.trigger_option
        if due:
            answers[q.id] = constraints.get(q.id, q.options[0])
            expected.append(q.id)
    return answers, expected
