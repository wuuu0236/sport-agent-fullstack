"""轻量可观测性与评测存储层（SQLite + WAL，零外部依赖）。

职责：
  1. 在线埋点（`traces` 表）：每次真实对话或评测运行自动落盘一条结构化 Trace——
     耗时、LLM 调用次数、Prompt/Completion/Cached Token 与缓存命中率、实际走的 Agent 档位
     （1=Coach直答 / 2=Coach+Reviewer / 3=Coach+Planner+Reviewer）、调用的工具列表、
     Reviewer 判定结果与是否发生重写/降级；
  2. 评测归档（`eval_runs` 表）：记录每次离线/在线黄金评测集与单/多 Agent A/B 对照汇总；
  3. 汇总查询（`aggregate_stats`）：计算 P50/P95 延迟、平均 Token、缓存命中率、
     档位分布、工具频次与安全评审拦截率，供 CLI 与 `/eval/*` 端点使用。

并发防线复用 `sqlite_wal.keeper()`（看门连接防 -wal 被并发 unlink 引发 readonly 竞态）。
所有写入方法对主对话路径保持 fail-safe：埋点落盘异常只记日志，绝不影响用户对话交付。
"""
import datetime
import json
import logging
import sqlite3
import time
from contextlib import contextmanager

from . import config
from .sqlite_wal import is_transient, keeper

log = logging.getLogger(__name__)

_DB_OPEN_RETRIES = 3
_DB_OPEN_BACKOFF = 0.05

_SCHEMA = """
CREATE TABLE IF NOT EXISTS traces (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id            TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    source            TEXT NOT NULL DEFAULT 'live',
    variant           TEXT NOT NULL DEFAULT 'three_agent',
    task              TEXT NOT NULL,
    agent_tier        INTEGER NOT NULL DEFAULT 1,
    author            TEXT NOT NULL DEFAULT 'coach',
    force_deep        INTEGER NOT NULL DEFAULT 0,
    tools_called      TEXT NOT NULL DEFAULT '[]',
    used_planner      INTEGER NOT NULL DEFAULT 0,
    reviewed          INTEGER NOT NULL DEFAULT 0,
    review_verdict    TEXT NOT NULL DEFAULT 'skipped',
    rewritten         INTEGER NOT NULL DEFAULT 0,
    plan_staged       INTEGER NOT NULL DEFAULT 0,
    degraded          INTEGER NOT NULL DEFAULT 0,
    latency_ms        INTEGER NOT NULL DEFAULT 0,
    llm_calls         INTEGER NOT NULL DEFAULT 0,
    prompt_tokens     INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens     INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_traces_source_created ON traces(source, created_at DESC);

CREATE TABLE IF NOT EXISTS eval_runs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id       TEXT NOT NULL UNIQUE,
    created_at   TEXT NOT NULL,
    mode         TEXT NOT NULL,
    variant      TEXT NOT NULL,
    dataset_size INTEGER NOT NULL DEFAULT 0,
    summary_json TEXT NOT NULL,
    report_path  TEXT NOT NULL DEFAULT ''
);
"""


def eval_db_path():
    """动态计算评测库路径，确保测试 patch `CONFIG.MEMORY_DIR` 时自动隔离。"""
    return config.CONFIG.MEMORY_DIR / "eval.db"


