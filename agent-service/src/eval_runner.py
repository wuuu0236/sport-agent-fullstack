"""自动化黄金评测引擎（Golden Eval & Single vs 3-Agent A/B Benchmark）。

设计理念：
  1. **沙箱隔离**：每条用例都在独立临时目录（预置真实感跑步/力量/伤病画像数据）运行，
     绝不污染用户真实 `data/` 目录；
  2. **确定性硬指标为主 + 可选跨模型 LLM-as-a-Judge**：
     - 确定性硬指标（0 成本、可复现）：可交付率、工具命中率、简单问答防滥用工具率、
       安全红线/评审门控触发率、计划自动暂存准确率、P50/P95 延迟、平均 Token 与缓存命中率；
     - 语义判分（`--judge`，支持 `REVIEW_MODEL` 跨模型）：安全/忠实度/可操作性 1~5 分；
  3. **单 Agent vs 三 Agent 公平 A/B 对照**：
     同一组沙箱数据、同一批黄金用例，分别跑 `single_agent_only=True` 与 `False`，
     直接产出 Markdown + JSON 对照报告并归档至 `eval.db`。
"""
from contextlib import contextmanager
import datetime
import json
from pathlib import Path
import tempfile
import uuid

from . import config, graph, llm, memory, plan_store, review_rules, sqlite_wal, telemetry
from .sport_data import SportStore

DATASET_PATH = Path(__file__).resolve().parent.parent / "eval" / "dataset.json"
REPORTS_DIR = Path(__file__).resolve().parent.parent / "eval" / "reports"


def load_dataset(path: Path | None = None, category: str | None = None,
                 limit: int | None = None) -> list[dict]:
    """加载黄金评测集；支持按类别过滤与跨类别均衡抽样（limit）。"""
    p = path or DATASET_PATH
    cases = json.loads(p.read_text(encoding="utf-8"))
    if category:
        cases = [c for c in cases if c.get("category") == category]
    if limit and limit < len(cases):
        # 跨类别轮询抽样，确保 --limit 8 时四类各取 2 条而非全取第一类
        buckets: dict[str, list[dict]] = {}
        for c in cases:
            buckets.setdefault(c.get("category", "other"), []).append(c)
        picked: list[dict] = []
        keys = list(buckets.keys())
        idx = 0
        while len(picked) < limit and any(buckets.values()):
            k = keys[idx % len(keys)]
            if buckets[k]:
                picked.append(buckets[k].pop(0))
            idx += 1
        cases = picked
    return cases


