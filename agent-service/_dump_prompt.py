"""诊断工具：打印当前三 Agent 主路径发给 Coach 的完整 System Prompt。

用法（在 agent-service 目录下）：
    python _dump_prompt.py 怎么练胸
    python _dump_prompt.py 我膝盖疼还能跑吗
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from src import config, graph, tools   # noqa: E402

msg = sys.argv[1] if len(sys.argv) > 1 else "怎么练胸"
system = graph._build_coach_system(force_deep=False)

print("用户消息      :", msg)
print("mock 模式     :", config.CONFIG.mock_mode)
print("可用工具数    :", len(tools.TOOL_SCHEMAS), [t["function"]["name"] for t in tools.TOOL_SCHEMAS])

bar = "=" * 70
print("\n" + bar)
print("【COACH SYSTEM PROMPT】共 %d 字符" % len(system))
print(bar)
print(system)
print(bar)
