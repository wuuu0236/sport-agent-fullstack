"""教练人格核心回归测试。

验证谭成义人格骨架单一真源完整、且结构化路径的「补一句建议」失败时不破坏主结果。
"""
import pytest

from src import config, memory
from src.agents.coach_agent import CoachAgent


class TestPersonaCore:
    def test_system_prompt_is_the_same_object_as_persona_core(self):
        """基类与协作图读取的 system_prompt 必须指向同一份人格骨架常量。"""
        assert CoachAgent.system_prompt is CoachAgent.PERSONA_CORE

    def test_persona_core_holds_all_skeleton_sections(self):
        """人格骨架五块必须齐全（身份 / 核心原则 / 动作铁律 / 表达风格 / 边界）。"""
        core = CoachAgent.PERSONA_CORE
        for section in ("【身份】", "【核心原则", "【动作铁律", "【表达风格】", "【边界】"):
            assert section in core, f"人格层缺了 {section}"

    def test_tip_failure_does_not_break_main_result(self, tmp_path, monkeypatch):
        """结构化路径的「补一句建议」是可选增强：模型挂了也绝不能破坏主结果。"""
        from src.agents import coach_agent as coach_mod

        monkeypatch.setattr(config.CONFIG, "MEMORY_DIR", tmp_path)
        monkeypatch.setattr(config.CONFIG, "MEMORY_DB", tmp_path / "memory.db")
        monkeypatch.setattr(memory, "_initialized", False)
        monkeypatch.setattr(config.CONFIG, "LLM_API_KEY", "test-key")

        def boom(messages, **kwargs):
            raise RuntimeError("LLM 挂了")

        monkeypatch.setattr(coach_mod.llm, "chat", boom)
        out = CoachAgent().handle("我的心率区间是多少")
        assert out.strip(), "补建议抛异常后主结果丢了"
        assert "💡" not in out