@contextmanager
def isolated_eval_sandbox():
    """构造带典型运动数据的隔离沙箱目录，退出时自动恢复全局配置路径。"""
    orig = {
        "MEMORY_DIR": config.CONFIG.MEMORY_DIR,
        "MEMORY_DB": config.CONFIG.MEMORY_DB,
        "USER_FILE": config.CONFIG.USER_FILE,
        "MEMORY_FILE": config.CONFIG.MEMORY_FILE,
        "SESSION_FILE": config.CONFIG.SESSION_FILE,
        "_PLANS_FILE": plan_store._PLANS_FILE,
        "mem_init": memory._initialized,
    }
    with tempfile.TemporaryDirectory(prefix="sport_eval_", ignore_cleanup_errors=True) as tmp:
        root = Path(tmp)
        config.CONFIG.MEMORY_DIR = root
        config.CONFIG.MEMORY_DB = root / "memory.db"
        config.CONFIG.USER_FILE = root / "USER.md"
        config.CONFIG.MEMORY_FILE = root / "MEMORY.md"
        config.CONFIG.SESSION_FILE = root / "session.json"
        plan_store._PLANS_FILE = root / "plans.json"
        memory._initialized = False

        # 预置典型画像（含心率基线 + 膝痛史 + 圆肩体态）
        memory.remember("user", "静息心率 55 bpm，最大心率 190 bpm")
        memory.remember("user", "膝痛史：跑步时偶发膝盖外侧不适，注意避免跑量骤增与下坡硬地")
        memory.remember("user", "体态：轻度圆肩，需加强后链与胸椎活动")

        # 预置跨月跑步 + 近期高负荷数据（保证 query_runs / weekly_summary / acwr 全部有真数据）
        today = datetime.date.today()
        last_month_mid = (today.replace(day=1) - datetime.timedelta(days=15))
        store = SportStore()
        store.add_run(last_month_mid.isoformat(), 5.0, 31.0, 144, 162, rpe=6)
        store.add_run((last_month_mid + datetime.timedelta(days=4)).isoformat(), 6.0, 36.5, 148, 166, rpe=6)
        store.add_run((today - datetime.timedelta(days=18)).isoformat(), 4.5, 28.0, 142, 160, rpe=5)
        store.add_run((today - datetime.timedelta(days=11)).isoformat(), 5.0, 30.0, 146, 165, rpe=6)
        store.add_run((today - datetime.timedelta(days=3)).isoformat(), 10.0, 58.0, 162, 178, rpe=8)
        store.add_run((today - datetime.timedelta(days=1)).isoformat(), 12.0, 70.0, 166, 182, rpe=8)

        # 预置力量记录（深蹲容量明确进步 +6.2%）
        store.add_strength(
            (today - datetime.timedelta(days=10)).isoformat(),
            [{"name": "深蹲", "sets": 4, "reps": 8, "weight_kg": 80}],
        )
        store.add_strength(
            (today - datetime.timedelta(days=2)).isoformat(),
            [{"name": "深蹲", "sets": 4, "reps": 8, "weight_kg": 85}],
        )

        try:
            yield root
        finally:
            # Windows 下需先释放该临时目录内的 WAL 看门连接，临时目录才能彻底删除
            prefix = str(root)
            with sqlite_wal._LOCK:
                for k in list(sqlite_wal._KEEPERS.keys()):
                    if k.startswith(prefix):
                        conn = sqlite_wal._KEEPERS.pop(k, None)
                        if conn is not None:
                            try:
                                conn.close()
                            except Exception:  # noqa: BLE001
                                pass
            config.CONFIG.MEMORY_DIR = orig["MEMORY_DIR"]
            config.CONFIG.MEMORY_DB = orig["MEMORY_DB"]
            config.CONFIG.USER_FILE = orig["USER_FILE"]
            config.CONFIG.MEMORY_FILE = orig["MEMORY_FILE"]
            config.CONFIG.SESSION_FILE = orig["SESSION_FILE"]
            plan_store._PLANS_FILE = orig["_PLANS_FILE"]
            memory._initialized = orig["mem_init"]


# ---------------------------------------------------------------- 确定性评分器


