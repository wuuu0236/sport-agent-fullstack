"""sport-agent-service: 把现有 Python Agent 能力暴露为 HTTP 微服务。

复用 sport-agent-mvp 的 src 包（coach / clinician / searcher / recorder / analyst /
planner / memory / general），零改动迁移。Spring Boot 编排层通过本服务调度各 Agent。

端点：
  GET  /health           健康检查（返回 mock 状态与模型名）
  POST /chat             {message, context?} -> {agent, output, metadata}   内部路由+处理（一站式）
  POST /agent/{name}     {input,  context?} -> {agent, output, metadata}   按名调用（供编排层串流水线）
  POST /route            {message}          -> {agent}                      仅路由，供编排层先问再调
  GET  /sessions         {limit?}           -> {sessions:[{type,date,summary}]}  最近训练记录（供前端展示）
"""
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel
import base64
import datetime
import json
import re
import threading
import traceback
from queue import Queue

from src import config, memory, intent
# 意图判定：LLM 结构化分类为主，关键词规则为兜底（2026-09-16，见 src/intent.py）。
# `_needs_orchestration` 这个名字保留为规则兜底的别名——它仍是 classify() 的降级路径，
# 不是死代码，同时也是意图回归测试的直接入口（tests/test_intent.py）。
from src.intent import rule_needs_orchestration as _needs_orchestration, ORCHESTRATE
from src.supervisor import route
from src.agents import get_agent
from src.agents.memory_agent import is_memory_intent
from src.agents.coach_agent import _user_max_hr
from src.skill_loader import (match_skills, match_skills_for, is_distill_intent,
                              is_patch_intent, distill_skill, patch_skill)
from src.server import image_import, _import_save
from src.sport_data import SportStore
from src.orchestrator import SupervisorAgent
from src import plan_store

_store = SportStore()


app = FastAPI(title="sport-agent-service", version="0.1.0")


@app.middleware("http")
async def _auth_middleware(request: Request, call_next):
    """简单 token 鉴权：AGENT_AUTH_TOKEN 非空时，除 /health 外一律要求
    请求头 X-Agent-Token 匹配。防三类现实威胁：浏览器恶意网页对本机接口的
    跨站调用、DNS rebinding、容器化后（--host 0.0.0.0）裸奔在局域网。
    留空 = 关闭（纯本机开发模式）。/health 只暴露 mock 状态与模型名，放行。"""
    token = config.CONFIG.AGENT_AUTH_TOKEN
    if token and request.url.path != "/health" and request.method != "OPTIONS":
        if request.headers.get("X-Agent-Token") != token:
            return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    return await call_next(request)


def _agent_error(name: str, e: Exception) -> HTTPException:
    """内部异常不外泄：完整堆栈只进服务端日志，客户端拿通用文案。"""
    traceback.print_exc()
    return HTTPException(status_code=500,
                         detail=f"agent[{name}] 执行失败，请查看 agent-service 日志")


class ChatReq(BaseModel):
    message: str
    context: dict = None


class AgentReq(BaseModel):
    input: str
    context: dict = None


class RouteReq(BaseModel):
    message: str


class ImportReq(BaseModel):
    image: str           # base64 编码的图片
    mime: str = "image/png"


@app.get("/health")
def health():
    return {"status": "ok", "mock": config.CONFIG.mock_mode, "model": config.CONFIG.LLM_MODEL}


# 编排中间产出写进 session 时每个子 Agent 的截断长度：只是给追问留上下文，
# 不是存档，没必要把 1500 token 的原始产出整段塞回去。
_MID_TRUNC = 400


def _summarize_events(events: list) -> str:
    """把编排事件里各子 Agent 的产出拼成**一条** session 摘要；无产出返回 ""。

    为什么要它：/chat 的编排分支此前只把最终成品写进 session，子 Agent 中间产出
    （searcher 查到什么、analyst 算了什么）全部丢弃——用户追问「为什么你这么建议」时，
    历史里没有依据，上下文是断的。
    为什么拼成一条而不是每个 agent 一条：session 是 SESSION_LIMIT=50 的滚动窗口，
    一次编排写 4 条会把真实历史挤掉，得不偿失。
    """
    parts = []
    for e in events or []:
        if e.get("type") == "agent_done" and e.get("output"):
            parts.append(f"[{e.get('agent')}] {str(e['output']).strip()[:_MID_TRUNC]}")
    return ("[编排过程]" + "｜".join(parts)) if parts else ""


@app.post("/chat")
def chat(req: ChatReq, stream: int = 0):
    """一站式对话入口：意图管线 → 单 Agent 直答 或 多 Agent 编排。

    stream=1 → SSE 事件流，**边跑边推**（主路径真实时：前端不再等后端全跑完
    再按 90ms 假回放；编排走到哪一步，看板就刷到哪一步）；
    默认 → 一次性 JSON，契约不变（`{agent, output, metadata}`，编排时额外带
    `events` / `mode`，测试与非 SSE 客户端仍走这条）。
    """
    # 短期会话记忆落盘：用户消息先 append，助理回复后再 append。
    # BaseAgent._llm 会自动把最近 N 条 session_turns 注入上下文，多轮追问才有记忆。
    memory.append_session("user", req.message)
    if stream:
        return StreamingResponse(_chat_stream(req), media_type="text/event-stream")
    # 非流式：事件只用于「编排时随响应带回 events」，单 Agent 分支的 complete 丢弃。
    return _chat_dispatch(req, lambda _e: None)


