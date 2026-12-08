"""SupervisorAgent：轻量三 Agent 协作图（Coach ⇄ Tools → Planner → Reviewer）的对外门面。

保持调用方契约不变：
    sv = SupervisorAgent()
    final = sv.run(task, emit=emit, force_deep=False)
    sv.last_meta  # {"used_planner": bool, "plan_staged": bool}
"""
from .graph import run_orchestration  # noqa: F401


class SupervisorAgent:
    name = "supervisor"

    def __init__(self):
        self.last_meta: dict = {}

    def run(self, task: str, emit=None, force_deep: bool = False) -> str:
        """运行三 Agent 协作图，返回最终输出文本。"""
        final, meta = run_orchestration(task, emit=emit, force_deep=force_deep)
        self.last_meta = meta or {}
        return final
