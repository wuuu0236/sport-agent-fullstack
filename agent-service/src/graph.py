"""轻量三 Agent 协作图（LangGraph StateGraph，2026-12 收口版）。

架构定位——「工具归工具，Agent 归 Agent」：
  只保留 3 个视角与职责天然正交的真 Agent：
    1. Coach（主教练 · 谭成义人格）——原生并行 Tool Calling 调度 8 个强类型工具
       （跨期查跑步 / 周聚合与 ACWR / 力量趋势 / 康复红线表 / 联网检索 / 暂存写入 / 记忆）；
    2. Planner（周期编排专家 · Agent-as-Tool）——由 Coach 通过 `delegate_to_planner`
       无损委派，承接本轮全部实测数据与全量用户画像，专注输出结构化周报或周期计划；
    3. Reviewer（独立安全评审 · 跨模型 Critic）——由确定性代码条件边触发：
       仅在「调用了 Planner / 涉及伤痛或康复 / ACWR 过载(>1.3) / 开启深度模式」时介入，
       先跑 0ms `review_rules` 规则门控，再走 5 维清单评审（支持 `REVIEW_MODEL` 跨模型），
       不通过则最多重写 1 次；服务不可用时显式置 `review_unavailable`，绝不冒充通过。

  当 Planner 产出的是「训练计划」（非周报）且通过安全评审后，自动暂存到左侧「计划」模块
  （`plan_store.set_pending`），用户只需回复「替换当前计划」或「加入第二方案」即可落库。

图拓扑（5 节点）：

    START → coach ──(tool_calls)──→ tools ──(planner 已成稿)──→ review
              │                       └──(继续推理)──→ coach      │
              └──(直接成稿)──→ [条件门控] ──────────────→ review ─┼─(ISSUES)──→ rewrite → finish → END
                                  └──(低风险快路径)───────────────────────────→ finish → END
"""
import datetime
import logging
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from . import config, llm, memory, plan_store, review_rules, telemetry, tools as tool_mod
from .agents import get_agent
from .agents.coach_agent import CoachAgent
from .agents.planner_agent import PLAN, deliverable_of
from .sport_data import SportStore

log = logging.getLogger(__name__)

_MAX_PARALLEL_TOOLS = 3
_MAX_TOOL_ROUNDS = 4
_COACH_TIMEOUT = 30
_SENTINEL = "（模型本次未生成内容）"

_TOOL_PROTOCOL = (
    "\n\n【工具调用规范】\n"
    f"今天日期：{datetime.date.today().isoformat()}。\n"
    "1. 你拥有一套确定性工具箱：查真实训练数据、算 ACWR/周环比、查力量趋势、查康复红线、"
    "联网搜索、把新训练写入暂存区、读写长期记忆。\n"
    "2. 凡是涉及「用户自己的历史数据 / 进步 / 负荷 / 跨期对比」的问题，必须先调工具取真实数字，"
    "绝不编造；跨期对比可在同一轮并行调用两次 query_runs 传入不同起止日期。\n"
    "3. 凡是用户提到疼痛/不适/体态问题，务必先调用 lookup_rehab_protocol 核对康复动作与就医红线；"
    "若可能与近期跑量过载有关，可同时并行调 get_load_metrics 查 ACWR。"
    "作答顺序：先定位部位与可能诱因，再给居家康复动作并强调减量观察 2-3 天，务必给出就医红线并声明不替代医学诊断。\n"
    "4. 普通问答、动作讲解、简短建议由你直接以谭成义口吻回答，不必调用多余工具。\n"
    "5. 用户表达新训练目标或要求记住偏好/伤病史时，用 manage_memory(action='remember') 写入长期记忆；"
    "若同时要求调整或生成训练计划，先记录记忆再继续走计划流程，一轮办完两件事。\n"
    "6. 只有当用户明确要一份结构化长文档（训练周报 / 阶段复盘 / 多周周期计划 / 康复期排期）时，"
    "请先调工具收集真实数据或外部资料，再调用 delegate_to_planner 把完整事实无损交给编排专家成稿。\n"
    "7. 涉及记录新训练时，一律用 stage_workout_log 写入暂存区，提醒用户在下方卡片点确认后再入库。"
)

_DEEP_DIRECTIVE = (
    "\n\n【深度分析模式已开启】\n"
    "用户显式请求深度协作：请务必先调用相关数据/负荷/康复/搜索工具采集真实依据；"
    "若任务涉及制定计划、周报总结或综合调整，请调用 delegate_to_planner 输出结构化方案，"
    "随后将由独立安全评审核验。"
)


