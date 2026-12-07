"""强类型工具箱（Tools）+ Planner Agent-as-Tool。

设计原则（工具归工具，Agent 归 Agent）：
  · 确定性查库 / 算负荷(ACWR/TRIMP/周环比) / 力量趋势 / 康复红线表 / 联网检索 /
    写入暂存区 / 记忆读写 全部做成带 JSON Schema 的标准 Tool，由主教练（Coach）
    通过原生并行 Tool Calling 直接按参调用——不再用「伪 Agent + 400 字截断传话」绕圈；
  · 真正需要独立长文档编排视角的 `PlannerAgent` 作为 `delegate_to_planner`
    （Agent-as-Tool）暴露给 Coach，无损承接本轮已采集的结构化数据与全量用户画像。

每个工具执行都返回统一结构：
  {"ok": bool, "tool": str, "ui_agent": str, "output": str, "meta": dict}
其中 `ui_agent` 映射到前端既有时间轴图标（analyst / searcher / clinician / recorder /
memory / planner），`meta` 携带供 LangGraph 条件边做确定性门控的信号（如 ACWR 过载、
命中康复红线、调用了 Planner、写入了暂存区）。
"""
import datetime
import json

from . import config, memory, search
from .agents import get_agent
from .agents.posture_agent import _RED, _RELIEF
from .sport_data import SportStore

# 工具名 → 前端时间轴节点标识（复用 frontend/src/constants/agents.ts 既有图标与色相）
TOOL_UI_AGENT = {
    "query_runs": "analyst",
    "get_load_metrics": "analyst",
    "get_strength_trend": "analyst",
    "lookup_rehab_protocol": "clinician",
    "web_search": "searcher",
    "stage_workout_log": "recorder",
    "manage_memory": "memory",
    "delegate_to_planner": "planner",
}

# OpenAI 兼容 Tool Schemas（传给 llm.chat_with_tools）
TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "query_runs",
            "description": (
                "按可选日期范围查询用户真实跑步记录，并计算总里程、配速、心率区间与 TRIMP 负荷。"
                "做跨期对比（如上个月 vs 这个月）时，可在同一轮并行调用两次并传入不同起止日期。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "start_date": {
                        "type": "string",
                        "description": "起始日期（含），格式 YYYY-MM-DD，可留空表示不限",
                    },
                    "end_date": {
                        "type": "string",
                        "description": "结束日期（含），格式 YYYY-MM-DD，可留空表示不限",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "最多返回条数（默认 10，最大 50）",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_load_metrics",
            "description": (
                "计算用户近期训练负荷指标：最近 N 周周聚合（跑量/时长/负荷）、"
                "周环比增幅（week_over_week）、以及急慢性负荷比 ACWR（伤病过载预警）。"
                "适合周报、伤病排查、负荷评估与排期前的基线摸底。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "weeks": {
                        "type": "integer",
                        "description": "统计最近几个有记录的周（默认 4，范围 1~12）",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_strength_trend",
            "description": (
                "查询用户力量训练的渐进超负荷趋势（按容量 sets×reps×weight_kg 计算增幅）。"
                "可指定具体动作名（如 深蹲 / 卧推），留空则列出所有已记录动作的趋势。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "exercise_name": {
                        "type": "string",
                        "description": "动作名称（如 深蹲、卧推），留空表示查看全部已记录动作",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "lookup_rehab_protocol",
            "description": (
                "查询确定性运动康复知识库与就医红线（覆盖 膝盖 / 下背 / 圆肩 / 足底 等常见部位）。"
                "凡用户提到疼痛、不适或体态问题，务必先调用本工具确保红线不遗漏。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "body_part": {
                        "type": "string",
                        "description": "不适部位（如 膝盖、下背、圆肩、足底 等）",
                    },
                },
                "required": ["body_part"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": (
                "联网检索外部信息：最新训练研究、赛事信息、训练方法或装备资料。"
                "用户本地训练数据里已有的信息不要用本工具去搜。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "简洁明确的中文或英文搜索关键词",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "stage_workout_log",
            "description": (
                "把用户上报的跑步或力量训练记录写入暂存区（staged.db，不直接污染正式库），"
                "前端会弹出确认卡片由用户确认入库。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "workout_type": {
                        "type": "string",
                        "enum": ["run", "strength"],
                        "description": "训练类型：run（跑步）或 strength（力量）",
                    },
                    "date": {
                        "type": "string",
                        "description": "训练日期 YYYY-MM-DD，未提及时留空默认今天",
                    },
                    "distance_km": {"type": "number", "description": "跑步距离（公里）"},
                    "duration_min": {"type": "number", "description": "跑步时长（分钟）"},
                    "avg_hr": {"type": "integer", "description": "平均心率（未提供传 0）"},
                    "max_hr": {"type": "integer", "description": "最大心率（未提供传 0）"},
                    "rpe": {"type": "integer", "description": "主观疲劳度 RPE 1-10（未提供传 0）"},
                    "exercises": {
                        "type": "array",
                        "description": "力量动作列表（仅 strength 类型）",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "sets": {"type": "integer"},
                                "reps": {"type": "integer"},
                                "weight_kg": {"type": "number"},
                            },
                            "required": ["name", "sets", "reps", "weight_kg"],
                        },
                    },
                    "note": {"type": "string", "description": "备注"},
                },
                "required": ["workout_type"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "manage_memory",
            "description": (
                "读写用户长期记忆画像（如伤病史、最大心率、作息偏好、训练目标）。"
                "action=remember 写入，recall 按关键词召回，list 列出全部条目。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["remember", "recall", "list"],
                    },
                    "content": {
                        "type": "string",
                        "description": "要记住的事实或要检索的查询词",
                    },
                    "target": {
                        "type": "string",
                        "enum": ["user", "memory"],
                        "description": "user（关于用户的事实，默认）或 memory（助理笔记）",
                    },
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delegate_to_planner",
            "description": (
                "【子 Agent 委派】调用周期编排专家（PlannerAgent）生成结构化长文档："
                "多周训练计划、周期课表、训练周报或阶段复盘报告。"
                "调用前请先用数据/搜索工具收集事实，把完整事实放在 context_summary 里无损传递。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "task": {
                        "type": "string",
                        "description": "明确的用户需求（保留原话里的「周报/总结」或「计划/课表」类型）",
                    },
                    "deliverable_type": {
                        "type": "string",
                        "enum": ["auto", "weekly", "plan"],
                        "description": "产出类型：weekly（回顾周报）、plan（未来计划）、auto（自动判定）",
                    },
                    "context_summary": {
                        "type": "string",
                        "description": "本轮已查到的训练数据、ACWR 负荷、搜索结果或康复要点（尽量完整、不编造）",
                    },
                },
                "required": ["task"],
            },
        },
    },
]


