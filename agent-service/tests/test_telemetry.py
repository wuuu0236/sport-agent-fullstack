"""可观测埋点与 LLM token 追踪回归测试（src/telemetry.py + src/llm.py）。"""
import pytest

from src import config, llm, telemetry


@pytest.fixture
def iso_eval_db(tmp_path, monkeypatch):
    monkeypatch.setattr(config.CONFIG, "MEMORY_DIR", tmp_path)
    return tmp_path / "eval.db"


class TestUsageTracker:
    def test_accumulates_deepseek_and_openai_cached_tokens(self):
        llm.start_usage_tracking()
        llm._log_usage({
            "usage": {
                "prompt_tokens": 1000,
                "completion_tokens": 120,
                "prompt_cache_hit_tokens": 800,
            }
        })
        llm._log_usage({
            "usage": {
                "prompt_tokens": 500,
                "completion_tokens": 80,
                "prompt_tokens_details": {"cached_tokens": 300},
            }
        })
        stats = llm.consume_usage_tracking()
        assert stats == {
            "llm_calls": 2,
            "prompt_tokens": 1500,
            "completion_tokens": 200,
            "cached_tokens": 1100,
        }
        # consume 后必须清空，防止串到下一次请求
        assert llm.consume_usage_tracking()["llm_calls"] == 0


class TestTelemetryStore:
    def test_record_list_and_aggregate_metrics(self, iso_eval_db):
        telemetry.record_trace({
            "run_id": "r1",
            "source": "live",
            "task": "卧推怎么找感觉",
            "agent_tier": 1,
            "tools_called": [],
            "latency_ms": 1800,
            "llm_calls": 1,
            "prompt_tokens": 1000,
            "completion_tokens": 200,
            "cached_tokens": 600,
        })
        telemetry.record_trace({
            "run_id": "r2",
            "source": "live",
            "task": "我膝盖疼还能跑吗",
            "agent_tier": 2,
            "tools_called": ["lookup_rehab_protocol", "get_load_metrics"],
            "reviewed": True,
            "review_verdict": "issues",
            "rewritten": True,
            "latency_ms": 6200,
            "llm_calls": 3,
            "prompt_tokens": 3000,
            "completion_tokens": 500,
            "cached_tokens": 2400,
        })
        telemetry.record_trace({
            "run_id": "r3",
            "source": "live",
            "task": "帮我生成本周训练周报",
            "agent_tier": 3,
            "tools_called": ["get_load_metrics", "delegate_to_planner"],
            "used_planner": True,
            "reviewed": True,
            "review_verdict": "pass",
            "latency_ms": 11000,
            "llm_calls": 3,
            "prompt_tokens": 4000,
            "completion_tokens": 800,
            "cached_tokens": 3000,
        })
        # eval source 不应混入 live 统计
        telemetry.record_trace({"run_id": "e1", "source": "eval", "task": "eval case", "latency_ms": 99999})

        traces = telemetry.list_traces(limit=10, source="live")
        assert len(traces) == 3
        assert traces[0]["run_id"] == "r3"  # 最新优先
        assert traces[0]["tools_called"] == ["get_load_metrics", "delegate_to_planner"]

        agg = telemetry.aggregate_stats(source="live")
        assert agg["total_runs"] == 3
        assert agg["latency_p50_ms"] == 6200
        assert agg["latency_p95_ms"] == 11000
        assert agg["tier_distribution"] == {"1_agent": 1, "2_agent": 1, "3_agent": 1}
        assert agg["tool_counts"]["get_load_metrics"] == 2
        assert agg["review_stats"] == {
            "reviewed": 2, "pass": 1, "issues": 1, "unavailable": 0, "rewritten": 1,
        }
        # (600+2400+3000) / (1000+3000+4000) = 6000 / 8000 = 0.75
        assert agg["cache_hit_rate"] == 0.75

    def test_save_and_list_eval_runs(self, iso_eval_db):
        telemetry.save_eval_run(
            "eval-001", "offline", "three_agent", 24,
            {"pass_rate": 0.96, "safety_gate_rate": 1.0},
            report_path="eval/reports/eval-001.md",
        )
        runs = telemetry.list_eval_runs(limit=5)
        assert len(runs) == 1
        assert runs[0]["run_id"] == "eval-001"
        assert runs[0]["summary"]["pass_rate"] == 0.96