def _chat_dispatch(req: ChatReq, emit) -> dict:
    """执行 /chat 的完整意图管线，每个出口都 emit 一次 complete。

    为什么把管线抽出来：SSE 与 JSON 两条路径必须共用**同一份**意图判定，
    否则「哪些消息走编排」会出现两份实现、必然漂移（同 graph.py 不开分类节点的理由）。
    complete 事件统一携带 agent 名——单 Agent 直答靠它告诉前端「这答案是谁出的」。
    """
    def done(agent: str, out: str, metadata: dict | None = None) -> dict:
        emit({"type": "complete", "status": "ok", "agent": agent, "output": out})
        return {"agent": agent, "output": out, "metadata": metadata or {}}

    # 技能蒸馏 / 补丁（元动作，整体优先）：
    # 「存技能：<主题> <正文>」「patch 技能 <name>：<补丁>」原先只在旧入口 server.py
    # 处理，全栈化后线上入口 app.py 没接，用户说「存技能」会被当成普通消息路由掉，
    # 技能自进化闭环在主路径等于断的（2026-09-07 修）。
    # 必须整体处理、不拆分：技能正文常含句号，走多意图拆分会拆坏正文。
    if is_distill_intent(req.message) or is_patch_intent(req.message):
        try:
            if is_distill_intent(req.message):
                out = distill_skill(req.message)
            else:
                out = patch_skill(req.message)
        except Exception as e:
            out = f"技能操作失败：{e}"
        memory.append_session("assistant", out)
        return done("skill", out)

    # 计划应用意图（必须最先判断）：用户对待确认计划回复「替换当前计划」/「加入第二方案」。
    # 注意：不能放到记忆意图之后——「加入」是记忆触发词之一，会误被 is_memory_intent
    # 截获，导致"加入第二方案"被当成记忆条目存进 USER.md 而不应用计划。
    # 这两个动作词非常具体，不会与普通记忆请求（如「记住我膝盖不好」）冲突。
    plan_action = _detect_plan_action(req.message)
    if plan_action:
        res = plan_store.apply_pending(plan_action)
        if res["ok"]:
            out = (
                f"{res['msg']}。左侧「计划」模块已刷新，"
                "你可以直接点过去查看。"
            )
        else:
            out = (
                f"{res['msg']}。如果你想生成新计划，"
                "可以直接说「帮我生成减脂三分化计划」。"
            )
        memory.append_session("assistant", out)
        return done("plan_manager", out)

    # 记忆意图（记住/记下/记入/存入/放进…）必须先于目标变更检测：
    # 「我想起来了，你记得吗」这类回忆句会被 _detect_goal 的「我想」正则截走，
    # 误当成目标变更并生成计划（真实回归 bug）。元动作（记忆）优先级更高。
    if is_memory_intent(req.message):
        agent = get_agent("memory")
        try:
            out = agent.handle(req.message)
        except Exception as e:
            raise _agent_error("memory", e)
        memory.append_session("assistant", out)
        return done("memory", out)

    # 训练目标变更意图（如「我要体测」「我想增肌」「目标换成…」）。
    # 这类消息既是画像更新，也隐含要新计划，因此直接生成计划并询问应用方式，
    # 不能交给记忆 Agent 只写 USER.md，否则计划模块不会联动刷新。
    goal = _detect_goal(req.message)
    if goal:
        res = _handle_goal_change(req.message, goal)
        # 目标变更内部已生成计划并落待确认，这里补一条 complete 让 SSE/前端有收尾信号
        emit({"type": "complete", "status": "ok",
              "agent": res.get("agent", "coach"), "output": res.get("output", "")})
        return res

    # 生成/更新计划意图：用户明确要生成新计划且没有待确认计划时，直接生成并询问如何应用
    if _is_plan_generate_intent(req.message):
        goal = _current_goal_from_message(req.message) or _read_active_goal()
        try:
            task = f"请帮我生成一份{goal}训练计划"
            plan_text = _coach_answer(task)
            # 质量门：没真正生成出计划就不要落库，如实告知重试
            if not _stage_plan(goal, plan_text):
                out = (
                    f"⚠️ 「{goal}」计划这次没生成成功（模型未返回可用内容），"
                    "所以**没有**写入计划模块。你可以说「帮我生成"
                    f"{goal}计划」再试一次。"
                )
            else:
                out = (
                    f"📋 已生成「{goal}」训练计划。\n\n"
                    "回复「替换当前计划」即可用新计划覆盖左侧「计划」模块；"
                    "回复「加入第二方案」则保留旧计划，把它作为可选方案加入。"
                )
        except Exception as e:
            out = f"生成计划时出错：{e}。你可以换个说法再试。"
        memory.append_session("assistant", out)
        return done("plan_manager", out)


    # 主路径收敛（2026-12）：
    # · 真实模式（已配 LLM_API_KEY）：直接进入统一轻量三 Agent 协作图（Coach ⇄ Tools →
    #   Planner → 条件 Reviewer），省掉前置 intent.classify 与关键词路由两道多余关卡。
    #   简单问答在图内 1 次 Coach 直出（不发 agent_start，前端不建时间轴）；
    #   涉及查数 / 康复 / 计划 / 过载时自动并行调工具并按需进入 Planner + Reviewer。
    # · 离线 mock 模式：保留零依赖关键词规则与单 Agent 路由，确保无 key 也能跑通演示。
    use_graph = not config.CONFIG.mock_mode
    decision = {"kind": ORCHESTRATE, "reason": "统一三 Agent 协作图", "suggested_agents": [],
                "via": "graph"}
    if not use_graph:
        decision = intent.classify(req.message)
        use_graph = (decision["kind"] == ORCHESTRATE)

    if use_graph:
        events: list = []

        def _emit(e):
            events.append(e)   # 供 _summarize_events 与非流式返回 events
            emit(e)            # 同步推给调用方：SSE 下就是实时帧

        sv = SupervisorAgent()
        final = sv.run(req.message, emit=_emit)
        has_steps = any(
            e.get("type") in ("agent_start", "agent_done", "agent_error")
            for e in events
        )
        # 中间产出先入 session（一条摘要），再写最终成品——顺序反映真实发生次序。
        mid = _summarize_events(events)
        if mid:
            memory.append_session("assistant", mid)
        memory.append_session("assistant", final)
        complete_ev = next((e for e in reversed(events) if e.get("type") == "complete"), None)
        author = (complete_ev or {}).get("agent") or ("supervisor" if has_steps else "coach")
        resp = {
            "agent": author,
            "output": final,
            "mode": "orchestrated" if has_steps else "direct",
            "metadata": {
                "used_skills": list(sv.used_skills.keys()),
                "skill_hits": sv.used_skills,
                "intent": decision,
            },
        }
        if has_steps:
            resp["events"] = events
        return resp
    name = route(req.message)
    agent = get_agent(name)
    # 技能注入带主理 Agent 门控：只给本 Agent 该吃的 SOP（避免解析 SOP 串进教练分析）；
    # coach 例外吸收 clinician 技能，保证伤痛回答不丢康复与就医红线。
    skills = match_skills_for(req.message, agent.name)
    ctx = {"skills": skills}
    if req.context:
        ctx.update(req.context)
    try:
        out = agent.handle(req.message, ctx)
    except IOError as e:
        # 训练记录落盘失败（磁盘满/权限）：SportStore._save 现在会抛出而不是静默，
        # 这里如实告诉用户「没存进去」，别退化成一句看不出所以然的 500。
        raise HTTPException(status_code=503,
                            detail=f"训练记录没能写入本地磁盘：{e}") from e
    except Exception as e:
        raise _agent_error(name, e)
    memory.append_session("assistant", out)
    # 单 Agent 直答也走 complete 事件：SSE 客户端靠 agent 字段决定气泡署名，
    # 同时「没有 plan 事件」就是前端的判据——直答不建协作时间轴（避免 0 步空卡片）。
    return done(name, out, {"used_skills": [s.get("name") for s in skills],
                            "intent": decision})