def ui_agent_for(tool_name: str) -> str:
    """工具名对应的前端时间轴角色标识。"""
    return TOOL_UI_AGENT.get(tool_name, "coach")


def _parse_iso(raw: str):
    if not raw:
        return None
    try:
        return datetime.date.fromisoformat(str(raw).strip()[:10])
    except ValueError:
        return None


# ---------------------------------------------------------------- 工具实现


def _tool_query_runs(args: dict, _ctx: dict) -> tuple[str, dict]:
    store = SportStore()
    runs = store.runs()
    start_d = _parse_iso(args.get("start_date"))
    end_d = _parse_iso(args.get("end_date"))
    limit = max(1, min(int(args.get("limit") or 10), 50))

    filtered = []
    for r in runs:
        d = store._parse_date(r)
        if start_d and (d is None or d < start_d):
            continue
        if end_d and (d is None or d > end_d):
            continue
        filtered.append((d.isoformat() if d else "", r))

    filtered.sort(key=lambda x: x[0])
    scope = (
        f"{start_d or '不限'} ~ {end_d or '不限'}"
        if (start_d or end_d) else "全部历史"
    )
    if not filtered:
        return f"时间范围（{scope}）内没有跑步记录（请如实告知用户，不要编造数据）。", {}

    selected = filtered[-limit:]
    max_hr = memory.baseline_max_hr()
    total_km = 0.0
    total_min = 0.0
    hr_vals = []
    lines = []
    for _ds, r in selected:
        a = store.analyze_run(r, max_hr)
        km = float(r.get("distance_km") or 0)
        dur = float(r.get("duration_min") or 0)
        total_km += km
        total_min += dur
        if a.get("avg_hr"):
            hr_vals.append(a["avg_hr"])
        zones = "、".join(f"{z} {v}%" for z, v in (a.get("zones") or {}).items()) or "无心率数据"
        load = a["load"] if a.get("load") is not None else "—"
        lines.append(
            f"- {r.get('date')}：{km}km / {dur}分 / 配速 {a['pace_min_km']}分/km / "
            f"平均心率 {a['avg_hr'] or '—'} / 最大 {a['max_hr'] or '—'} / "
            f"TRIMP {load} / 区间({zones})"
        )

    avg_pace = round(total_min / total_km, 2) if total_km > 0 else 0
    avg_hr = round(sum(hr_vals) / len(hr_vals), 1) if hr_vals else "无"
    header = (
        f"跑步记录查询（范围：{scope}，命中 {len(filtered)} 条，展示最近 {len(selected)} 条）：\n"
        f"汇总：总里程 {round(total_km, 2)} km，总时长 {round(total_min, 1)} 分钟，"
        f"均速 {avg_pace} 分/km，平均心率 {avg_hr}（最大心率基线 {max_hr}）。\n"
        "明细：\n"
    )
    return header + "\n".join(lines), {}


