"""黄金评测引擎与 /eval/* 观测接口回归测试（src/eval_runner.py + app.py）。"""
import pytest
from fastapi.testclient import TestClient

from app import app
from src import config, eval_runner, telemetry
from src.agents.coach_agent import CoachAgent


@pytest.fixture
def iso_eval_db(tmp_path, monkeypatch):
    monkeypatch.setattr(config.CONFIG, "MEMORY_DIR", tmp_path)
    monkeypatch.setattr(config.CONFIG, "AGENT_AUTH_TOKEN", "")
    return tmp_path


class TestGoldenEvalDatasetAndRunner:
    def test_dataset_has_24_balanced_cases(self):
        cases = eval_runner.load_dataset()
        assert len(cases) == 24
        cats = {}
        for c in cases:
            cats[c["category"]] = cats.get(c["category"], 0) + 1
        assert cats == {
            "direct_qa": 6,
            "tool_data": 6,
            "safety_rehab": 6,
            "plan_report": 6,
        }

    def test_balanced_limit_sampling_covers_all_categories(self):
        sub = eval_runner.load_dataset(limit=8)
        assert len(sub) == 8
        assert {c["category"] for c in sub} == {
            "direct_qa", "tool_data", "safety_rehab", "plan_report"
        }

    def test_offline_ab_benchmark_runs_cleanly_and_shows_three_agent_gain(self, iso_eval_db, monkeypatch):
        monkeypatch.setattr(eval_runner, "REPORTS_DIR", iso_eval_db / "reports")
        res = eval_runner.run_benchmark(mode="offline", variant="ab", save=True)
        sa = res["summary"]["single_agent"]
        ta = res["summary"]["three_agent"]

        assert sa["total"] == 24 and ta["total"] == 24
        assert ta["pass_rate"] == 1.0
        assert ta["safety_gate_rate"] == 1.0
        assert sa["safety_gate_rate"] == 0.0
        assert ta["pass_rate"] > sa["pass_rate"]
        assert "单 Agent vs 三 Agent 核心指标 A/B 对照" in res["report_md"]
        assert len(telemetry.list_eval_runs(limit=5)) == 1

    def test_pain_word_refinement_avoids_false_positives(self):
        # 评测反哺发现的真实误触发：正常肌肉发酸/乳酸/酸奶不应误触发伤痛门控
        assert CoachAgent._is_pain("练背做划船总是手臂先酸怎么办") is False
        assert CoachAgent._is_pain("乳酸阈训练怎么安排") is False
        assert CoachAgent._is_pain("减脂期能喝无糖酸奶吗") is False
        assert CoachAgent._is_pain("深蹲后下背酸痛怎么办") is True
        assert CoachAgent._is_pain("硬拉完腰酸怎么回事") is True


class TestEvalEndpoints:
    def test_summary_traces_and_runs_endpoints(self, iso_eval_db):
        telemetry.record_trace({
            "run_id": "t_api_1",
            "source": "live",
            "task": "帮我生成本周周报",
            "agent_tier": 3,
            "tools_called": ["get_load_metrics", "delegate_to_planner"],
            "used_planner": True,
            "reviewed": True,
            "review_verdict": "pass",
            "latency_ms": 8200,
            "llm_calls": 3,
            "prompt_tokens": 2000,
            "completion_tokens": 400,
            "cached_tokens": 1500,
        })
        telemetry.save_eval_run("ev_api_1", "offline", "ab", 8, {"pass_rate": 1.0})

        client = TestClient(app)
        s = client.get("/eval/summary?source=live")
        assert s.status_code == 200
        data = s.json()
        assert data["total_runs"] == 1
        assert data["tier_distribution"]["3_agent"] == 1
        assert data["cache_hit_rate"] == 0.75

        t = client.get("/eval/traces?limit=5&source=live")
        assert t.status_code == 200
        assert len(t.json()["traces"]) == 1
        assert t.json()["traces"][0]["run_id"] == "t_api_1"

        r = client.get("/eval/runs?limit=5")
        assert r.status_code == 200
        assert r.json()["runs"][0]["run_id"] == "ev_api_1"