class CoachGraphState(TypedDict, total=False):
    task: str
    force_deep: bool
    single_agent_only: bool
    messages: list
    pending_calls: list
    tool_rounds: int
    tool_outputs: list
    draft: str
    author: str
    used_planner: bool
    safety_trigger: bool
    reviewed: bool
    review: str
    review_verdict: str
    review_issues: str
    review_unavailable: bool
    rewritten: bool
    plan_staged: bool
    output: str
    thread_id: str


# ---------------------------------------------------------------- 判定与工具函数

_VERDICT_PREFIX_RE = re.compile(r"^[\s>*#`\-_]+")


def _review_verdict(review: str) -> str:
    """评审结论三态："issues" / "pass" / "unavailable"。"""
    s = (review or "").strip()
    if review_rules.is_degraded(s):
        return "unavailable"
    head = _VERDICT_PREFIX_RE.sub("", s.splitlines()[0])
    return "issues" if head.upper().startswith("ISSUES") else "pass"


def _review_failed(review: str) -> bool:
    """只有明确写 ISSUES 才算不过；降级/异常走 review_unavailable 单独标注。"""
    return _review_verdict(review) == "issues"


def _deliverable(text: str) -> bool:
    """产出是否可直接交付（拦空 / 哨兵 / 降级文案）。"""
    return not review_rules.is_degraded(text)


def _annotate(output: str, issues: str) -> str:
    """把未被消化的评审意见附在最终产出末尾，让风险可见。"""
    if not issues:
        return output
    return (output or "") + "\n\n---\n⚠️ 评审提示（本轮未修复，请谨慎参考）：\n" + issues


def _extract_plan_goal(task: str) -> str:
    """从用户原话提炼简短计划标题，供 plan_store 待确认卡片展示。"""
    t = (task or "").strip()
    tags = [
        k for k in ("半马", "全马", "马拉松", "减脂", "增肌", "塑形", "体测",
                    "三分化", "五分化", "推拉腿", "上下肢", "全身训练", "康复", "恢复")
        if k in t
    ]
    if tags:
        return "".join(tags[:3]) + "计划"
    short = re.sub(r"^(?:请|帮我|给我|我要|我想|麻烦|能不能)+", "", t).strip(" ，。！？!?,")
    return (short[:16] if len(short) >= 2 else "训练计划")


def should_review(state: CoachGraphState) -> bool:
    """确定性代码门控：决定本轮是否必须经过独立 ReviewerAgent 复核。

    四类高价值/高风险场景强制评审，日常简单问答与纯数据查询跳过（省 4~11s 延迟）：
      1. 用户显式开启「深度分析」模式（force_deep=True）；
      2. 本轮调用了 PlannerAgent 出周期计划或周报；
      3. 工具触发了安全信号（命中康复知识库，或 ACWR 过载风险 elevated/high）；
      4. 用户原话明确提及疼痛/受伤/体态不适。

    A/B 评测开关：`single_agent_only=True` 时关闭评审，用于公平对比单 Agent 基线。
    """
    if state.get("single_agent_only"):
        return False
    if not _deliverable(state.get("draft") or ""):
        return False
    return bool(
        state.get("force_deep")
        or state.get("used_planner")
        or state.get("safety_trigger")
        or CoachAgent._is_pain(state.get("task") or "")
    )


def _build_coach_system(force_deep: bool = False) -> str:
    """拼装 CoachAgent 的完整 system prompt：谭成义人格 + 长期记忆 + 工具规范。"""
    parts = [CoachAgent.PERSONA_CORE]
    mem = memory.snapshot_block()
    if mem:
        parts.append(
            "<memory-context>\n[以下为长期记忆（跨会话常驻，不是新输入），作答时作为背景参考]\n"
            + mem
            + "\n</memory-context>"
        )
    parts.append(_TOOL_PROTOCOL.strip())
    if force_deep:
        parts.append(_DEEP_DIRECTIVE.strip())
    return "\n\n".join(parts)


# ---------------------------------------------------------------- 默认后端（可打桩替换）