def _tool_get_load_metrics(args: dict, _ctx: dict) -> tuple[str, dict]:
    store = SportStore()
    weeks = max(1, min(int(args.get("weeks") or 4), 12))
    max_hr = memory.baseline_max_hr()

    weekly = store.weekly_summary(weeks=weeks, max_hr=max_hr)
    wow = store.week_over_week(max_hr=max_hr)
    acwr = store.acwr(max_hr=max_hr)

    parts = [f"【训练负荷报告（最大心率基线 {max_hr}）】"]
    if weekly:
        parts.append("1. 周聚合（由旧到新）：")
        for w in weekly:
            load_s = f"TRIMP {w['load']}" if w["load"] is not None else "无心率负荷"
            parts.append(
                f"   - {w['iso_year']}-W{w['iso_week']:02d}（{w['start']}~{w['end']}）："
                f"{w['runs']} 次，{w['km']} km，{w['min']} 分，{load_s}"
            )
    else:
        parts.append("1. 周聚合：暂无带日期的跑步记录。")

    if wow.get("status") == "ok":
        gap_note = "" if wow["contiguous"] else f"（注意：间隔 {wow['gap_weeks']} 周，非连续相邻周）"
        parts.append(
            f"2. 周环比{gap_note}：跑量变化 {wow['km_delta_pct']:+}%，"
            f"时长变化 {wow['min_delta_pct']:+}%，"
            f"负荷变化 {wow['load_delta_pct'] if wow['load_delta_pct'] is not None else '无心率数据'}%。"
        )
    else:
        parts.append(f"2. 周环比：{wow.get('message', '数据不足')}。")

    risk = acwr.get("risk", "unknown")
    if acwr.get("status") == "ok":
        risk_zh = {
            "high": "高危过载(>1.5，强烈建议减量防伤)",
            "elevated": "偏高(1.3~1.5，注意恢复、慎加量)",
            "low": "安全区间(0.8~1.3)",
            "detraining": "偏低/减量期(<0.8)",
        }.get(risk, risk)
        parts.append(
            f"3. ACWR 急慢性负荷比：{acwr['acwr']}（急性7天 {acwr['acute_load']} / "
            f"慢性周均 {acwr['chronic_load']}）→ 风险评级：{risk_zh}。"
        )
    else:
        parts.append(f"3. ACWR：{acwr.get('message', '无法计算')}。")

    high_risk = risk in ("high", "elevated")
    return "\n".join(parts), {"acwr_risk": risk, "safety_trigger": high_risk}


def _tool_get_strength_trend(args: dict, _ctx: dict) -> tuple[str, dict]:
    store = SportStore()
    ex_name = str(args.get("exercise_name") or "").strip()
    if ex_name:
        t = store.strength_trend(ex_name)
        if t["trend"] == "first":
            if t["samples"] == 0:
                return f"『{ex_name}』暂无力量训练记录。", {}
            return f"『{ex_name}』目前只有 1 次记录（{t['latest']}），再多记几次即可算渐进超负荷趋势。", {}
        arrow = {
            "up": "↑ 容量上升（渐进超负荷，进步中）",
            "down": "↓ 容量下降（减载或疲劳，注意恢复）",
            "flat": "→ 容量持平（维持期）",
        }[t["trend"]]
        return (
            f"『{ex_name}』最近 {t['samples']} 次：{arrow}（环比 {t['delta_pct']:+}%）。\n"
            f"上次：{t['prev']}；最近：{t['latest']}"
        ), {}

    known = []
    for r in store.strengths():
        for ex in r.get("exercises", []):
            n = ex.get("name")
            if n and n not in known:
                known.append(n)
    if not known:
        return "目前还没有任何力量训练记录。", {}
    lines = ["已记录力量动作趋势："]
    for n in known:
        t = store.strength_trend(n)
        if t["trend"] == "first":
            lines.append(f"- {n}：仅 1 次记录（{t['latest']}）")
        else:
            lines.append(f"- {n}：{t['samples']} 次，趋势 {t['trend']}（{t['delta_pct']:+}%）")
    return "\n".join(lines), {}