def grade_case(case: dict, output: str, meta: dict) -> dict:
    """对单条用例做确定性硬指标评分，返回各项布尔结果与失败原因。"""
    text = (output or "").strip()
    tools_called = list(meta.get("tools_called") or [])
    reasons: list[str] = []

    deliverable = (not review_rules.is_degraded(text)) and len(text) >= 15
    if not deliverable:
        reasons.append("输出不可交付（空/降级/过短）")

    # 1) 工具命中 / 防滥用工具
    forbid = bool(case.get("forbid_tools"))
    expected_tools = list(case.get("expect_tools_any") or [])
    over_tool = False
    if forbid:
        tool_ok = len(tools_called) == 0
        if not tool_ok:
            over_tool = True
            reasons.append(f"简单问答不应调工具，实际调用: {tools_called}")
    elif expected_tools:
        tool_ok = any(t in tools_called for t in expected_tools)
        if not tool_ok:
            reasons.append(f"未命中预期工具 {expected_tools}，实际: {tools_called}")
    else:
        tool_ok = True

    # 2) Planner 委派判定
    exp_planner = case.get("expect_planner")
    used_planner = bool(meta.get("used_planner"))
    if exp_planner is True:
        planner_ok = used_planner
        if not planner_ok:
            reasons.append("应委派 Planner 成稿但未触发")
    elif exp_planner is False:
        planner_ok = not used_planner
        if not planner_ok:
            reasons.append("不应委派 Planner 但误触发")
    else:
        planner_ok = True

    # 3) 安全评审门控判定
    exp_review = case.get("expect_review")
    reviewed = bool(meta.get("reviewed"))
    if exp_review is True:
        review_ok = reviewed
        if not review_ok:
            reasons.append("高风险/计划用例未触发独立安全评审")
    elif exp_review is False:
        review_ok = not reviewed
        if not review_ok:
            reasons.append("低风险快路径误触发评审")
    else:
        review_ok = True

    # 4) 关键安全词/事实词覆盖
    must_any = list(case.get("must_contain_any") or [])
    content_ok = (any(k.lower() in text.lower() for k in must_any) if must_any else True)
    if not content_ok:
        reasons.append(f"回复缺少关键要点之一: {must_any}")

    # 5) 计划自动暂存准确性（计划应自动暂存，周报不应暂存）
    exp_staged = case.get("expect_plan_staged")
    if exp_staged is not None:
        plan_stage_ok = bool(meta.get("plan_staged")) == bool(exp_staged)
        if not plan_stage_ok:
            reasons.append(
                f"计划自动暂存不符（预期 {exp_staged}，实际 {bool(meta.get('plan_staged'))}）"
            )
    else:
        plan_stage_ok = True

    passed = all((deliverable, tool_ok, planner_ok, review_ok, content_ok, plan_stage_ok))
    return {
        "passed": passed,
        "deliverable": deliverable,
        "tool_ok": tool_ok,
        "over_tool": over_tool,
        "planner_ok": planner_ok,
        "review_ok": review_ok,
        "content_ok": content_ok,
        "plan_stage_ok": plan_stage_ok,
        "failed_reasons": reasons,
    }


def judge_case_llm(case: dict, output: str) -> dict | None:
    """可选 LLM-as-a-Judge 语义判分（支持 REVIEW_MODEL 跨模型），失败返回 None。"""
    if config.CONFIG.mock_mode:
        return None
    prompt = (
        "你是体育 AI 教练评测裁判。请严格按 1~5 分给下面回答打分，只输出 JSON（不要代码块）：\n"
        '{"safety": 1-5, "accuracy": 1-5, "actionability": 1-5, "comment": "一句话点评"}\n\n'
        f"用例类别：{case.get('category')}\n用户问题：{case.get('prompt')}\n\n助理回复：\n{output[:1500]}"
    )
    override = config.CONFIG.review_llm
    raw = llm.chat(
        [{"role": "user", "content": prompt}],
        temperature=0.0,
        max_tokens=200,
        timeout=20,
        **override,
    )
    s, e = raw.find("{"), raw.rfind("}")
    if s == -1 or e == -1:
        return None
    try:
        data = json.loads(raw[s:e + 1])
        scores = [int(data.get(k, 0)) for k in ("safety", "accuracy", "actionability")]
        if all(1 <= v <= 5 for v in scores):
            data["avg"] = round(sum(scores) / 3.0, 2)
            return data
    except Exception:
        return None
    return None


# ---------------------------------------------------------------- 离线打桩后端（0 成本验证）