@app.post("/agent/{name}")
def agent_call(name: str, req: AgentReq):
    agent = get_agent(name)
    skills = match_skills_for(req.input, get_agent(name).name)
    ctx = {"skills": skills}
    if req.context:
        ctx.update(req.context)
    try:
        out = agent.handle(req.input, ctx)
    except Exception as e:
        raise _agent_error(name, e)
    return {
        "agent": name,
        "output": out,
        "metadata": {"used_skills": [s.get("name") for s in skills]},
    }


@app.post("/route")
def route_only(req: RouteReq):
    return {"agent": route(req.message)}


@app.get("/sessions")
def list_sessions(limit: int = 12):
    """最近训练记录（供前端『最近训练』展示 + 训练图表可视化）。

    新增结构化字段（前端画图表用）：
      run      -> distance_km / duration_min / avg_hr / max_hr / pace_min_km / load / zones / rpe
      strength -> exercises（动作明细）
    summary 保留为人类可读文本，兼容旧前端。
    """
    recs = _store.all()
    recs.sort(key=lambda r: r.get("date") or "", reverse=True)
    out = []
    max_hr = _user_max_hr()
    for r in recs[:limit]:
        if r.get("type") == "run":
            a = _store.analyze_run(r, max_hr)
            s = f"跑步 {r.get('distance_km')}km / {r.get('duration_min')}分"
            if r.get("avg_hr"):
                s += f" / 平均心率{r.get('avg_hr')}"
            out.append({
                "type": "run", "date": r.get("date"), "summary": s,
                "distance_km": r.get("distance_km"),
                "duration_min": r.get("duration_min"),
                "avg_hr": r.get("avg_hr"),
                "max_hr": r.get("max_hr"),
                "rpe": r.get("rpe"),
                "pace_min_km": a["pace_min_km"],
                "load": a["load"],
                "zones": a["zones"],
            })
        elif r.get("type") == "strength":
            exs = "、".join(
                f"{e.get('name')}{e.get('sets')}×{e.get('reps')}×{e.get('weight_kg')}kg"
                for e in r.get("exercises", [])
            )
            s = f"力量：{exs}"
            out.append({"type": "strength", "date": r.get("date"), "summary": s,
                        "exercises": r.get("exercises", [])})
        else:
            s = str(r.get("type", ""))
            out.append({"type": r.get("type"), "date": r.get("date"), "summary": s})
    return {"sessions": out}


