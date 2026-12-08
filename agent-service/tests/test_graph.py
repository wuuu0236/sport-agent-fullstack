"""轻量三 Agent 协作图（src/graph.py）回归测试。

验证核心不变量：
  1. 低风险直答快路径：0 工具、跳过评审、不发多余时间轴事件；
  2. 并行 Tool Calling：同一轮多工具同时 emit agent_start，Barrier 证明真实并发执行；
  3. Planner Agent-as-Tool 快路径：Planner 产出直接进入独立评审，省掉 Coach 复述调用；
  4. 确定性安全门控：Planner / 康复红线 / ACWR 过载 / 深度模式必触发 Reviewer；
  5. 评审三层防线：PASS 直出、ISSUES 仅重写一次、重写失败不丢评审意见、
     review_unavailable 诚实标注不冒充通过；
  6. 暂存区收尾：有 staged 记录时必发 pending_commit 事件并附注。
"""
import threading
import pytest

from src import config, graph as graph_mod, memory
from src.graph import GraphBackend, _review_failed, _review_verdict, run_orchestration, should_review

STUB_PLAN = (
    "本周训练概览：共完成 4 次训练，累计跑量 23.5 km，平均配速 5:42 分/km，"
    "力量训练 2 次。数据显示跑量比上周增加 12%，ACWR 为 1.15（安全区）。"
    "建议下周把间歇课挪到周二，下周目标跑量 25 km，维持核心与股四头激活。"
)


@pytest.fixture(autouse=True)
def _iso_env(tmp_path, monkeypatch):
    """隔离记忆库与暂存库，避免测试触碰真实 data/ 目录。"""
    monkeypatch.setattr(config.CONFIG, "MEMORY_DIR", tmp_path)
    monkeypatch.setattr(config.CONFIG, "MEMORY_DB", tmp_path / "memory.db")
    monkeypatch.setattr(config.CONFIG, "USER_FILE", tmp_path / "USER.md")
    monkeypatch.setattr(config.CONFIG, "MEMORY_FILE", tmp_path / "MEMORY.md")
    monkeypatch.setattr(config.CONFIG, "SESSION_FILE", tmp_path / "session.json")
    monkeypatch.setattr(memory, "_initialized", False)

    class _EmptyStore:
        def staged(self):
            return []

    monkeypatch.setattr(graph_mod, "SportStore", _EmptyStore)


class StubBackend(GraphBackend):
    """离线可编程后端：精确控制 Coach 返回、工具结果、评审与重写。"""

    def __init__(
        self,
        coach_turns,
        tool_results=None,
        review_result=("PASS 全部通过", "stub-reviewer", False),
        rewrite_result=None,
        review_exc=None,
        rewrite_exc=None,
    ):
        self.coach_turns = list(coach_turns)
        self.tool_results = tool_results or {}
        self.review_result = review_result
        self.rewrite_result = rewrite_result
        self.review_exc = review_exc
        self.rewrite_exc = rewrite_exc
        self.coach_calls = 0
        self.tool_calls_seen = []
        self.review_calls = 0
        self.rewrite_calls = 0
        self.staged_plans = []

    def call_coach(self, messages, tools, force_deep=False):
        idx = min(self.coach_calls, len(self.coach_turns) - 1)
        self.coach_calls += 1
        return self.coach_turns[idx]

    def run_tool(self, name, arguments, ctx):
        self.tool_calls_seen.append((name, arguments))
        if callable(self.tool_results):
            return self.tool_results(name, arguments, ctx)
        return self.tool_results.get(name, {
            "ok": True,
            "tool": name,
            "ui_agent": "analyst",
            "output": f"{name} 实测结果",
            "meta": {},
        })

    def review(self, task, draft, upstream):
        self.review_calls += 1
        if self.review_exc:
            raise self.review_exc
        return self.review_result

    def rewrite(self, author, task, draft, review_text):
        self.rewrite_calls += 1
        if self.rewrite_exc:
            raise self.rewrite_exc
        return self.rewrite_result if self.rewrite_result is not None else f"【已修正】{draft}"

    def stage_plan(self, goal, content):
        self.staged_plans.append((goal, content))
        return True


