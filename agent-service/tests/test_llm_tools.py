"""llm.chat_with_tools 单元测试：原生 Tool Calling 参数透传、并行解析与降级。"""
import pytest

from src import config, llm


@pytest.fixture
def real_mode(monkeypatch):
    monkeypatch.setattr(config.CONFIG, "LLM_API_KEY", "test-key")


SAMPLE_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "query_runs",
            "description": "按日期查询跑步记录",
            "parameters": {
                "type": "object",
                "properties": {"start_date": {"type": "string"}},
            },
        },
    }
]


class TestChatWithTools:
    def test_mock_mode_skips_network(self, monkeypatch):
        monkeypatch.setattr(config.CONFIG, "LLM_API_KEY", "")
        res = llm.chat_with_tools([{"role": "user", "content": "hi"}], tools=SAMPLE_TOOLS)
        assert res["mock"] is True
        assert res["degraded"] is False
        assert res["tool_calls"] == []
        assert "MOCK" in res["content"]

    def test_passes_tools_and_timeout(self, real_mode, monkeypatch):
        seen = {}

        def fake_post(url, payload, timeout=60, api_key=None):
            seen["payload"] = payload
            seen["timeout"] = timeout
            return {"choices": [{"message": {"content": "直接回答", "tool_calls": None}}]}

        monkeypatch.setattr(llm, "_post_json", fake_post)
        res = llm.chat_with_tools(
            [{"role": "user", "content": "怎么练胸"}],
            tools=SAMPLE_TOOLS,
            timeout=25,
        )
        assert seen["timeout"] == 25
        assert seen["payload"]["tools"] == SAMPLE_TOOLS
        assert seen["payload"]["tool_choice"] == "auto"
        assert res["content"] == "直接回答"
        assert res["tool_calls"] == []
        assert res["degraded"] is False

    def test_parses_parallel_tool_calls_with_null_content(self, real_mode, monkeypatch):
        def fake_post(url, payload, timeout=60, api_key=None):
            return {
                "choices": [{
                    "message": {
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "tc_1",
                                "type": "function",
                                "function": {
                                    "name": "query_runs",
                                    "arguments": '{"start_date": "2026-11-01"}',
                                },
                            },
                            {
                                "id": "tc_2",
                                "type": "function",
                                "function": {
                                    "name": "get_load_metrics",
                                    "arguments": "{}",
                                },
                            },
                        ],
                    }
                }]
            }

        monkeypatch.setattr(llm, "_post_json", fake_post)
        res = llm.chat_with_tools([{"role": "user", "content": "对比上月"}], tools=SAMPLE_TOOLS)
        assert res["content"] == ""
        assert len(res["tool_calls"]) == 2
        assert res["tool_calls"][0]["id"] == "tc_1"
        assert res["tool_calls"][0]["name"] == "query_runs"
        assert res["tool_calls"][0]["arguments"] == {"start_date": "2026-11-01"}
        assert res["tool_calls"][1]["name"] == "get_load_metrics"

    def test_malformed_json_arguments_fallback_to_empty_dict(self, real_mode, monkeypatch):
        def fake_post(url, payload, timeout=60, api_key=None):
            return {
                "choices": [{
                    "message": {
                        "content": "",
                        "tool_calls": [{
                            "id": "tc_bad",
                            "type": "function",
                            "function": {"name": "query_runs", "arguments": "{bad json"},
                        }],
                    }
                }]
            }

        monkeypatch.setattr(llm, "_post_json", fake_post)
        res = llm.chat_with_tools([{"role": "user", "content": "查跑步"}], tools=SAMPLE_TOOLS)
        assert len(res["tool_calls"]) == 1
        assert res["tool_calls"][0]["arguments"] == {}

    def test_error_returns_degraded_and_logs(self, real_mode, monkeypatch, capsys):
        def boom(url, payload, timeout=60, api_key=None):
            raise RuntimeError("LLM 接口返回 HTTP 429")

        monkeypatch.setattr(llm, "_post_json", boom)
        res = llm.chat_with_tools([{"role": "user", "content": "hi"}], tools=SAMPLE_TOOLS)
        assert res["degraded"] is True
        assert res["tool_calls"] == []
        assert "暂时不可用" in res["content"]
        assert "429" in capsys.readouterr().out