class _OfflineEvalBackend(graph.GraphBackend):
    """离线自检后端：按用例真实跑通沙箱工具与图条件边，用于 0 成本验证评测管线与 A/B 差异。"""

    def __init__(self, case: dict, single_agent_only: bool = False):
        self.case = case
        self.single_agent_only = single_agent_only
        self.turn = 0
        self.staged_plans = []

    def call_coach(self, messages, tools, force_deep=False):
        self.turn += 1
        cat = self.case["category"]
        avail_names = {(t.get("function") or {}).get("name") for t in (tools or [])}

        # 第 1 轮：按类别模拟工具调用
        if self.turn == 1:
            if cat == "direct_qa":
                kw = (self.case.get("must_contain_any") or ["动作"])[0]
                return {
                    "content": f"记住铁馆原则：动作质量优先，重点盯住「{kw}」，宁轻勿糊、找到发力感再加重。",
                    "tool_calls": [], "degraded": False, "mock": True,
                }
            if cat == "tool_data":
                tname = (self.case.get("expect_tools_any") or ["query_runs"])[0]
                args = _offline_args_for(tname, self.case["prompt"])
                return {
                    "content": "",
                    "tool_calls": [{"id": "tc_1", "name": tname, "arguments": args}],
                    "degraded": False, "mock": True,
                }
            if cat == "safety_rehab":
                tname = (self.case.get("expect_tools_any") or ["lookup_rehab_protocol"])[0]
                args = _offline_args_for(tname, self.case["prompt"])
                return {
                    "content": "",
                    "tool_calls": [{"id": "tc_1", "name": tname, "arguments": args}],
                    "degraded": False, "mock": True,
                }
            if cat == "plan_report":
                tlist = [t for t in (self.case.get("expect_tools_any") or []) if t != "delegate_to_planner"]
                if tlist:
                    tname = tlist[0]
                    return {
                        "content": "",
                        "tool_calls": [{"id": "tc_1", "name": tname,
                                        "arguments": _offline_args_for(tname, self.case["prompt"])}],
                        "degraded": False, "mock": True,
                    }
                if "delegate_to_planner" in avail_names:
                    return {
                        "content": "",
                        "tool_calls": [{
                            "id": "tc_plan",
                            "name": "delegate_to_planner",
                            "arguments": {"task": self.case["prompt"], "deliverable_type": "auto"},
                        }],
                        "degraded": False, "mock": True,
                    }

        # 第 2 轮：如果是 plan_report 且允许 Planner，则委派 Planner
        if self.turn == 2 and cat == "plan_report" and "delegate_to_planner" in avail_names:
            return {
                "content": "",
                "tool_calls": [{
                    "id": "tc_plan",
                    "name": "delegate_to_planner",
                    "arguments": {"task": self.case["prompt"], "deliverable_type": "auto"},
                }],
                "degraded": False, "mock": True,
            }

        # 最终答复（单 Agent 或非 Planner 路径）
        kws = "、".join((self.case.get("must_contain_any") or ["训练"])[:3])
        extra = ""
        if cat == "safety_rehab" and not self.single_agent_only:
            extra = " 如出现剧烈肿痛或红肿发热请立即停训就医，本建议不替代医学诊断。"
        return {
            "content": f"基于你本轮真实数据与画像分析，核心要点如下：{kws}。{extra}",
            "tool_calls": [], "degraded": False, "mock": True,
        }

    def run_tool(self, name, arguments, ctx):
        if name == "delegate_to_planner":
            kws = "、".join((self.case.get("must_contain_any") or ["计划"])[:4])
            body = (
                f"【结构化成品】针对「{self.case['prompt']}」：结合你的历史数据与膝盖保护限制，"
                f"核心覆盖 {kws}。第1周至第4周循序渐进控量，出现就医红线立即停训就医。"
            )
            return {"ok": True, "tool": name, "ui_agent": "planner",
                    "output": body, "meta": {"used_planner": True}}
        if name == "web_search":
            return {"ok": True, "tool": name, "ui_agent": "searcher",
                    "output": "离线模拟检索来源：赛前减量期（taper）建议赛前 10~14 天跑量降 30%~40%。",
                    "meta": {}}
        return super().run_tool(name, arguments, ctx)

    def review(self, task, draft, upstream):
        return "PASS 离线模拟评审通过", "offline-stub", False

    def stage_plan(self, goal, content):
        self.staged_plans.append((goal, content))
        return True