class TestFastPathAndTools:
    def test_simple_qa_skips_tools_and_review(self):
        backend = StubBackend([
            {"content": "卧推记住一句话：想肘别想手，沉肩再推。", "tool_calls": [], "degraded": False, "mock": False}
        ])
        events = []
        out, _ = run_orchestration("卧推怎么找胸肌发力感", emit=events.append, backend=backend)

        assert "想肘别想手" in out
        assert backend.coach_calls == 1
        assert backend.review_calls == 0
        # 简单直答不发 agent_start，前端不会弹出多余的协作卡片
        assert [e["type"] for e in events] == ["start", "complete"]
        assert events[-1]["agent"] == "coach"
        assert events[-1]["final"] is True

    def test_parallel_tools_really_run_concurrently_and_emit_starts_together(self):
        barrier = threading.Barrier(2, timeout=3.0)

        def parallel_exec(name, args, ctx):
            barrier.wait()
            return {
                "ok": True,
                "tool": name,
                "ui_agent": "analyst" if name == "query_runs" else "searcher",
                "output": f"{name}:{args}",
                "meta": {},
            }

        backend = StubBackend(
            coach_turns=[
                {
                    "content": "",
                    "tool_calls": [
                        {"id": "tc1", "name": "query_runs", "arguments": {"start_date": "2026-11-01"}},
                        {"id": "tc2", "name": "web_search", "arguments": {"query": "半马配速策略"}},
                    ],
                },
                {"content": "结合你11月跑量和配速策略，结论如下。", "tool_calls": []},
            ],
            tool_results=parallel_exec,
        )
        events = []
        out, _ = run_orchestration("对比11月跑量并查半马配速策略", emit=events.append, backend=backend)

        assert "结论如下" in out
        assert backend.coach_calls == 2
        assert backend.review_calls == 0  # 低风险对比不付评审延迟税
        # 本批两个 agent_start 全部早于第一个 agent_done（前端两节点同时亮）
        starts = [i for i, e in enumerate(events) if e["type"] == "agent_start"]
        first_done = min(i for i, e in enumerate(events) if e["type"] == "agent_done")
        assert len(starts) == 2 and max(starts) < first_done

    def test_pending_commit_emitted_after_staging_workout(self, monkeypatch):
        class _StagedStore:
            def staged(self):
                return [{"_staged_id": "st_1", "distance_km": 6.0}]

        monkeypatch.setattr(graph_mod, "SportStore", _StagedStore)
        backend = StubBackend([{"content": "已帮你放进暂存区，确认一下就能入库。", "tool_calls": []}])
        events = []
        out, _ = run_orchestration("记一次6公里跑步", emit=events.append, backend=backend)

        assert events[-1]["type"] == "pending_commit"
        assert events[-1]["count"] == 1
        assert "等待确认后入库" in out


class TestPlannerAndSafetyGate:
    def test_planner_fast_path_goes_straight_to_reviewer(self):
        backend = StubBackend(
            coach_turns=[
                {
                    "content": "",
                    "tool_calls": [
                        {"id": "tc_plan", "name": "delegate_to_planner", "arguments": {"task": "生成本周周报"}},
                    ],
                },
                # 不应该再回来调第二次 Coach 复述长周报
                {"content": "不应该走到这里", "tool_calls": []},
            ],
            tool_results={
                "delegate_to_planner": {
                    "ok": True,
                    "tool": "delegate_to_planner",
                    "ui_agent": "planner",
                    "output": STUB_PLAN,
                    "meta": {"used_planner": True},
                }
            },
        )
        events = []
        out, _ = run_orchestration("帮我生成本周训练周报", emit=events.append, backend=backend)

        assert out == STUB_PLAN
        assert backend.coach_calls == 1
        assert backend.review_calls == 1
        types = [(e["type"], e.get("agent")) for e in events]
        assert ("agent_start", "planner") in types
        assert ("agent_start", "reviewer") in types
        assert events[-1]["agent"] == "planner"

    def test_high_acwr_or_pain_forces_reviewer(self):
        # 即使没用 Planner、也没开深度模式，高 ACWR 信号也必触发安全评审
        backend = StubBackend(
            coach_turns=[
                {
                    "content": "",
                    "tool_calls": [{"id": "tc_load", "name": "get_load_metrics", "arguments": {}}],
                },
                {"content": "你最近负荷拉太猛了，这周先减量休息。", "tool_calls": []},
            ],
            tool_results={
                "get_load_metrics": {
                    "ok": True,
                    "tool": "get_load_metrics",
                    "ui_agent": "analyst",
                    "output": "ACWR 1.68 高危",
                    "meta": {"acwr_risk": "high", "safety_trigger": True},
                }
            },
        )
        events = []
        run_orchestration("看看我最近跑量合不合理", emit=events.append, backend=backend)
        assert backend.review_calls == 1
        assert any(e.get("agent") == "reviewer" for e in events)

    def test_force_deep_always_triggers_reviewer(self):
        backend = StubBackend([
            {"content": "这是一份详细的训练评估建议，包含动作要点与恢复安排。", "tool_calls": []}
        ])
        run_orchestration("今天怎么练背", backend=backend, force_deep=True)
        assert backend.review_calls == 1

    def test_should_review_conditions(self):
        assert should_review({"task": "怎么练胸", "draft": "沉肩再推"}) is False
        assert should_review({"task": "膝盖疼还能跑吗", "draft": "先减量观察"}) is True
        assert should_review({"task": "怎么练胸", "draft": "沉肩再推", "used_planner": True}) is True
        assert should_review({"task": "怎么练胸", "draft": "沉肩再推", "safety_trigger": True}) is True
        assert should_review({"task": "怎么练胸", "draft": "沉肩再推", "force_deep": True}) is True


