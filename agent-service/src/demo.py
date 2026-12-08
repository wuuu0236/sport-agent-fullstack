"""非交互离线演示：跑一遍体育训练场景（教练/体态/双存储记忆）。"""
import json
from . import server, memory


def _banner(title: str):
    print(f"\n{'='*60}\n{title}\n{'='*60}")


def main():
    memory.reset_long_term()
    print("=== 体育训练助理 · 离线自动演示（三 Agent 工具箱 + 双存储记忆）===\n")

    _banner("训练场景示例")
    SAMPLES = [
        "记一次5km跑步，配速6分，平均心率150，最大170，rpe7",
        "深蹲 4组8次80kg，卧推 3组10次60kg",
        "分析我的跑步",
        "我膝盖疼",
        "记得我静息心率55，最大心率190",
    ]
    for m in SAMPLES:
        print(f"\n你: {m}")
        print("助理:", server.process(m))

    _banner("长期记忆（双存储）")
    print(json.dumps(memory.list_store(), ensure_ascii=False, indent=2))

    _banner("冻结快照（注入 system prompt，跨会话常驻）")
    print(memory.snapshot_block() or "（空）")


if __name__ == "__main__":
    main()