class GraphBackend:
    """封装 LLM 调用、工具执行与计划暂存，便于 pytest 离线打桩测图拓扑与门控。"""

    def call_coach(self, messages: list, tools: list, force_deep: bool = False) -> dict:
        return llm.chat_with_tools(
            messages,
            tools=tools,
            tool_choice="auto",
            temperature=0.5,
            max_tokens=2048,
            timeout=_COACH_TIMEOUT,
        )

    def run_tool(self, name: str, arguments: dict, ctx: dict) -> dict:
        return tool_mod.execute_tool(name, arguments, ctx)

    def review(self, task: str, draft: str, upstream: dict) -> tuple[str, str, bool]:
        """执行评审三层防线，返回 (review_text, reviewer_model_label, unavailable)。"""
        report = review_rules.check(task, draft, upstream)
        if report["blocking"]:
            return review_rules.format_issues(report), "规则检查", False

        hint_block = ""
        if report["hints"]:
            hint_block = (
                "\n\n【规则检查疑点（请逐条回应）】\n"
                + "\n".join(f"- {h}" for h in report["hints"])
            )
        override = config.CONFIG.review_llm
        reviewer_model = override.get("model") or config.CONFIG.LLM_MODEL
        review_text = get_agent("reviewer").handle(
            f"用户需求：{task}\n\n待评审内容：\n{draft}{hint_block}",
            {"use_history": False, "recall_mode": "recall", **override},
        )
        unavailable = review_rules.is_degraded(review_text)
        return review_text, reviewer_model, unavailable

    def rewrite(self, author: str, task: str, draft: str, review_text: str) -> str:
        """按评审意见重写一次（不循环，防重写风暴）。"""
        prompt = (
            f"请根据以下评审意见修正内容中的所有问题（保留正确部分，补齐缺失项，严禁编造数据）：\n\n"
            f"【评审意见】\n{review_text}\n\n【待修正内容】\n{draft}"
        )
        if author == "planner":
            return get_agent("planner").handle(
                prompt,
                {"use_history": False, "recall_mode": "recall", "task": task},
            )
        return get_agent("coach")._llm(
            prompt,
            {"use_history": False, "task": task},
        )

    def stage_plan(self, goal: str, content: str) -> bool:
        """把通过安全评审的训练计划同步暂存到左侧「计划」模块待确认。"""
        if config.CONFIG.mock_mode or not _deliverable(content):
            return False
        plan_store.set_pending({"name": goal, "goal": goal, "content": content.strip()})
        return True


# ---------------------------------------------------------------- 离线 mock 深度演示


def _mock_deep_run(task: str, emit, backend: GraphBackend) -> tuple[str, dict]:
    """无 LLM key 时的深度模式离线演示：真实跑确定性工具 + mock Planner + mock Reviewer。"""
    gathered = []
    calls = [("mock_1", "get_load_metrics", {"weeks": 4})]
    if CoachAgent._is_pain(task):
        calls.append(("mock_2", "lookup_rehab_protocol", {"body_part": task}))

    for cid, name, args in calls:
        emit({"type": "agent_start", "agent": tool_mod.ui_agent_for(name), "id": cid, "tool": name})
    for cid, name, args in calls:
        res = backend.run_tool(name, args, {"task": task, "tool_outputs": gathered})
        gathered.append({"tool": name, "output": res["output"]})
        emit({
            "type": "agent_done",
            "agent": res["ui_agent"],
            "id": cid,
            "tool": name,
            "output": tool_mod.format_tool_result_preview(name, res["output"]),
        })

    emit({"type": "agent_start", "agent": "planner", "id": "mock_plan", "tool": "delegate_to_planner"})
    plan_res = backend.run_tool(
        "delegate_to_planner",
        {"task": task, "deliverable_type": "auto"},
        {"task": task, "tool_outputs": gathered},
    )
    emit({
        "type": "agent_done",
        "agent": "planner",
        "id": "mock_plan",
        "tool": "delegate_to_planner",
        "output": tool_mod.format_tool_result_preview("delegate_to_planner", plan_res["output"]),
    })

    emit({"type": "agent_start", "agent": "reviewer", "id": "review"})
    emit({"type": "agent_done", "agent": "reviewer", "id": "review",
          "output": "PASS 评审通过（mock 模式）", "reviewer_model": "mock"})

    final = plan_res["output"]
    emit({"type": "complete", "status": "ok", "agent": "planner", "output": final, "final": True})
    return final, {"used_planner": True, "plan_staged": False}


# ---------------------------------------------------------------- LangGraph 构图