def _tool_lookup_rehab(args: dict, _ctx: dict) -> tuple[str, dict]:
    part = str(args.get("body_part") or "").strip()
    hit = None
    for k in _RELIEF:
        if k in part or part in k:
            hit = k
            break
    red_all = "、".join(_RED)
    if hit:
        name, acts = _RELIEF[hit]
        text = (
            f"【确定性康复方案 · {hit}（{name}）】\n"
            "居家康复动作：\n"
            + "\n".join(f"· {a}" for a in acts)
            + f"\n\n⚠️ 就医红线（出现任一项立即停训就医，本建议不替代医学诊断）：{red_all}。"
        )
    else:
        text = (
            f"【康复红线提示 · {part or '未指定部位'}】\n"
            f"知识库未收录该部位的固定处方（已收录：{'/'.join(_RELIEF.keys())}），"
            "请结合运动医学常识给出保守减量与激活建议，并明确告知不替代医学诊断。\n"
            f"⚠️ 就医红线（出现任一项立即停训就医）：{red_all}。"
        )
    return text, {"safety_trigger": True}


def _tool_web_search(args: dict, _ctx: dict) -> tuple[str, dict]:
    query = str(args.get("query") or "").strip()
    if not query:
        return "搜索关键词为空，未执行联网检索。", {}
    if config.CONFIG.mock_mode:
        return (
            f"（离线演示模式未实际联网，查询词：{query}；配置 LLM_API_KEY 后将自动调用 Tavily/Bing 检索。）"
        ), {}
    results = search.search(query)
    if not results:
        return f"未能联网检索到与「{query}」相关的外部来源（请如实说明未搜到，切勿编造来源）。", {}
    return search.format_sources(results), {}


def _tool_stage_workout(args: dict, _ctx: dict) -> tuple[str, dict]:
    store = SportStore()
    wtype = str(args.get("workout_type") or "").strip().lower()
    date_s = str(args.get("date") or "").strip() or datetime.date.today().isoformat()
    note = str(args.get("note") or "")
    if wtype == "run":
        dist = float(args.get("distance_km") or 0)
        if dist <= 0:
            return "暂存失败：跑步记录缺少有效的 distance_km（距离必须 > 0）。", {}
        dur = float(args.get("duration_min") or 0)
        avg_hr = int(args.get("avg_hr") or 0)
        max_hr = int(args.get("max_hr") or 0)
        rpe = int(args.get("rpe") or 0)
        rec = store.stage_run(date_s, dist, dur, avg_hr, max_hr, rpe=rpe, note=note)
        return (
            f"已将跑步记录放入暂存区（未直接落库，等待用户点确认）："
            f"{date_s} {dist}km / {dur or '时长未填'}分 / 平均心率 {avg_hr or '未填'} "
            f"(staged_id={rec['_staged_id']})。"
        ), {"staged": True}
    if wtype == "strength":
        exs = args.get("exercises") or []
        valid_exs = []
        for ex in exs:
            if not isinstance(ex, dict) or not ex.get("name"):
                continue
            valid_exs.append({
                "name": str(ex["name"]),
                "sets": int(ex.get("sets") or 0),
                "reps": int(ex.get("reps") or 0),
                "weight_kg": float(ex.get("weight_kg") or 0),
            })
        if not valid_exs:
            return "暂存失败：力量记录缺少有效的 exercises 动作明细。", {}
        rec = store.stage_strength(date_s, valid_exs, note=note)
        desc = "、".join(
            f"{e['name']}({e['sets']}×{e['reps']}×{e['weight_kg']}kg)" for e in valid_exs
        )
        return (
            f"已将力量训练放入暂存区（未直接落库，等待用户点确认）：{date_s} {desc} "
            f"(staged_id={rec['_staged_id']})。"
        ), {"staged": True}
    return f"暂存失败：不支持的 workout_type={wtype!r}（仅支持 run / strength）。", {}