@contextmanager
def _db():
    path = eval_db_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    keeper(path)
    conn = None
    for attempt in range(_DB_OPEN_RETRIES):
        conn = sqlite3.connect(path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            try:
                conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.OperationalError:
                pass
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(_SCHEMA)
            break
        except sqlite3.OperationalError as e:
            conn.close()
            conn = None
            if attempt == _DB_OPEN_RETRIES - 1 or not is_transient(e):
                raise
            time.sleep(_DB_OPEN_BACKOFF * (attempt + 1))
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _now_iso() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def record_trace(trace: dict) -> bool:
    """写入一条对话/评测执行 Trace。任何异常只记日志、返回 False，绝不拖垮主链路。"""
    try:
        tools = trace.get("tools_called") or []
        tools_json = json.dumps(list(tools), ensure_ascii=False)
        with _db() as conn:
            conn.execute(
                """
                INSERT INTO traces (
                    run_id, created_at, source, variant, task, agent_tier, author,
                    force_deep, tools_called, used_planner, reviewed, review_verdict,
                    rewritten, plan_staged, degraded, latency_ms, llm_calls,
                    prompt_tokens, completion_tokens, cached_tokens
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(trace.get("run_id") or ""),
                    str(trace.get("created_at") or _now_iso()),
                    str(trace.get("source") or "live"),
                    str(trace.get("variant") or "three_agent"),
                    str(trace.get("task") or "")[:500],
                    int(trace.get("agent_tier") or 1),
                    str(trace.get("author") or "coach"),
                    1 if trace.get("force_deep") else 0,
                    tools_json,
                    1 if trace.get("used_planner") else 0,
                    1 if trace.get("reviewed") else 0,
                    str(trace.get("review_verdict") or "skipped"),
                    1 if trace.get("rewritten") else 0,
                    1 if trace.get("plan_staged") else 0,
                    1 if trace.get("degraded") else 0,
                    int(trace.get("latency_ms") or 0),
                    int(trace.get("llm_calls") or 0),
                    int(trace.get("prompt_tokens") or 0),
                    int(trace.get("completion_tokens") or 0),
                    int(trace.get("cached_tokens") or 0),
                ),
            )
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("telemetry record_trace 失败（已忽略，不影响主流程）: %s", e)
        return False


def list_traces(limit: int = 30, source: str | None = None) -> list[dict]:
    """按时间倒序读取最近 N 条 Trace。"""
    lim = max(1, min(int(limit or 30), 200))
    with _db() as conn:
        if source:
            rows = conn.execute(
                "SELECT * FROM traces WHERE source = ? ORDER BY id DESC LIMIT ?",
                (source, lim),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM traces ORDER BY id DESC LIMIT ?",
                (lim,),
            ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["tools_called"] = json.loads(d.get("tools_called") or "[]")
        except Exception:
            d["tools_called"] = []
        pt = d["prompt_tokens"]
        d["cache_hit_rate"] = round(d["cached_tokens"] / pt, 4) if pt > 0 else 0.0
        for flag in ("force_deep", "used_planner", "reviewed", "rewritten", "plan_staged", "degraded"):
            d[flag] = bool(d[flag])
        out.append(d)
    return out


def _percentile(sorted_vals: list[int], p: float) -> int:
    if not sorted_vals:
        return 0
    idx = int(round((len(sorted_vals) - 1) * p))
    idx = max(0, min(idx, len(sorted_vals) - 1))
    return int(sorted_vals[idx])


def aggregate_stats(source: str | None = "live") -> dict:
    """汇总可观测指标：延迟 P50/P95、Token 与缓存命中率、1/2/3 Agent 分布、工具频次与评审拦截率。"""
    with _db() as conn:
        if source:
            rows = conn.execute(
                "SELECT * FROM traces WHERE source = ? ORDER BY id ASC",
                (source,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM traces ORDER BY id ASC").fetchall()

    total = len(rows)
    if total == 0:
        return {
            "source": source or "all",
            "total_runs": 0,
            "latency_p50_ms": 0,
            "latency_p95_ms": 0,
            "avg_latency_ms": 0,
            "avg_llm_calls": 0.0,
            "avg_tokens": 0.0,
            "cache_hit_rate": 0.0,
            "degraded_rate": 0.0,
            "tier_distribution": {"1_agent": 0, "2_agent": 0, "3_agent": 0},
            "tool_counts": {},
            "review_stats": {
                "reviewed": 0, "pass": 0, "issues": 0, "unavailable": 0, "rewritten": 0,
            },
        }

    latencies = sorted(int(r["latency_ms"]) for r in rows)
    total_prompt = sum(int(r["prompt_tokens"]) for r in rows)
    total_completion = sum(int(r["completion_tokens"]) for r in rows)
    total_cached = sum(int(r["cached_tokens"]) for r in rows)
    total_calls = sum(int(r["llm_calls"]) for r in rows)
    degraded_cnt = sum(1 for r in rows if r["degraded"])

    tiers = {"1_agent": 0, "2_agent": 0, "3_agent": 0}
    tool_counts: dict[str, int] = {}
    review_stats = {"reviewed": 0, "pass": 0, "issues": 0, "unavailable": 0, "rewritten": 0}

    for r in rows:
        t = int(r["agent_tier"])
        key = "3_agent" if t >= 3 else ("2_agent" if t == 2 else "1_agent")
        tiers[key] += 1
        try:
            tlist = json.loads(r["tools_called"] or "[]")
        except Exception:
            tlist = []
        for tn in tlist:
            tool_counts[tn] = tool_counts.get(tn, 0) + 1
        if r["reviewed"]:
            review_stats["reviewed"] += 1
            v = str(r["review_verdict"] or "")
            if v in ("pass", "issues", "unavailable"):
                review_stats[v] += 1
        if r["rewritten"]:
            review_stats["rewritten"] += 1

    return {
        "source": source or "all",
        "total_runs": total,
        "latency_p50_ms": _percentile(latencies, 0.50),
        "latency_p95_ms": _percentile(latencies, 0.95),
        "avg_latency_ms": round(sum(latencies) / total),
        "avg_llm_calls": round(total_calls / total, 2),
        "avg_tokens": round((total_prompt + total_completion) / total, 1),
        "cache_hit_rate": round(total_cached / total_prompt, 4) if total_prompt > 0 else 0.0,
        "degraded_rate": round(degraded_cnt / total, 4),
        "tier_distribution": tiers,
        "tool_counts": dict(sorted(tool_counts.items(), key=lambda x: -x[1])),
        "review_stats": review_stats,
    }


def save_eval_run(run_id: str, mode: str, variant: str, dataset_size: int,
                  summary: dict, report_path: str = "") -> None:
    """归档一次黄金评测运行汇总。"""
    with _db() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO eval_runs
                (run_id, created_at, mode, variant, dataset_size, summary_json, report_path)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                _now_iso(),
                mode,
                variant,
                int(dataset_size),
                json.dumps(summary, ensure_ascii=False),
                str(report_path or ""),
            ),
        )


def list_eval_runs(limit: int = 10) -> list[dict]:
    """按时间倒序列出历史评测批次。"""
    lim = max(1, min(int(limit or 10), 50))
    with _db() as conn:
        rows = conn.execute(
            "SELECT * FROM eval_runs ORDER BY id DESC LIMIT ?",
            (lim,),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["summary"] = json.loads(d.pop("summary_json") or "{}")
        except Exception:
            d["summary"] = {}
        out.append(d)
    return out