def _build_graph(emit, backend: GraphBackend | None = None):
    store = backend or GraphBackend()

    def coach_node(state: CoachGraphState) -> dict:
        task = state["task"]
        force_deep = bool(state.get("force_deep"))
        messages = list(state.get("messages") or [])
        rounds = int(state.get("tool_rounds") or 0)

        if not messages:
            sys_prompt = _build_coach_system(force_deep=force_deep)
            messages = [{"role": "system", "content": sys_prompt}]
            history = memory.session_turns(max_n=12)
            if history:
                messages.extend(history)
            messages.append({"role": "user", "content": task})

        avail_tools = None
        if rounds < _MAX_TOOL_ROUNDS:
            if state.get("single_agent_only"):
                avail_tools = [
                    t for t in tool_mod.TOOL_SCHEMAS
                    if (t.get("function") or {}).get("name") != "delegate_to_planner"
                ]
            else:
                avail_tools = tool_mod.TOOL_SCHEMAS
        resp = store.call_coach(messages, tools=avail_tools, force_deep=force_deep)

        calls = resp.get("tool_calls") or []
        content = (resp.get("content") or "").strip()

        if calls and rounds < _MAX_TOOL_ROUNDS:
            assistant_msg = {
                "role": "assistant",
                "content": content or "",
                "tool_calls": [
                    {
                        "id": c["id"],
                        "type": "function",
                        "function": {
                            "name": c["name"],
                            "arguments": c.get("raw_arguments") or "{}",
                        },
                    }
                    for c in calls
                ],
            }
            messages.append(assistant_msg)
            return {
                "messages": messages,
                "pending_calls": calls,
                "tool_rounds": rounds + 1,
            }

        draft = content or "（模型本次未生成内容）请换个说法再试一次。"
        return {
            "messages": messages,
            "pending_calls": [],
            "draft": draft,
            "author": state.get("author") or "coach",
        }

    def tools_node(state: CoachGraphState) -> dict:
        calls = list(state.get("pending_calls") or [])
        messages = list(state.get("messages") or [])
        tool_outputs = list(state.get("tool_outputs") or [])
        used_planner = bool(state.get("used_planner"))
        safety_trigger = bool(state.get("safety_trigger"))
        draft = state.get("draft") or ""
        author = state.get("author") or "coach"
        task = state["task"]

        for c in calls:
            emit({
                "type": "agent_start",
                "agent": tool_mod.ui_agent_for(c["name"]),
                "id": c["id"],
                "tool": c["name"],
            })

        ctx_snapshot = {"task": task, "tool_outputs": list(tool_outputs)}

        def _exec(c: dict):
            return c, store.run_tool(c["name"], c.get("arguments") or {}, ctx_snapshot)

        results_by_id = {}
        if len(calls) <= 1:
            for c in calls:
                _, res = _exec(c)
                results_by_id[c["id"]] = res
                _emit_tool_done(emit, c, res)
        else:
            with ThreadPoolExecutor(max_workers=min(_MAX_PARALLEL_TOOLS, len(calls))) as pool:
                futures = [pool.submit(_exec, c) for c in calls]
                for f in as_completed(futures):
                    c, res = f.result()
                    results_by_id[c["id"]] = res
                    _emit_tool_done(emit, c, res)

        planner_direct_draft = None
        for c in calls:
            res = results_by_id[c["id"]]
            out = res.get("output") or ""
            meta = res.get("meta") or {}
            tool_outputs.append({"tool": c["name"], "output": out})
            messages.append({
                "role": "tool",
                "tool_call_id": c["id"],
                "content": out,
            })
            if meta.get("used_planner"):
                used_planner = True
                if res.get("ok") and _deliverable(out):
                    planner_direct_draft = out
            if meta.get("safety_trigger"):
                safety_trigger = True

        if planner_direct_draft and len(calls) == 1:
            draft = planner_direct_draft
            author = "planner"

        return {
            "messages": messages,
            "pending_calls": [],
            "tool_outputs": tool_outputs,
            "used_planner": used_planner,
            "safety_trigger": safety_trigger,
            "draft": draft,
            "author": author,
        }

    def review_node(state: CoachGraphState) -> dict:
        task = state["task"]
        draft = state.get("draft") or ""
        upstream = {
            f"t{i + 1}_{item['tool']}": item["output"]
            for i, item in enumerate(state.get("tool_outputs") or [])
            if item.get("output")
        }
        emit({"type": "agent_start", "agent": "reviewer", "id": "review"})
        try:
            review_text, model_label, unavailable = store.review(task, draft, upstream)
            emit({
                "type": "agent_done",
                "agent": "reviewer",
                "id": "review",
                "output": (review_text or "")[:200],
                "reviewer_model": model_label,
                "review_unavailable": unavailable,
            })
            if unavailable:
                return {
                    "reviewed": True,
                    "review": "",
                    "review_verdict": "unavailable",
                    "review_issues": "",
                    "review_unavailable": True,
                }
        except Exception as e:  # noqa: BLE001
            emit({"type": "agent_error", "agent": "reviewer", "id": "review", "error": str(e)})
            return {
                "reviewed": True,
                "review": "",
                "review_verdict": "unavailable",
                "review_issues": "",
                "review_unavailable": True,
            }

        if not _review_failed(review_text):
            return {
                "reviewed": True,
                "review": "",
                "review_verdict": "pass",
                "review_issues": "",
                "review_unavailable": False,
            }
        return {
            "reviewed": True,
            "review": review_text,
            "review_verdict": "issues",
            "review_issues": "",
            "review_unavailable": False,
        }

    def rewrite_node(state: CoachGraphState) -> dict:
        author = state.get("author") or "coach"
        task = state["task"]
        draft = state.get("draft") or ""
        review_text = state.get("review") or ""
        rid = f"{author}:rewrite"

        emit({"type": "agent_start", "agent": author, "id": rid, "rewrite": True})
        try:
            rewritten = store.rewrite(author, task, draft, review_text)
            if _deliverable(rewritten):
                emit({
                    "type": "agent_done",
                    "agent": author,
                    "id": rid,
                    "rewrite": True,
                    "output": rewritten[:200],
                })
                return {"draft": rewritten, "review_issues": "", "rewritten": True}
            emit({
                "type": "agent_error",
                "agent": author,
                "id": rid,
                "rewrite": True,
                "error": "重写失败（模型未生成），保留原产出并附评审提示",
            })
        except Exception as e:  # noqa: BLE001
            emit({
                "type": "agent_error",
                "agent": author,
                "id": rid,
                "rewrite": True,
                "error": str(e),
            })
        return {"review_issues": review_text, "rewritten": False}

    def finish_node(state: CoachGraphState) -> dict:
        task = state["task"]
        draft = state.get("draft") or ""
        author = state.get("author") or "coach"
        issues = state.get("review_issues") or ""
        review_unavailable = bool(state.get("review_unavailable"))

        if _deliverable(draft):
            final = _annotate(draft, issues)
        else:
            good_tools = [
                f"【{item['tool']}】\n{item['output']}"
                for item in (state.get("tool_outputs") or [])
                if _deliverable(item.get("output") or "")
            ]
            if good_tools:
                final = "模型本次未能完成综合回复，以下为已采集的真实数据：\n\n" + "\n\n".join(good_tools)
            else:
                final = draft or "（本次未能生成有效回复，请稍后重试。）"

        # 计划闭环联动：仅当 Planner 产出「训练计划」（非周报）且已通过安全评审时，
        # 自动暂存到左侧「计划」模块待确认（未通过评审或评审不可用时不自动入待确认）
        plan_staged = False
        if (
            state.get("used_planner")
            and deliverable_of(task) == PLAN
            and _deliverable(draft)
            and not issues
            and not review_unavailable
        ):
            goal = _extract_plan_goal(task)
            if store.stage_plan(goal, draft):
                plan_staged = True
                final = (
                    final
                    + f"\n\n📋 已将「{goal}」暂存到左侧「计划」模块待确认："
                    "回复「替换当前计划」可覆盖现有计划，回复「加入第二方案」可作为备选方案。"
                )

        if review_unavailable:
            note = (
                "\n\n---\n⚠️ 评审服务暂不可用，本轮**未完成质量评审**"
                "（这不等于通过），请谨慎参考。"
            )
            final = final + note if final else note.lstrip("\n")

        emit({
            "type": "complete",
            "status": "ok" if _deliverable(final) else "degraded",
            "agent": author,
            "output": final,
            "final": True,
        })

        staged = SportStore().staged()
        if staged:
            note = (
                f"\n\n📥 本次解析出 {len(staged)} 条训练记录，"
                "等待确认后入库（暂存区，未落库）。"
            )
            final = final + note
            emit({"type": "pending_commit", "count": len(staged), "records": staged})

        return {"output": final, "plan_staged": plan_staged}

    def after_coach(state: CoachGraphState) -> str:
        if state.get("pending_calls"):
            return "tools"
        return "review" if should_review(state) else "finish"

    def after_tools(state: CoachGraphState) -> str:
        if state.get("author") == "planner" and _deliverable(state.get("draft") or ""):
            return "review"
        return "coach"

    def after_review(state: CoachGraphState) -> str:
        return "rewrite" if state.get("review") else "finish"

    g = StateGraph(CoachGraphState)
    g.add_node("coach", coach_node)
    g.add_node("tools", tools_node)
    g.add_node("review", review_node)
    g.add_node("rewrite", rewrite_node)
    g.add_node("finish", finish_node)

    g.add_edge(START, "coach")
    g.add_conditional_edges("coach", after_coach, {
        "tools": "tools",
        "review": "review",
        "finish": "finish",
    })
    g.add_conditional_edges("tools", after_tools, {
        "coach": "coach",
        "review": "review",
    })
    g.add_conditional_edges("review", after_review, {
        "rewrite": "rewrite",
        "finish": "finish",
    })
    g.add_edge("rewrite", "finish")
    g.add_edge("finish", END)
    return g.compile()