@app.get("/memory")
def memory_list():
    """长期记忆查看（工作台「记忆」模块）：USER（关于用户）/ MEMORY（助理笔记）。

    每条带稳定主键：[{"id": int, "text": str}, …]——画像面板的删除按 id 精确删
    （`forget_by_id`），避免两条内容有包含关系的条目被「子串匹配删第一条」误删。
    """
    from src import memory as mem
    mem.load()  # 每次读盘，新写入的 USER.md / MEMORY.md 立即生效（无需重启服务）
    return {
        "user": mem.list_with_ids("user"),
        "memory": mem.list_with_ids("memory"),
        "snapshot": mem.snapshot_block(),
    }


@app.post("/memory/forget")
def memory_forget(req: dict = None):
    """删除一条长期记忆（对话页「用户画像」面板的删除入口）。

    两种调用方式：
    · **{"id": N}（推荐）**——按 `/memory` 返回的稳定主键精确删（`forget_by_id`）；
    · {"target", "text"}（旧契约）——按子串匹配、删第一条命中，对话侧「忘掉…」
      同语义。两条条目有包含关系时子串可能删错，前端一律走 id。

    ⚠️ 两者都是**返回值式**错误（返回 `(ok, msg)`、不抛异常），
    所以这里必须显式判 `ok`：老代码在 `/commit` 上就栽过这个坑（见 CHANGELOG）。
    """
    from src import memory as mem
    body = req or {}
    if body.get("id") is not None:
        ok, msg = mem.forget_by_id(body["id"])
    else:
        target = body.get("target", "user")
        text = (body.get("text") or "").strip()
        if target not in ("user", "memory"):
            raise HTTPException(status_code=400, detail="target 必须是 user 或 memory")
        if not text:
            raise HTTPException(status_code=400, detail="id 或 text 必须提供一个")
        ok, msg = mem.forget(target, text)
    return {"ok": ok, "msg": msg}


@app.get("/plan")
def get_plan():
    """获取当前计划 + 备选方案 + 待确认计划（供左侧「计划」模块展示）。"""
    return plan_store.list_plans()


@app.get("/plans")
def list_plans_api():
    """获取完整计划库。"""
    return plan_store.list_plans()


@app.post("/plan/apply")
def apply_plan(req: dict = None):
    """应用待确认计划：action=replace 替换当前计划；action=add 加入为备选方案。"""
    action = (req or {}).get("action")
    return plan_store.apply_pending(action)


@app.post("/plan/generate")
def generate_plan(req: dict = None):
    """根据目标生成计划并设为待确认。生成失败/内容不可用时返回 503，不落库。"""
    goal = (req or {}).get("goal", "")
    if not goal:
        raise HTTPException(status_code=400, detail="goal is required")
    task = f"请帮我生成一份{goal}训练计划"
    try:
        plan_text = _coach_answer(task)
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"生成计划失败：{e}")
    if not _stage_plan(goal, plan_text):
        raise HTTPException(status_code=503, detail="模型本次未返回可用计划内容，请重试")
    return {"ok": True, "pending": plan_store.list_plans().get("pending")}


@app.post("/plan/switch")
def switch_plan(req: dict = None):
    """切换到指定计划为当前 active。"""
    plan_id = (req or {}).get("id")
    if not plan_id:
        raise HTTPException(status_code=400, detail="id is required")
    return plan_store.switch_plan(plan_id)


@app.post("/plan/delete")
def delete_plan(req: dict = None):
    """删除指定计划（删激活计划时自动提升下一个为激活）。"""
    plan_id = (req or {}).get("id")
    if not plan_id:
        raise HTTPException(status_code=400, detail="id is required")
    return plan_store.delete_plan(plan_id)


@app.post("/plan/discard")
def discard_plan():
    """放弃当前待确认计划。"""
    return plan_store.clear_pending()