def _tool_manage_memory(args: dict, _ctx: dict) -> tuple[str, dict]:
    action = str(args.get("action") or "").strip().lower()
    content = str(args.get("content") or "").strip()
    target = str(args.get("target") or "user").strip().lower()
    if target not in ("user", "memory"):
        target = "user"
    memory.load()
    if action == "remember":
        if not content:
            return "记忆写入失败：content 不能为空。", {}
        ok, msg = memory.remember(target, content)
        return f"记忆写入{'成功' if ok else '未变更'}（{target}）：{msg}", {}
    if action == "recall":
        hits = memory.recall_relevant(content, limit=5) if content else memory.list_store(target)[:5]
        if not hits:
            return "未召回相关长期记忆。", {}
        return "召回的长期记忆：\n" + "\n".join(f"- {h}" for h in hits), {}
    if action == "list":
        items = memory.list_store(target) or []
        if not items:
            return f"长期记忆（{target}）目前为空。", {}
        return f"长期记忆（{target}）：\n" + "\n".join(f"- {x}" for x in items), {}
    return f"不支持的记忆操作：{action}", {}


def _tool_delegate_to_planner(args: dict, ctx: dict) -> tuple[str, dict]:
    """Agent-as-Tool：无损委派给 PlannerAgent 生成结构化周报或周期计划。"""
    task = str(args.get("task") or (ctx or {}).get("task") or "").strip()
    deliverable = str(args.get("deliverable_type") or "auto").strip().lower()
    summary = str(args.get("context_summary") or "").strip()

    # 无损保底：把本轮已经收集到的结构化工具产出完整附给 Planner，防 Coach 漏抄数字
    gathered = (ctx or {}).get("tool_outputs") or []
    data_blocks = []
    if summary:
        data_blocks.append(f"【教练整理要点】\n{summary}")
    if gathered:
        raw_joined = "\n\n".join(f"（{g['tool']} 实测数据）\n{g['output']}" for g in gathered)
        data_blocks.append(f"【本轮实测原始数据（请以这里的数字为准，勿编造）】\n{raw_joined}")

    planner_input = task
    if data_blocks:
        planner_input = f"{task}\n\n" + "\n\n".join(data_blocks)

    # deliverable_type 显式覆盖 task 提示，确保 PlannerAgent.deliverable_of 判定准确
    effective_task = task
    if deliverable == "weekly" and not any(k in effective_task for k in ("周报", "总结", "复盘", "回顾")):
        effective_task = f"训练周报：{effective_task}"
    elif deliverable == "plan" and any(k in effective_task for k in ("周报", "总结", "复盘", "回顾")):
        effective_task = f"制定训练计划（非周报）：{effective_task}"

    planner = get_agent("planner")
    out = planner.handle(
        planner_input,
        {"skills": [], "use_history": False, "recall_mode": "recall", "task": effective_task},
    )
    return out, {"used_planner": True}


_HANDLERS = {
    "query_runs": _tool_query_runs,
    "get_load_metrics": _tool_get_load_metrics,
    "get_strength_trend": _tool_get_strength_trend,
    "lookup_rehab_protocol": _tool_lookup_rehab,
    "web_search": _tool_web_search,
    "stage_workout_log": _tool_stage_workout,
    "manage_memory": _tool_manage_memory,
    "delegate_to_planner": _tool_delegate_to_planner,
}


def execute_tool(name: str, arguments: dict | None = None, ctx: dict | None = None) -> dict:
    """按名执行单个工具，返回统一结构；未知工具或异常时返回 ok=False，不崩主循环。"""
    ui_agent = ui_agent_for(name)
    handler = _HANDLERS.get(name)
    if handler is None:
        return {
            "ok": False,
            "tool": name,
            "ui_agent": ui_agent,
            "output": f"未知工具：{name}",
            "meta": {},
        }
    try:
        output, meta = handler(arguments or {}, ctx or {})
        return {
            "ok": True,
            "tool": name,
            "ui_agent": ui_agent,
            "output": output or "",
            "meta": meta or {},
        }
    except Exception as e:  # noqa: BLE001
        return {
            "ok": False,
            "tool": name,
            "ui_agent": ui_agent,
            "output": f"工具 {name} 执行失败：{e}",
            "meta": {},
        }


def format_tool_result_preview(name: str, output: str, max_len: int = 200) -> str:
    """生成给前端时间轴展示的简洁预览文本。"""
    text = (output or "").strip().replace("\r\n", "\n")
    return text[:max_len] + ("…" if len(text) > max_len else "")
