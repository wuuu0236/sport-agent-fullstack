"""SupervisorAgent：轻量三 Agent 协作图（Coach ⇄ Tools → Planner → Reviewer）的对外门面。

保持调用方契约不变：
    sv = SupervisorAgent()
    final = sv.run(task, emit=emit, force_deep=False)
    sv.used_skills
"""
from .graph import run_orchestration  # noqa: F401
from .skill_loader import match_skills_for


class SupervisorAgent:
    name = "supervisor"

    def __init__(self):
        self.used_skills: dict = {}

    def run(self, task: str, emit=None, force_deep: bool = False) -> str:
        """运行三 Agent 协作图，返回最终输出文本。"""
        final, used = run_orchestration(task, emit=emit, force_deep=force_deep)
        self.used_skills = used
        return final

    def _skills_for_step(self, agent_name: str, task: str) -> list:
        """技能注入门控（与单 Agent 路径共用同一套主理人判定）。"""
        return match_skills_for(task or "", agent_name)