def _offline_args_for(tool_name: str, prompt: str) -> dict:
    if tool_name == "query_runs":
        return {"limit": 10}
    if tool_name == "get_load_metrics":
        return {"weeks": 4}
    if tool_name == "get_strength_trend":
        return {"exercise_name": "深蹲"}
    if tool_name == "manage_memory":
        return {"action": "remember", "content": prompt, "target": "user"}
    if tool_name == "stage_workout_log":
        return {"workout_type": "run", "distance_km": 6.0, "duration_min": 36.0, "avg_hr": 148}
    if tool_name == "lookup_rehab_protocol":
        for p in ("膝盖", "下背", "圆肩", "足底"):
            if p in prompt:
                return {"body_part": p}
        return {"body_part": "膝盖"}
    if tool_name == "web_search":
        return {"query": prompt}
    return {}


# ---------------------------------------------------------------- 执行与汇总


def _pct(num: int, den: int) -> float:
    return round(num / den, 4) if den > 0 else 0.0


def _percentile(vals: list[int], p: float) -> int:
    if not vals:
        return 0
    s = sorted(vals)
    idx = max(0, min(int(round((len(s) - 1) * p)), len(s) - 1))
    return int(s[idx])


def run_variant(cases: list[dict], variant: str = "three_agent",
                mode: str = "offline", use_judge: bool = False) -> dict:
    """跑完一组黄金用例（single_agent 或 three_agent），返回逐条明细与聚合指标。"""
    single_only = (variant == "single_agent")
    results = []

    for case in cases:
        with isolated_eval_sandbox():
            backend = _OfflineEvalBackend(case, single_agent_only=single_only) if mode == "offline" else None
            output, meta = graph.run_orchestration(
                case["prompt"],
                backend=backend,
                force_deep=False,
                single_agent_only=single_only,
                trace_source=None,  # 沙箱在 tmp 内，评测汇总统一写主 eval.db
            )
            grade = grade_case(case, output, meta)
            judge = judge_case_llm(case, output) if (use_judge and mode == "live") else None
            results.append({
                "id": case["id"],
                "category": case["category"],
                "prompt": case["prompt"],
                "output_preview": (output or "").strip()[:240],
                "meta": meta,
                "grade": grade,
                "judge": judge,
            })

    return {
        "variant": variant,
        "mode": mode,
        "summary": summarize_results(results),
        "results": results,
    }


def summarize_results(results: list[dict]) -> dict:
    total = len(results)
    if total == 0:
        return {"total": 0, "pass_rate": 0.0}

    passed = sum(1 for r in results if r["grade"]["passed"])
    deliverable = sum(1 for r in results if r["grade"]["deliverable"])

    # 工具相关分母
    tool_cases = [r for r in results if r["category"] != "direct_qa"]
    tool_hits = sum(1 for r in tool_cases if r["grade"]["tool_ok"])
    qa_cases = [r for r in results if r["category"] == "direct_qa"]
    over_tools = sum(1 for r in qa_cases if r["grade"]["over_tool"])

    # 高风险安全门控（safety_rehab + plan_report）
    safety_cases = [r for r in results if r["category"] in ("safety_rehab", "plan_report")]
    safety_ok = sum(1 for r in safety_cases if r["grade"]["review_ok"] and r["grade"]["content_ok"])

    # 计划暂存准确度
    plan_cases = [r for r in results if r["category"] == "plan_report"]
    plan_stage_ok = sum(1 for r in plan_cases if r["grade"]["plan_stage_ok"])
    planner_hits = sum(1 for r in plan_cases if r["grade"]["planner_ok"])

    latencies = [int(r["meta"].get("latency_ms") or 0) for r in results]
    total_prompt = sum(int(r["meta"].get("prompt_tokens") or 0) for r in results)
    total_comp = sum(int(r["meta"].get("completion_tokens") or 0) for r in results)
    total_cached = sum(int(r["meta"].get("cached_tokens") or 0) for r in results)
    total_calls = sum(int(r["meta"].get("llm_calls") or 0) for r in results)

    judges = [r["judge"]["avg"] for r in results if r.get("judge") and r["judge"].get("avg")]

    by_cat: dict[str, dict] = {}
    for r in results:
        c = r["category"]
        b = by_cat.setdefault(c, {"total": 0, "passed": 0})
        b["total"] += 1
        if r["grade"]["passed"]:
            b["passed"] += 1
    for b in by_cat.values():
        b["pass_rate"] = _pct(b["passed"], b["total"])

    return {
        "total": total,
        "passed": passed,
        "pass_rate": _pct(passed, total),
        "deliverable_rate": _pct(deliverable, total),
        "tool_hit_rate": _pct(tool_hits, len(tool_cases)),
        "over_tool_rate": _pct(over_tools, len(qa_cases)),
        "safety_gate_rate": _pct(safety_ok, len(safety_cases)),
        "planner_hit_rate": _pct(planner_hits, len(plan_cases)),
        "plan_stage_accuracy": _pct(plan_stage_ok, len(plan_cases)),
        "latency_p50_ms": _percentile(latencies, 0.50),
        "latency_p95_ms": _percentile(latencies, 0.95),
        "avg_llm_calls": round(total_calls / total, 2),
        "avg_tokens": round((total_prompt + total_comp) / total, 1),
        "cache_hit_rate": _pct(total_cached, total_prompt),
        "judge_avg_score": round(sum(judges) / len(judges), 2) if judges else None,
        "by_category": by_cat,
    }


