"""Agent 注册表：集中管理所有子 Agent（面向 Supervisor 的叶子节点）。

按「能力 + 工具权限」切分（对齐 Claude Code 的 .claude/agents 思路）：
每个子 Agent 只管一件事，Supervisor 用 LLM 决定派谁 + 用代码执行。
coach 已拆成 recorder（记录）/ analyst（分析）；
research→searcher；posture→clinician；memory 同时注册 memorist 别名。

2026-12 精简：**只有一段 system_prompt 的「壳」不做独立 Agent**。
删掉 expert（知识解释）/ writer（成文）/ scheduler（日程）三个——
前者职责本就归 coach 直答，中者并入 planner，后者从未实现任何调度写入。
判据：一个角色值不值一条，看它有没有别人替代不了的数据或工具；
只有 prompt 差异的，那是 prompt 变体，不是 agent。

旧名保留为同一实例的别名键（memorist/research/posture），
server.py / demo.py 等旧调用点无需改动。
"""
from .memory_agent import MemoryAgent
from .coach_agent import CoachAgent          # 兼容旧 import（server.py 用 _user_max_hr）
from .posture_agent import ClinicianAgent
from .research_agent import SearcherAgent
from .general_agent import GeneralAgent
from .recorder_agent import RecorderAgent
from .analyst_agent import AnalystAgent
from .planner_agent import PlannerAgent
from .reviewer_agent import ReviewerAgent

# 新体系注册表（子 Agent = Supervisor 可派发的叶子）
_AGENTS = {
    a.name: a
    for a in [
        RecorderAgent(),
        AnalystAgent(),
        SearcherAgent(),
        ClinicianAgent(),
        PlannerAgent(),
        MemoryAgent(),          # name = memory
        GeneralAgent(),         # 兜底：问候 / 闲聊 / 未命中专业角色
        ReviewerAgent(),        # name = reviewer（对弈式评审，见 orchestrator）
    ]
}
# 旧名别名（同一实例，保持旧调用点兼容）
_AGENTS["memorist"] = _AGENTS["memory"]
_AGENTS["research"] = _AGENTS["searcher"]
_AGENTS["posture"] = _AGENTS["clinician"]
_AGENTS["coach"] = CoachAgent()             # 真正的教练入口（谭成义人格，含记录/分析/问答）

# 全量目录：**单 Agent 直答**路由 / 意图分类用（一条消息该由谁回答）。
# reviewer 是主循环内部的评审节点，不展示（避免被当成普通子任务派发）。
AGENT_CATALOG = [
    {"name": name, "description": agent.description}
    for name, agent in _AGENTS.items()
    if name not in ("memorist", "research", "posture", "coach", "reviewer")  # 别名+内部节点不展示
]


# ---------------------------------------------------------------- 编排角色池
# 与 AGENT_CATALOG **分开维护**，因为两者回答的不是同一个问题：
#   · AGENT_CATALOG        「这条消息该由谁直答」——需要全量（recorder/memory 在那边出口）
#   · ORCHESTRATE_CATALOG  「这个复杂任务该拆给哪几种专家」——越少越准
# 早先两者共用一份目录，后果是拆解要在 10 个高度重叠的角色里选：expert 与 coach、
# writer 与 planner、recorder 与 analyst 的职责互相覆盖，模型倾向「都派一遍」或
# 「挑一个通才」，多 Agent 于是退化成串行的单 Agent（实测 17 步里 recorder/scheduler/
# general 被派 0 次，而 expert/writer 的活 coach/planner 本来就能干）。
# 那次观测里被派 0 次的三个角色，2026-12 已全部处理：scheduler 删除（从未实现）、
# expert 删除（知识解释归 coach）、recorder 保留（它要写库，analyst 替代不了）。
#
# 收敛依据是**信息来源 + 出口**，四个角色边界互不重叠：
#   内部数据 → analyst   外部资料 → searcher   专业判断 → clinician   成品出口 → planner
# 移出编排池的 3 个角色都还有直答出口，能力没有丢，只是不再参与拆解：
#   recorder / memory → 单 Agent data_operation 与记忆意图
#   general           → 兜底（问候 / 闲聊 / 未命中专业角色）
ORCHESTRATE_ROLES = ("analyst", "searcher", "clinician", "planner")

# 拆解卡片。`when` = 什么时候派它；`not_for` = **别拿它干什么**。
# 后者才是降歧义的关键——只写职责时，模型会把所有步骤都派给看起来最全能的那个。
_ORCHESTRATE_CARDS = {
    "analyst": {
        "when": "需要从**用户自己的训练记录**里取数、跨期对比、算负荷(TRIMP)/配速/心率区间/"
                "力量趋势，或从历史数据里找原因（「最近跑量是不是涨太猛」）",
        "not_for": "不查外部资料、不做伤病判断、不写训练计划",
    },
    "searcher": {
        "when": "需要**外部世界**的信息：最新研究、赛事报名与成绩、新训练方法、装备评测"
                "——凡是用户自己的数据里不可能有的",
        "not_for": "不分析用户数据（那些 analyst 手上就有），不要为了「显得全面」而派它",
    },
    "clinician": {
        "when": "疼痛 / 体态 / 伤病排查：判断可能诱因、给居家康复动作、给就医红线"
                "（含确定性康复知识库，结论稳定可复现）",
        "not_for": "不排训练计划、不算负荷数据——它只判断「什么问题」，不判断「练多少」",
    },
    "planner": {
        "when": "要一份**成品**：训练计划 / 周期安排 / 周报 / 阶段总结 / 康复期调整，"
                "负责把上游资料整理成用户能直接照着执行或阅读的成文",
        "not_for": "不自己编数据（缺数据先让 analyst/searcher 补），不做伤病诊断",
    },
}

ORCHESTRATE_CATALOG = [
    {
        "name": n,
        "description": (f"{_AGENTS[n].description}。"
                        f"派它：{_ORCHESTRATE_CARDS[n]['when']}；"
                        f"别用它：{_ORCHESTRATE_CARDS[n]['not_for']}"),
    }
    for n in ORCHESTRATE_ROLES
]


def get_all_agents():
    return _AGENTS


def get_agent(name: str):
    return _AGENTS.get(name, _AGENTS["general"])


def agent_catalog() -> list:
    """单 Agent 直答路由 / 意图分类用的**全量**目录。"""
    return AGENT_CATALOG


def orchestrate_catalog() -> list:
    """多 Agent 拆解用的**收敛后角色池**（4 个）。"""
    return ORCHESTRATE_CATALOG