def _emit_tool_done(emit, call: dict, res: dict) -> None:
    if res.get("ok"):
        emit({
            "type": "agent_done",
            "agent": res["ui_agent"],
            "id": call["id"],
            "tool": call["name"],
            "output": tool_mod.format_tool_result_preview(call["name"], res.get("output") or ""),
        })
    else:
        emit({
            "type": "agent_error",
            "agent": res["ui_agent"],
            "id": call["id"],
            "tool": call["name"],
            "error": res.get("output") or "工具执行失败",
        })


def run_orchestration(
    task: str,
    emit=None,
    backend=None,
    force_deep: bool = False,
    single_agent_only: bool = False,
    trace_source: str | None = "live",
) -> tuple:
    """运行轻量三 Agent 协作图，返回 (最终文本, 运行元信息)。

    - `single_agent_only=True`：A/B 评测开关，关闭 Planner 与 Reviewer，仅跑 Coach + Tools；
    - `trace_source`：埋点来源（"live" / "eval" / None 跳过落库）；传入自定义打桩 backend 时
      默认不写 `eval.db`，避免离线单测污染数据目录。
    """
    emit = emit or (lambda _e: None)
    emit({"type": "start"})
    store = backend or GraphBackend()
    run_id = f"run-{uuid.uuid4().hex[:12]}"
    t0 = time.perf_counter()

    if config.CONFIG.mock_mode and backend is None and force_deep:
        return _mock_deep_run(task, emit, store)

    llm.start_usage_tracking()
    graph = _build_graph(emit, store)
    init: CoachGraphState = {
        "task": task,
        "force_deep": force_deep,
        "single_agent_only": single_agent_only,
        "tool_rounds": 0,
        "tool_outputs": [],
        "used_planner": False,
        "safety_trigger": False,
        "reviewed": False,
        "review_verdict": "skipped",
        "rewritten": False,
        "plan_staged": False,
        "thread_id": run_id,
    }
    try:
        final_state = graph.invoke(init)
    finally:
        usage = llm.consume_usage_tracking()

    latency_ms = int((time.perf_counter() - t0) * 1000)
    output = final_state.get("output", "") or ""
    used_planner = bool(final_state.get("used_planner"))
    reviewed = bool(final_state.get("reviewed"))
    agent_tier = 3 if used_planner else (2 if reviewed else 1)
    tools_called = [item["tool"] for item in (final_state.get("tool_outputs") or []) if item.get("tool")]
    variant = "single_agent" if single_agent_only else "three_agent"

    meta = {
        "run_id": run_id,
        "variant": variant,
        "agent_tier": agent_tier,
        "author": final_state.get("author") or "coach",
        "force_deep": bool(force_deep),
        "tools_called": tools_called,
        "used_planner": used_planner,
        "reviewed": reviewed,
        "review_verdict": final_state.get("review_verdict") or "skipped",
        "rewritten": bool(final_state.get("rewritten")),
        "plan_staged": bool(final_state.get("plan_staged")),
        "degraded": not _deliverable(output),
        "latency_ms": latency_ms,
        **usage,
    }

    if trace_source and backend is None:
        telemetry.record_trace({**meta, "source": trace_source, "task": task})

    return output, meta