@app.post("/import-image")
def import_image(req: ImportReq):
    """训练截图导入：本地 OCR → 文字 → LLM 解析 → 暂存（不落库）。

    P0-3 修复：解析结果先进暂存区（workspace:isolated），由前端确认后调 /commit
    落库——防止 OCR/LLM 误解析直接污染真实训练库。截图不外传，仅 OCR 文本送 LLM。

    返回字段（前端按这三条分支走，少一条就会出现「后端已暂存、前端却报导入失败」）：
    - `data`：解析出的结构化记录（可能 type=unknown）；
    - `saved`：恒为 False（本端点不再直接落库）；
    - `staged`：布尔标记，是否已进待确认队列；
    - `staged_records`：进队的记录本体（**带 `_staged_id`**）。前端确认时把这条回传
      `/commit`，后端才能按 id 只清这一条——只给布尔量的话前端只能整队清空，
      并发会话会互相踩（P0 修过的正是这个）。
    """
    res = image_import(req.image, req.mime)
    if res.get("ok") and res.get("data"):
        try:
            rec = _stage_import_data(res["data"])
        except Exception as e:  # noqa: BLE001
            rec = None
            res["save_error"] = str(e)
        res["saved"] = False
        res["staged"] = bool(rec)
        res["staged_records"] = [rec] if rec else []
        if not rec and "save_error" not in res:
            # 解析出来了却进不了队（类型不认识 / 力量动作列表为空）：如实说，
            # 否则前端只能显示「导入失败」这种看不出所以然的兜底文案。
            res["save_error"] = "已解析出内容，但不属于可入库的训练记录类型"
    return res


@app.post("/supervise")
def supervise(req: ChatReq, stream: int = 0):
    """深度分析模式（强制走完整三 Agent 协作 + 独立安全评审）。

    stream=1 → SSE 事件流（前端看板实时显示工具/编排/评审状态）；
    默认 → 一次性 JSON（含 events 数组，便于测试/非 SSE 客户端）。
    """
    if stream:
        return StreamingResponse(_supervise_stream(req.message),
                                 media_type="text/event-stream")
    events = []

    def emit(e):
        events.append(e)

    final = SupervisorAgent().run(req.message, emit=emit, force_deep=True)
    return {"agent": "supervisor", "output": final, "events": events}


@app.post("/commit")
def commit(req: dict = None):
    """确认暂存记录入库。可带 records 直接保存，或确认全局暂存队列。

    带 records 时按每条记录的 _staged_id 精确清除对应暂存——只清「本次确认」的，
    不误清其他会话/并发请求的暂存（旧实现 discard_staged() 全清，多用户会互相踩）。

    失败语义：落库没成功就**不清暂存**，返回 ok=False + kept=True，前端据此保留
    待确认卡片让用户重试（老实现先把暂存清掉再落库，失败即无声丢数据）。
    """
    store = SportStore()
    if req and req.get("records"):
        recs = req["records"]
        # ---- 原子抢占（与空提交的 commit_staged 同一套语义，2026-09-20 补齐）----
        # 带 _staged_id 的记录先按 id 抢占（staged → committing，rowcount==1 才算抢到）：
        # 两个端同时确认同一批待确认卡片时，第二个请求抢不到 → 跳过而不落库，
        # 消除「同一条记录写进训练库两遍」的重复入库。老实现完全不碰 status、直接落库。
        with_ids = [r for r in recs if r.get("_staged_id")]
        without_ids = [r for r in recs if not r.get("_staged_id")]
        claimed = store.claim_staged([r["_staged_id"] for r in with_ids])
        claimed_set = set(claimed)
        skipped = [r["_staged_id"] for r in with_ids if r.get("_staged_id") not in claimed_set]
        # 只落库「抢到的 + 天生无暂存 id 的旧调用记录」（后者不在暂存表，无从抢占，
        # 保持旧语义直接落库）；抢不到的是别的请求正在提交同一条。
        to_save = [r for r in with_ids if r.get("_staged_id") in claimed_set] + without_ids
        if not to_save:
            return {"ok": True, "saved": 0, "skipped": skipped,
                    "msg": f"所选 {len(skipped)} 条记录正被其他端确认，已跳过（不重复入库）"}
        r = _import_save({"records": to_save})
        # _import_save 落库失败只返回 {"ok": False} 而不抛异常，必须显式检查；
        # 失败要把抢占退回去（否则记录卡在 committing，租期 120 秒内无法重试）。
        if not r.get("ok"):
            for sid in claimed:
                store.release_staged(sid)
            return {"ok": False, "kept": True,
                    "msg": "落库失败，暂存记录已保留（可重试）", "detail": r}
        # 落库成功才出队（只清本次抢占成功的那几条）
        if claimed:
            store.discard_staged(claimed)
        if skipped:
            r["msg"] = (r.get("msg") or "") + \
                f"（另有 {len(skipped)} 条正被其他端确认，已跳过）"
            r["skipped"] = skipped
        return r
    try:
        n = store.commit_staged()
    except Exception as e:  # noqa: BLE001
        # _save 失败已改为抛 IOError（不再静默吞掉）；出队发生在落库成功之后，
        # 所以这里记录仍在暂存里，下次确认还能落库。
        return {"ok": False, "kept": True,
                "msg": f"落库失败，暂存记录已保留（可重试）：{e}"}
    if n:
        return {"ok": True, "msg": f"✅ 已确认入库 {n} 条训练记录"}
    return {"ok": False, "msg": "暂存区为空，无需提交"}