class TestReviewAndRewriteGuardrails:
    def test_issues_triggers_single_rewrite_with_rewrite_event(self):
        backend = StubBackend(
            coach_turns=[{"content": STUB_PLAN, "tool_calls": []}],
            review_result=("ISSUES\n[NG] 用户适配：忽略了用户膝盖伤史，需替换深蹲", "gpt-critic", False),
            rewrite_result="【已修正：已把杠铃深蹲替换为靠墙静蹲与臀桥】" + STUB_PLAN,
        )
        events = []
        out, _ = run_orchestration("膝盖疼帮我调整训练", emit=events.append, backend=backend)

        assert backend.review_calls == 1
        assert backend.rewrite_calls == 1
        assert "靠墙静蹲" in out
        rewrite_events = [e for e in events if e.get("rewrite") is True]
        assert len(rewrite_events) == 2  # agent_start + agent_done

    def test_rewrite_failure_preserves_review_issues_as_warning(self):
        backend = StubBackend(
            coach_turns=[{"content": STUB_PLAN, "tool_calls": []}],
            review_result=("ISSUES\n[NG] 安全红线：遗漏就医红线提示", "critic", False),
            rewrite_result="（模型本次未生成内容）",  # 重写失败
        )
        events = []
        out, _ = run_orchestration("膝盖疼怎么办", emit=events.append, backend=backend)

        assert "评审提示（本轮未修复" in out
        assert "遗漏就医红线提示" in out
        assert any(e["type"] == "agent_error" and e.get("rewrite") for e in events)

    def test_review_unavailable_never_pretends_to_pass(self):
        backend = StubBackend(
            coach_turns=[{"content": STUB_PLAN, "tool_calls": []}],
            review_result=("（LLM 暂时不可用，已降级）", "critic", True),
        )
        events = []
        out, _ = run_orchestration("膝盖疼怎么办", emit=events.append, backend=backend)

        assert backend.rewrite_calls == 0
        assert "未完成质量评审" in out
        assert any(e.get("review_unavailable") is True for e in events)

    def test_review_exception_marks_unavailable_and_continues(self):
        backend = StubBackend(
            coach_turns=[{"content": STUB_PLAN, "tool_calls": []}],
            review_exc=RuntimeError("critic timeout"),
        )
        events = []
        out, _ = run_orchestration("膝盖疼怎么办", emit=events.append, backend=backend)

        assert "未完成质量评审" in out
        assert any(e["type"] == "agent_error" and e.get("agent") == "reviewer" for e in events)

    def test_verdict_helpers_contract(self):
        assert _review_verdict("PASS 没问题") == "pass"
        assert _review_verdict("**ISSUES**\n- 有问题") == "issues"
        assert _review_verdict("（LLM 暂时不可用，已降级）") == "unavailable"
        assert _review_failed("ISSUES\n错") is True
        assert _review_failed("PASS") is False
        assert _review_failed("（LLM 暂时不可用，已降级）") is False


class TestReviewedPlanAutoStaging:
    def test_reviewed_training_plan_is_auto_staged(self):
        backend = StubBackend(
            coach_turns=[{
                "content": "",
                "tool_calls": [
                    {"id": "tc_p", "name": "delegate_to_planner", "arguments": {"task": "帮我生成减脂三分化计划"}},
                ],
            }],
            tool_results={
                "delegate_to_planner": {
                    "ok": True,
                    "tool": "delegate_to_planner",
                    "ui_agent": "planner",
                    "output": STUB_PLAN,
                    "meta": {"used_planner": True},
                }
            },
        )
        out, meta = run_orchestration("帮我生成减脂三分化计划", backend=backend)
        assert meta["plan_staged"] is True
        assert len(backend.staged_plans) == 1
        assert "减脂" in backend.staged_plans[0][0]
        assert "替换当前计划" in out

    def test_weekly_report_is_not_staged_as_plan(self):
        backend = StubBackend(
            coach_turns=[{
                "content": "",
                "tool_calls": [
                    {"id": "tc_w", "name": "delegate_to_planner", "arguments": {"task": "帮我生成本周训练周报"}},
                ],
            }],
            tool_results={
                "delegate_to_planner": {
                    "ok": True,
                    "tool": "delegate_to_planner",
                    "ui_agent": "planner",
                    "output": STUB_PLAN,
                    "meta": {"used_planner": True},
                }
            },
        )
        _out, meta = run_orchestration("帮我生成本周训练周报", backend=backend)
        assert meta["plan_staged"] is False
        assert backend.staged_plans == []

    def test_unfixed_review_issues_blocks_plan_staging(self):
        backend = StubBackend(
            coach_turns=[{
                "content": "",
                "tool_calls": [
                    {"id": "tc_p", "name": "delegate_to_planner", "arguments": {"task": "排一份4周半马计划"}},
                ],
            }],
            tool_results={
                "delegate_to_planner": {
                    "ok": True,
                    "tool": "delegate_to_planner",
                    "ui_agent": "planner",
                    "output": STUB_PLAN,
                    "meta": {"used_planner": True},
                }
            },
            review_result=("ISSUES\n[NG] 安全红线：未考虑膝伤", "critic", False),
            rewrite_result="（模型本次未生成内容）",  # 重写失败
        )
        _out, meta = run_orchestration("排一份4周半马计划", backend=backend)
        assert meta["plan_staged"] is False
        assert backend.staged_plans == []
