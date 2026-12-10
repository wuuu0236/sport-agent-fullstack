"""Agent 轻量评测与可观测中台 CLI。

常用命令（在 agent-service 目录下执行）：
  # 1) 0 成本离线自检（验证 24 条黄金用例与 A/B 评分管线）
  .venv/Scripts/python run_eval.py --mode offline --variant ab

  # 2) 真实 LLM 跑单 Agent vs 三 Agent 抽样 A/B 对照（4 类各 2 条，约 1 分钟）
  .venv/Scripts/python run_eval.py --mode live --variant ab --limit 8

  # 3) 真实 LLM 跑全量 24 条三 Agent 评测（可选 --judge 叠加跨模型语义判分）
  .venv/Scripts/python run_eval.py --mode live --variant three_agent --judge

  # 4) 查看线上真实对话的观测汇总（P50/P95 延迟、缓存命中率、1/2/3 Agent 占比）
  .venv/Scripts/python run_eval.py --summary
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from src import config, eval_runner, telemetry  # noqa: E402


def _print_live_summary(source: str):
    stats = telemetry.aggregate_stats(source=None if source == "all" else source)
    runs = telemetry.list_eval_runs(limit=5)
    print("\n=== 在线可观测指标汇总（eval.db）===")
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    if runs:
        print(f"\n=== 最近 {len(runs)} 次黄金评测归档 ===")
        for r in runs:
            print(f"- {r['run_id']} | {r['created_at']} | mode={r['mode']} | variant={r['variant']} | n={r['dataset_size']} | {r['report_path']}")


def main():
    parser = argparse.ArgumentParser(description="sport-agent 轻量评测与可观测中台 CLI")
    parser.add_argument("--mode", choices=["offline", "live"], default="offline",
                        help="offline=离线打桩自检(0成本); live=真实 LLM 沙箱实测")
    parser.add_argument("--variant", choices=["ab", "three_agent", "single_agent"], default="ab",
                        help="ab=单/三 Agent A/B 对照; three_agent/single_agent=单独评测")
    parser.add_argument("--category", choices=["direct_qa", "tool_data", "safety_rehab", "plan_report"],
                        default=None, help="只跑指定类别")
    parser.add_argument("--limit", type=int, default=None,
                        help="跨类别均衡抽样条数（如 --limit 8 表示四类各取 2 条）")
    parser.add_argument("--judge", action="store_true",
                        help="live 模式下启用可选 LLM-as-a-Judge 语义打分")
    parser.add_argument("--no-save", action="store_true",
                        help="只打印不写报告文件与 eval.db")
    parser.add_argument("--summary", action="store_true",
                        help="只查看 eval.db 中的在线可观测汇总与历史评测归档")
    parser.add_argument("--source", default="live",
                        help="配合 --summary 使用：live / eval / all")
    args = parser.parse_args()

    if args.summary:
        _print_live_summary(args.source)
        return

    if args.mode == "live" and config.CONFIG.mock_mode:
        print("⚠️ 当前未配置 LLM_API_KEY（mock 模式），自动切回 --mode offline 演示。")
        args.mode = "offline"

    res = eval_runner.run_benchmark(
        mode=args.mode,
        variant=args.variant,
        category=args.category,
        limit=args.limit,
        use_judge=args.judge,
        save=not args.no_save,
    )
    print(res["report_md"])
    if res["report_path"]:
        print(f"📄 报告已保存：{res['report_path']}")


if __name__ == "__main__":
    main()