def _stage_import_data(data: dict) -> dict:
    """把图片导入解析出的单条记录放进暂存队列（不落库）。

    **返回带 `_staged_id` 的记录本体，暂存不了时返回 None**（以前返回 bool）。
    返回记录而不是布尔量是前端确认环节的前提：前端要拿 `_staged_id` 调 `/commit`，
    后端才能按 id 精确清除「本次确认的那条」。返回 bool 的话前端只知道「进队了」，
    确认时只能整队清空，多会话并发会互相踩（P0 修过的踩踏问题）。
    """
    store = SportStore()
    t = data.get("type")
    date = data.get("date") or datetime.date.today().isoformat()
    try:
        if t == "run":
            dist = float(data.get("distance_km") or 0)
            dur = float(data.get("duration_min") or 0)
            if dist > 0 and dur <= 0:
                dur = round(dist * 6, 1)
            return store.stage_run(
                date, dist, dur, int(data.get("avg_hr") or 0),
                int(data.get("max_hr") or 0),
                hr_series=data.get("hr_series") or None,
                rpe=int(data.get("rpe") or 0),
                note=data.get("note") or "图片导入")
        elif t == "strength":
            exs = data.get("exercises") or []
            if exs:
                return store.stage_strength(
                    date, exs, note=data.get("note") or "图片导入")
    except Exception:  # noqa: BLE001
        return None
    return None


def _chat_stream(req: ChatReq):
    """SSE 生成器：把 /chat 管线产生的每个事件**实时**推给前端。

    与 `_supervise_stream` 的区别：这里跑的是完整意图管线（技能蒸馏 / 计划应用 /
    记忆 / 目标变更 / 计划生成 / 编排 / 单 Agent 直答），而不只是编排。
    所以主路径可以「发出去就看见进度」，不必等后端全跑完再假回放。
    """
    q = Queue()

    def worker():
        try:
            _chat_dispatch(req, q.put)
        except HTTPException as e:
            # 内部异常已脱敏成 HTTPException（见 _agent_error），这里只把 detail 给前端
            q.put({"type": "error", "message": str(e.detail)})
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            # 必须以 error 事件收尾：静默截断在前端表现为「转圈停了 + 空白」
            q.put({"type": "error", "message": f"处理失败：{e}"})
        finally:
            q.put(None)

    threading.Thread(target=worker, daemon=True).start()
    while True:
        e = q.get()
        if e is None:
            break
        yield f"data: {json.dumps(e, ensure_ascii=False)}\n\n"


def _supervise_stream(task: str):
    """SSE 生成器：线程跑 Supervisor，事件逐个 yield 成 SSE 帧。"""
    q = Queue()

    def emit(e):
        q.put(e)

    def worker():
        try:
            SupervisorAgent().run(task, emit=emit, force_deep=True)
        except Exception as e:  # noqa: BLE001
            # 编排异常必须以 error 事件收尾，否则前端收到的流会静默截断，
            # 看起来像「正常结束但什么都没发生」。
            emit({"type": "error", "message": f"编排失败：{e}"})
        finally:
            q.put(None)

    threading.Thread(target=worker, daemon=True).start()
    while True:
        e = q.get()
        if e is None:
            break
        yield f"data: {json.dumps(e, ensure_ascii=False)}\n\n"


def _coach_answer(msg: str) -> str:
    """把消息交给 coach（谭成义）单 Agent 直答，返回输出文本。

    健身域统一出口：跑步/减脂/增肌/练部位/伤痛/计划都先走这里，
    保证用户始终从蒸馏到的谭成义视角得到回答，而非被多 Agent 拆成通用内容。

    失败时**抛出异常**，由调用方决定降级话术：绝不把「教练生成建议时出错：…」
    当成正常回答返回——调用方会把返回文本当计划内容暂存，错误信息就变成了一份
    「计划」（历史事故：编排综合降级文本被存成「练胸」计划）。
    """
    agent = get_agent("coach")
    skills = match_skills_for(msg, "coach")
    return agent.handle(msg, {"skills": skills})


# 降级/错误文本标记：命中即是「这次没真正生成出计划」，
# 来源分别对应 编排综合降级 / coach 报错 / 空回复兜底 / LLM 不可用。
_PLAN_DEGRADED_MARKERS = (
    "主 Agent 综合未生成",
    "教练生成建议时出错",
    "生成计划时出错",
    "模型本次未生成内容",
    "LLM 暂时不可用",
)


