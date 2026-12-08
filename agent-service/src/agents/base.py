"""所有专业 Agent 的基类。"""
from .. import llm, memory


class BaseAgent:
    name = "base"
    description = ""
    system_prompt = ""

    def handle(self, user_msg: str, ctx: dict = None) -> str:
        """处理一条用户消息，返回回复文本。"""
        raise NotImplementedError

    def _llm(self, user_msg: str, ctx: dict = None) -> str:
        """真实 LLM 模式：用本 Agent 的 system_prompt + 常驻/按需记忆生成回答。"""
        system = self.system_prompt
        ctx = ctx or {}

        # 记忆注入：子 Agent 走按需召回(recall_mode="recall")，主 Agent 走全量冻结快照
        if ctx.get("recall_mode") == "recall":
            mem_hits = memory.recall_relevant(ctx.get("task") or user_msg, limit=5)
            if mem_hits:
                system = (
                    system
                    + "\n\n<memory-context>\n[以下为与本次请求最相关的长期记忆，"
                    + "作答时作为背景参考]\n"
                    + "\n".join(mem_hits)
                    + "\n</memory-context>"
                )
        else:
            mem = memory.snapshot_block()
            if mem:
                system = (
                    system
                    + "\n\n<memory-context>\n[以下为长期记忆（跨会话常驻，不是新输入），"
                    + "作答时作为背景参考]\n"
                    + mem
                    + "\n</memory-context>"
                )

        # 短期对话历史：子 Agent 关掉(use_history=False)，前缀更稳定、缓存更易命中
        use_history = ctx.get("use_history", True)
        history = memory.session_turns(max_n=20) if use_history else []
        messages = [{"role": "system", "content": system}]
        if history:
            messages += history
        messages.append({"role": "user", "content": user_msg})

        # 供应商/模型可被 ctx 覆盖：评审 Agent 用第二个厂商的模型做反方时走这里
        override = {k: ctx.get(k) for k in ("model", "base_url", "api_key") if ctx.get(k)}
        reply = llm.chat(messages, **override)

        # 空串兜底（执行门控）：模型偶发返回空时，用极简 prompt 重试一次
        if not (reply or "").strip():
            messages_retry = [
                {"role": "system", "content": self.system_prompt},
                {"role": "user", "content": user_msg},
            ]
            reply = llm.chat(messages_retry, **override)
        if not (reply or "").strip():
            return ("（模型本次未生成内容）可以换个说法再问，或明确告诉我你想做什么："
                    "记录训练/分析数据/联网搜索/制定计划。")
        return reply