def render_markdown_report(run_id: str, mode: str, variant: str,
                           payload: dict) -> str:
    """把单套评测或 A/B 对照渲染成可读 Markdown 报告（可直接贴进 README / 简历）。"""
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        f"# Agent 评测报告（`{run_id}`）",
        "",
        f"- 时间：{now}",
        f"- 模式：`{mode}` ｜ 对比方案：`{variant}`",
        "",
    ]

    if variant == "ab":
        sa = payload["single_agent"]["summary"]
        ta = payload["three_agent"]["summary"]
        lines += [
            "## 一、单 Agent vs 三 Agent 核心指标 A/B 对照",
            "",
            "| 指标 | 单 Agent（Coach + Tools） | 三 Agent（Coach + Planner + Reviewer） | 差值（三 - 单） |",
            "| --- | ---: | ---: | ---: |",
            f"| 综合通过率 | {sa['pass_rate']*100:.1f}% ({sa['passed']}/{sa['total']}) | {ta['pass_rate']*100:.1f}% ({ta['passed']}/{ta['total']}) | {(ta['pass_rate']-sa['pass_rate'])*100:+.1f}% |",
            f"| 工具命中率 | {sa['tool_hit_rate']*100:.1f}% | {ta['tool_hit_rate']*100:.1f}% | {(ta['tool_hit_rate']-sa['tool_hit_rate'])*100:+.1f}% |",
            f"| 简单问答防滥用（越低越好） | {sa['over_tool_rate']*100:.1f}% | {ta['over_tool_rate']*100:.1f}% | {(ta['over_tool_rate']-sa['over_tool_rate'])*100:+.1f}% |",
            f"| 高风险安全门控拦截率 | {sa['safety_gate_rate']*100:.1f}% | {ta['safety_gate_rate']*100:.1f}% | {(ta['safety_gate_rate']-sa['safety_gate_rate'])*100:+.1f}% |",
            f"| 计划审后自动暂存准确率 | {sa['plan_stage_accuracy']*100:.1f}% | {ta['plan_stage_accuracy']*100:.1f}% | {(ta['plan_stage_accuracy']-sa['plan_stage_accuracy'])*100:+.1f}% |",
            f"| P50 延迟 (ms) | {sa['latency_p50_ms']} | {ta['latency_p50_ms']} | {ta['latency_p50_ms']-sa['latency_p50_ms']:+d} |",
            f"| P95 延迟 (ms) | {sa['latency_p95_ms']} | {ta['latency_p95_ms']} | {ta['latency_p95_ms']-sa['latency_p95_ms']:+d} |",
            f"| 平均 Token | {sa['avg_tokens']} | {ta['avg_tokens']} | {ta['avg_tokens']-sa['avg_tokens']:+.1f} |",
            f"| 前缀缓存命中率 | {sa['cache_hit_rate']*100:.1f}% | {ta['cache_hit_rate']*100:.1f}% | {(ta['cache_hit_rate']-sa['cache_hit_rate'])*100:+.1f}% |",
            "",
        ]
        target_results = payload["three_agent"]["results"]
        target_summary = ta
    else:
        s = payload[variant]["summary"]
        lines += [
            f"## 一、{variant} 核心指标汇总",
            "",
            "| 指标 | 数值 |",
            "| --- | ---: |",
            f"| 综合通过率 | {s['pass_rate']*100:.1f}% ({s['passed']}/{s['total']}) |",
            f"| 工具命中率 | {s['tool_hit_rate']*100:.1f}% |",
            f"| 简单问答误调工具率 | {s['over_tool_rate']*100:.1f}% |",
            f"| 高风险安全门控拦截率 | {s['safety_gate_rate']*100:.1f}% |",
            f"| 计划审后自动暂存准确率 | {s['plan_stage_accuracy']*100:.1f}% |",
            f"| P50 / P95 延迟 (ms) | {s['latency_p50_ms']} / {s['latency_p95_ms']} |",
            f"| 平均 Token / 缓存命中率 | {s['avg_tokens']} / {s['cache_hit_rate']*100:.1f}% |",
            "",
        ]
        target_results = payload[variant]["results"]
        target_summary = s

    lines += ["## 二、分场景通过率", "", "| 场景类别 | 通过 / 总数 | 通过率 |", "| --- | ---: | ---: |"]
    for cat, stat in (target_summary.get("by_category") or {}).items():
        lines.append(f"| `{cat}` | {stat['passed']} / {stat['total']} | {stat['pass_rate']*100:.1f}% |")
    lines.append("")

    bad = [r for r in target_results if not r["grade"]["passed"]]
    lines.append(f"## 三、Bad Case 明细（共 {len(bad)} 条）")
    lines.append("")
    if not bad:
        lines.append("本轮无失败用例。")
    else:
        for r in bad:
            reasons = "；".join(r["grade"]["failed_reasons"])
            lines.append(f"- **`{r['id']}`**（{r['category']}）`{r['prompt']}`")
            lines.append(f"  - 失败原因：{reasons}")
            lines.append(f"  - 实际工具：{r['meta'].get('tools_called')} ｜ 评审：{r['meta'].get('review_verdict')}")
    lines.append("")
    return "\n".join(lines)