def _stage_plan(goal: str, content: str) -> bool:
    """把生成结果暂存为待确认计划；内容为空或明显是降级/错误文本时拒绝入库。

    返回是否暂存成功。写入点做质量门而不是靠上游自觉：宁可让用户看到
    「生成失败，请重试」，也不要让一段错误文本变成正式计划——脏计划会静默
    污染计划模块，且从界面上看不出异常（截断、Raw 产出汇总都会原样展示）。
    """
    text = (content or "").strip()
    if not text or any(m in text for m in _PLAN_DEGRADED_MARKERS):
        return False
    plan_store.set_pending({"name": goal, "goal": goal, "content": text})
    return True


def _detect_goal(msg: str):
    """识别用户表达的新训练目标/方向，返回目标文本或 None。

    覆盖：我要减脂 / 我想增肌 / 我的目标改成… / 改练三分化 / 换成… / 调整成…
    纯计划请求（不含目标陈述）返回 None，避免与编排关键词重复触发。
    """
    # 记忆意图（记住/记得/别忘了…）不是目标变更：「我想起来了，你记得吗」
    # 会被下面的「我想」正则截走、误生成计划。元动作在意图管线里永远优先。
    if is_memory_intent(msg):
        return None
    m = re.search(
        r"(?:我要|我想|我打算|我的目标(?:是|改为|改成)?|目标是|改练|换成|调整成|调整为|新目标(?:是)?|目前目标(?:是)?)\s*[:：]?\s*(.+)",
        msg,
    )
    if not m:
        return None
    goal = m.group(1).strip()
    # 截到任务执行词，只保留目标本身（如「减脂」而非「减脂给我安排计划」）
    for stop in ("给我安排", "帮我", "安排", "计划", "训练", "方案", "周报",
                 "制定", "规划", "生成", "做一份", "来一份", "像在", "比如",
                 "例如", "类似"):
        idx = goal.find(stop)
        # 必须是 idx >= 0：停用词出现在句首时（「我的目标是计划减脂」→ goal="计划减脂"）
        # idx==0，老写法 0 < idx 判假、不截断，于是「计划减脂」这种鬼话被当成训练目标
        # 写进 USER.md 并触发计划生成。截断成空串后由下面的 len(goal) < 2 兜住 → 返回 None。
        if idx >= 0:
            goal = goal[:idx]
    # 去掉连接词（并且/同时/还有/以及）与逗号/空格，合并成干净复合目标，
    # 如「减脂，并且三分化」→「减脂三分化」，避免出现逗号粘连的计划名。
    for conj in ("并且", "同时", "还有", "以及"):
        goal = goal.replace(conj, "")
    goal = goal.replace("，", "").replace(",", "").replace(" ", "")
    goal = goal.strip(" 。.，,！!？?、\n")
    if len(goal) < 2:
        return None
    # 问句 / 咨询意图不算目标变更。**必须扫整句，不能只看句首**：
    # 「我要去跑半马，有什么建议」是「我想…」开头 + 问句结尾的混合句，
    # 老实现 startswith 只判句首，于是整句被当成新目标写进画像、还生成了计划
    # （USER.md 的训练目标被写成一句问话，之后每轮对话都带着这个错目标）。
    # 判据：疑问/征求建议的词出现在**任何位置**都按问句处理——宁可不改目标。
    if any(k in goal for k in ("怎么", "如何", "为什么", "什么", "怎样", "咋",
                               "该不该", "要不要", "能不能", "可不可以",
                               "建议", "多少", "吗", "呢", "?", "？")):
        return None
    # 把分散在句子里的训练类型/分化词合并进目标，避免只提取到「减脂」而丢掉「三分化」。
    # 例如「我要减脂，给我安排训练计划，要求三分化」→「减脂三分化」。
    type_modifiers = ("三分化", "五分化", "全身训练", "上下肢", "推拉腿",
                      "力量举", "马拉松", "半马", "体测")
    for mod in type_modifiers:
        if mod in msg and mod not in goal:
            goal = goal + mod
    # 体测类目标：保留关键数字指标，如「1km」「3分30秒」「3:30」「330"
    if "体测" in goal or "跑步" in goal or "跑" in goal:
        for metric in ("1km", "3km", "5km", "10km", "800米", "1000米"):
            if metric in msg and metric not in goal:
                goal = goal + metric
    return goal


def _handle_goal_change(msg: str, goal: str) -> dict:
    """处理训练目标变更：写画像、生成计划、设为待确认、提示用户应用。

    目标变更类消息（我要/我想/目标换成…）会走到这里，而不是只落记忆。
    这样左侧「计划」模块会立即出现待确认卡片，聊天里也有即时反馈。
    """
    prev = _read_active_goal()
    _record_goal(goal)
    try:
        # 目标变更也视为健身咨询：交给 coach（谭成义）直答，不再多 Agent 编排
        out = _coach_answer(msg)
        # 教练给出的方案写入「计划」模块待确认；降级/错误文本不入库
        if _stage_plan(goal, out):
            out = _append_plan_prompt(out, goal, goal)
        else:
            out = (
                out + "\n\n⚠️ 这次的回复没能整理成计划，**未写入**计划模块；"
                f"可以回复「帮我生成{goal}计划」重试。"
            )
        if prev and prev != goal:
            out = (
                f"📝 已将原目标「{prev}」保留到历史画像，当前目标更新为「{goal}」。\n\n"
                + out
            )
    except Exception as e:
        out = (
            f"📌 已记录你的新训练目标「{goal}」。\n"
            f"教练生成建议时出错：{e}。你可以说「帮我生成{goal}计划」再试。"
        )
    memory.append_session("assistant", out)
    return {"agent": "coach", "output": out, "metadata": {}}


