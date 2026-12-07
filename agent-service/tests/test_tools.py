"""强类型工具箱（src/tools.py）回归测试。

验证重点：
  1. query_runs 真正按起止日期过滤（解决旧 analyst_agent 忽略时间范围只查 runs[-1] 的硬伤）；
  2. get_load_metrics 激活 sport_data 的周聚合 / 周环比 / ACWR，高负荷时置 safety_trigger；
  3. lookup_rehab_protocol 命中确定性红线并置 safety_trigger；
  4. stage_workout_log 只进暂存区 staged.db，不污染正式训练库；
  5. delegate_to_planner 无损传入本轮已采集数据并置 used_planner=True。
"""
import datetime
import pytest

from src import config, memory, tools
from src.sport_data import SportStore


@pytest.fixture
def iso_env(tmp_path, monkeypatch):
    monkeypatch.setattr(config.CONFIG, "MEMORY_DIR", tmp_path)
    monkeypatch.setattr(config.CONFIG, "MEMORY_DB", tmp_path / "memory.db")
    monkeypatch.setattr(config.CONFIG, "USER_FILE", tmp_path / "USER.md")
    monkeypatch.setattr(config.CONFIG, "MEMORY_FILE", tmp_path / "MEMORY.md")
    monkeypatch.setattr(config.CONFIG, "SESSION_FILE", tmp_path / "session.json")
    monkeypatch.setattr(memory, "_initialized", False)
    return SportStore()


class TestQueryRuns:
    def test_filters_by_date_range_accurately(self, iso_env):
        store = iso_env
        store.add_run("2026-11-10", 5.0, 30.0, 145, 165, rpe=6)
        store.add_run("2026-12-03", 10.0, 55.0, 155, 175, rpe=7)

        nov = tools.execute_tool("query_runs", {"start_date": "2026-11-01", "end_date": "2026-11-30"})
        dec = tools.execute_tool("query_runs", {"start_date": "2026-12-01", "end_date": "2026-12-31"})

        assert nov["ok"] is True
        assert nov["ui_agent"] == "analyst"
        assert "2026-11-10" in nov["output"] and "5.0km" in nov["output"]
        assert "2026-12-03" not in nov["output"]

        assert "2026-12-03" in dec["output"] and "10.0km" in dec["output"]
        assert "2026-11-10" not in dec["output"]

    def test_empty_date_range_reports_honestly(self, iso_env):
        res = tools.execute_tool("query_runs", {"start_date": "2025-01-01", "end_date": "2025-01-31"})
        assert res["ok"] is True
        assert "没有跑步记录" in res["output"]


class TestLoadMetrics:
    def test_activates_weekly_wow_and_acwr_high_risk_trigger(self, iso_env):
        store = iso_env
        today = datetime.date.today()
        # 前三周很轻，最近 7 天突然猛加量 → 触发高 ACWR（>1.5）
        store.add_run((today - datetime.timedelta(days=20)).isoformat(), 3.0, 20.0, 140, 155)
        store.add_run((today - datetime.timedelta(days=13)).isoformat(), 3.0, 20.0, 140, 155)
        store.add_run((today - datetime.timedelta(days=2)).isoformat(), 15.0, 90.0, 170, 185)
        store.add_run((today - datetime.timedelta(days=1)).isoformat(), 15.0, 90.0, 170, 185)

        res = tools.execute_tool("get_load_metrics", {"weeks": 4})
        assert res["ok"] is True
        assert "ACWR" in res["output"]
        assert "周环比" in res["output"]
        assert res["meta"]["acwr_risk"] in ("high", "elevated")
        assert res["meta"]["safety_trigger"] is True


class TestRehabAndStageAndPlanner:
    def test_rehab_lookup_sets_safety_trigger_and_redlines(self):
        res = tools.execute_tool("lookup_rehab_protocol", {"body_part": "膝盖"})
        assert res["ok"] is True
        assert res["ui_agent"] == "clinician"
        assert "靠墙静蹲" in res["output"]
        assert "就医红线" in res["output"]
        assert res["meta"]["safety_trigger"] is True

    def test_stage_workout_writes_only_to_staging(self, iso_env):
        store = iso_env
        res = tools.execute_tool("stage_workout_log", {
            "workout_type": "run",
            "distance_km": 6.5,
            "duration_min": 38,
            "avg_hr": 148,
        })
        assert res["ok"] is True
        assert res["ui_agent"] == "recorder"
        assert res["meta"]["staged"] is True
        assert len(store.staged()) == 1
        assert len(store.runs()) == 0  # 绝不直接污染正式库

    def test_delegate_to_planner_receives_lossless_context(self, monkeypatch):
        captured = {}

        class FakePlanner:
            def handle(self, inp, ctx=None):
                captured["input"] = inp
                captured["ctx"] = ctx
                return "完整周报正文"

        monkeypatch.setattr(tools, "get_agent", lambda name: FakePlanner())
        long_data = "实测数据_" + "X" * 900  # 远超旧实现的 400 字截断上限
        res = tools.execute_tool(
            "delegate_to_planner",
            {"task": "帮我生成本周训练周报", "deliverable_type": "weekly", "context_summary": "跑了2次"},
            ctx={"task": "帮我生成本周训练周报", "tool_outputs": [{"tool": "get_load_metrics", "output": long_data}]},
        )
        assert res["ok"] is True
        assert res["ui_agent"] == "planner"
        assert res["meta"]["used_planner"] is True
        assert long_data in captured["input"]  # 零截断！

    def test_unknown_tool_returns_graceful_error(self):
        res = tools.execute_tool("non_existent_tool", {})
        assert res["ok"] is False
        assert "未知工具" in res["output"]