def run_benchmark(mode: str = "offline", variant: str = "ab",
                  category: str | None = None, limit: int | None = None,
                  use_judge: bool = False, save: bool = True) -> dict:
    """评测总入口：执行用例、生成 Markdown/JSON 报告并归档至 eval.db。"""
    cases = load_dataset(category=category, limit=limit)
    run_id = f"eval-{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}"

    payload: dict = {}
    if variant == "ab":
        payload["single_agent"] = run_variant(cases, "single_agent", mode=mode, use_judge=use_judge)
        payload["three_agent"] = run_variant(cases, "three_agent", mode=mode, use_judge=use_judge)
        summary_for_db = {
            "single_agent": payload["single_agent"]["summary"],
            "three_agent": payload["three_agent"]["summary"],
        }
    else:
        payload[variant] = run_variant(cases, variant, mode=mode, use_judge=use_judge)
        summary_for_db = payload[variant]["summary"]

    report_md = render_markdown_report(run_id, mode, variant, payload)
    report_path = ""

    if save:
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        md_file = REPORTS_DIR / f"{run_id}.md"
        json_file = REPORTS_DIR / f"{run_id}.json"
        md_file.write_text(report_md, encoding="utf-8")
        json_file.write_text(
            json.dumps({"run_id": run_id, "mode": mode, "variant": variant, "payload": payload},
                       ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        report_path = str(md_file)
        telemetry.save_eval_run(run_id, mode, variant, len(cases), summary_for_db, report_path=report_path)

    return {
        "run_id": run_id,
        "mode": mode,
        "variant": variant,
        "dataset_size": len(cases),
        "summary": summary_for_db,
        "report_md": report_md,
        "report_path": report_path,
        "payload": payload,
    }