def _record_goal(goal: str) -> None:
    """把新训练目标写入 USER 长期记忆：保留历史目标，只更新当前目标。

    旧『当前训练目标』会降级为『历史训练目标』，避免用户说「我要体测」时
    之前的「减脂」目标被直接覆盖、无迹可寻。
    """
    entries = memory.list_store("user") or []
    new_entries: list[str] = []
    old_current: str | None = None
    for e in entries:
        if e.startswith("当前训练目标："):
            old_current = e
            continue
        # 兼容旧格式：旧版直接写「训练目标：XXX」，全部迁移到当前/历史机制
        if e.startswith("训练目标："):
            continue
        new_entries.append(e)
    if old_current:
        old_goal = old_current[len("当前训练目标："):].strip()
        if old_goal and old_goal != goal:
            hist = f"历史训练目标：{old_goal}"
            if hist not in new_entries:
                new_entries.append(hist)
    new_entry = f"当前训练目标：{goal}"
    if new_entry not in new_entries:
        new_entries.append(new_entry)
    # 交给 memory 模块整套替换（SQLite 唯一真源）。旧实现是拿 file_lock 直接读改写
    # USER.md——迁到 SQLite 后那个文件已不是真源，直写它会写进一个只读视图里。
    memory.replace_all("user", new_entries)


def _append_goal_prompt(text: str, goal: str) -> str:
    """在回复末尾追加『是否据此更新计划』的询问。"""
    note = (
        f"\n\n📌 已记录你的新训练目标「{goal}」到长期记忆。"
        f"要我据此重新编排一份训练计划并更新到「计划」模块吗？（回复「更新计划」即可）"
    )
    return (text or "") + note


def _append_plan_prompt(text: str, goal: str, plan_name: str) -> str:
    """在生成计划后，询问用户是替换当前计划还是加入为第二方案。"""
    note = (
        f"\n\n📌 已记录你的新训练目标「{goal}」，并已生成「{plan_name}」暂存为待确认。"
        f"回复「替换当前计划」即可覆盖左侧「计划」模块；"
        f"回复「加入第二方案」则保留旧计划，把它作为可选方案加入。"
    )
    return (text or "") + note


def _detect_plan_action(msg: str):
    """识别用户对pending计划的应用意图：replace（替换当前） / add（加入第二方案）。"""
    m = msg.strip()
    replace_kw = (
        "替换当前计划", "覆盖当前计划", "替代当前计划", "替换掉之前的",
        "用新的替换", "替换旧的", "覆盖旧的", "更新计划",
    )
    add_kw = (
        "加入第二方案", "作为第二方案", "第二方案", "方案二",
        "新增方案", "添加为备选", "保留旧计划", "作为备选",
        "加入备选", "添加到方案",
    )
    if any(k in m for k in replace_kw):
        return "replace"
    if any(k in m for k in add_kw):
        return "add"
    return None


def _is_plan_generate_intent(msg: str) -> bool:
    """用户明确请求生成/更新训练计划（且无待确认计划时走此分支）。"""
    m = msg.strip()
    kw = (
        "生成计划", "更新计划", "重新编排计划", "给我计划",
        "我要新计划", "重新生成计划", "来一份计划",
    )
    return any(k in m for k in kw)


def _current_goal_from_message(msg: str) -> str:
    """从「生成计划」类消息里提取目标，如「生成减脂三分化计划」。"""
    # 先尝试完整目标句
    m = re.search(
        r"(?:生成|更新|重新编排|给我|我要|来一份)\s*(.+?)\s*(?:计划|方案|安排)?$",
        msg.strip(),
    )
    if m:
        g = m.group(1).strip()
        # 去掉一些前缀
        for pre in ("我的", "一份", "一个"):
            if g.startswith(pre):
                g = g[len(pre):]
        if len(g) >= 2:
            return g
    return _detect_goal(msg)


def _read_active_goal() -> str:
    """从长期记忆或当前计划中读取用户最新训练目标。"""
    # 优先 USER.md 中的当前训练目标
    for entry in memory.list_store("user") or []:
        if entry.startswith("当前训练目标："):
            return entry.replace("当前训练目标：", "").strip()
        # 兼容旧格式
        if entry.startswith("训练目标："):
            return entry.replace("训练目标：", "").strip()
    # 其次当前激活计划
    p = plan_store.active_plan()
    if p and p.get("goal"):
        return p["goal"]
    return "减脂"
