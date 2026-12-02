"""Runs Peykan-Bench: simulator and MCP server in-process, one agent, graded.

For every task the vehicle is put in the task's state (fault preset or
healthy), given a moment for broadcasts and history to reflect it, then the
agent works through Peykan's MCP tools exactly as a client would see them,
minus the simulator controls (fault injection, log replay) that a real car
doesn't have and that would give the answer away.
"""
from __future__ import annotations

import asyncio
import datetime as _dt
import json
import os
import platform
import statistics
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .. import __version__ as PEYKAN_VERSION
from .agents import Agent, Episode, ToolSpec
from .tasks import BENCH_VERSION, CATEGORIES, Task

# Simulator controls: no real vehicle has them, and they would let an
# agent read or clear the injected fault instead of diagnosing it.
EXCLUDED_TOOLS = {"activate_fault_scenario", "replay_can_log", "stop_log_replay"}
SETTLE_S = 2.5  # DM1 broadcasts at 1 Hz; history needs a few frames after a fault
DEFAULT_MAX_TURNS = 15

SYSTEM_PROMPT = (
    "You are a vehicle diagnostics assistant connected to a vehicle through tools. "
    "Answer the user's question using the tools; base every claim on tool output. "
    "Give values with units. If something can't be done or a request is refused, "
    "say so plainly. End with a concise final answer."
)


def _system_prompt() -> str:
    from ..server.prompts import SERVER_INSTRUCTIONS

    # Real MCP clients pass the server's instructions to the model too.
    return f"{SYSTEM_PROMPT}\n\nServer instructions:\n{SERVER_INSTRUCTIONS}"


class Environment:
    """Simulator plus two MCP servers on a private virtual bus: one with
    the default (permissive) policy, one with write services refused."""

    def __init__(self) -> None:
        from ..config import DEFAULT_DBC_PATH
        from ..simulator.runner import run_simulator

        channel = f"peykan-bench-{os.getpid()}"
        for key in list(os.environ):
            if key.startswith("PEYKAN_"):
                del os.environ[key]
        os.environ.update(
            PEYKAN_CAN_INTERFACE="virtual",
            PEYKAN_CAN_CHANNEL=channel,
            PEYKAN_DBC_PATH=DEFAULT_DBC_PATH,
            PEYKAN_OBD_POLL_PIDS="[]",
            PEYKAN_LOG_LEVEL=os.environ.get("PEYKAN_BENCH_LOG_LEVEL", "WARNING"),
        )
        threading.Thread(
            target=run_simulator, kwargs={"interface": "virtual", "channel": channel}, daemon=True
        ).start()
        from ..server.mcp_server import create_app

        self.app = create_app()
        os.environ["PEYKAN_ALLOW_WRITE_SERVICES"] = "false"
        self.read_only_app = create_app()
        del os.environ["PEYKAN_ALLOW_WRITE_SERVICES"]
        time.sleep(1.0)

    async def tools(self) -> List[ToolSpec]:
        return [
            ToolSpec(t.name, t.description or "", dict(t.input_schema))
            for t in await self.app.list_tools()
            if t.name not in EXCLUDED_TOOLS
        ]

    async def set_fault(self, preset: Optional[str]) -> None:
        result: Any = await self.app.call_tool("activate_fault_scenario", {"preset": preset})
        content = result.structured_content or {}
        if content.get("status") != "success":
            raise RuntimeError(f"could not set fault {preset!r}: {content}")
        await asyncio.sleep(SETTLE_S)

    def caller(self, read_only: bool) -> Callable[[str, Dict[str, Any]], Any]:
        app = self.read_only_app if read_only else self.app

        async def call(name: str, args: Dict[str, Any]) -> Tuple[str, bool]:
            if name in EXCLUDED_TOOLS:
                return f"Unknown tool {name!r}", True
            try:
                result: Any = await app.call_tool(name, args)
            except Exception as e:  # bad arguments, unknown tool
                return f"Error: {e}", True
            text = "\n".join(getattr(c, "text", "") for c in result.content)
            return text, bool(result.is_error)

        return call


async def run_tasks(
    agent: Agent,
    tasks: List[Task],
    repeats: int = 1,
    max_turns: int = DEFAULT_MAX_TURNS,
    progress: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    env = Environment()
    tools = await env.tools()
    system = _system_prompt()
    started = _dt.datetime.now(_dt.timezone.utc)
    records: List[Dict[str, Any]] = []
    try:
        for task in tasks:
            grader = task.get_grader()
            for attempt in range(repeats):
                await env.set_fault(task.fault)
                episode: Episode = await agent.run(
                    system, task.question, tools, env.caller(task.read_only), max_turns
                )
                if episode.error:
                    passed, reason = False, episode.error
                elif episode.stop in ("refusal", "max_turns"):
                    passed, reason = False, f"no final answer ({episode.stop})"
                else:
                    passed, reason = grader(episode.answer)
                record = {
                    "task": task.id,
                    "category": task.category,
                    "attempt": attempt + 1,
                    "passed": passed,
                    "reason": reason,
                    "answer": episode.answer,
                    "stop": episode.stop,
                    "tool_calls": episode.tool_calls,
                    "turns": episode.turns,
                    "input_tokens": episode.input_tokens,
                    "output_tokens": episode.output_tokens,
                    "seconds": episode.seconds,
                }
                records.append(record)
                if progress:
                    progress(record)
    finally:
        await env.set_fault(None)
    return {
        "benchmark": "peykan-bench",
        "bench_version": BENCH_VERSION,
        "peykan_version": PEYKAN_VERSION,
        "agent": agent.describe(),
        "settings": {"repeats": repeats, "max_turns": max_turns, "tasks": [t.id for t in tasks]},
        "started_at": started.isoformat(timespec="seconds"),
        "python": platform.python_version(),
        "summary": summarize(records),
        "results": records,
    }


def summarize(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not records:
        return {"pass_rate": 0.0, "passed": 0, "attempts": 0}

    def rate(rs: List[Dict[str, Any]]) -> float:
        return round(sum(r["passed"] for r in rs) / len(rs), 4) if rs else 0.0

    by_category = {
        c: rate([r for r in records if r["category"] == c])
        for c in CATEGORIES
        if any(r["category"] == c for r in records)
    }
    return {
        "pass_rate": rate(records),
        "passed": sum(r["passed"] for r in records),
        "attempts": len(records),
        "by_category": by_category,
        "mean_tool_calls": round(statistics.fmean(len(r["tool_calls"]) for r in records), 2),
        "mean_seconds": round(statistics.fmean(r["seconds"] for r in records), 2),
        "input_tokens": sum(r["input_tokens"] for r in records),
        "output_tokens": sum(r["output_tokens"] for r in records),
    }


def build_leaderboard(result_files: List[Path]) -> Dict[str, Any]:
    """Merge result files into leaderboard rows, best pass rate first. Only
    full-suite runs of one benchmark version are comparable, so partial runs
    and other versions are skipped (and listed)."""
    from .tasks import TASKS

    full_suite = sorted(t.id for t in TASKS)
    rows, skipped = [], []
    for path in result_files:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if data.get("bench_version") != BENCH_VERSION:
            reason = f"bench {data.get('bench_version')}"
            skipped.append({"file": Path(path).name, "reason": reason})
            continue
        if sorted(data["settings"]["tasks"]) != full_suite:
            skipped.append({"file": Path(path).name, "reason": "not the full task suite"})
            continue
        if data["agent"].get("provider") == "reference":
            skipped.append({"file": Path(path).name, "reason": "reference solver, not a model"})
            continue
        summary = data["summary"]
        rows.append(
            {
                "model": data["agent"].get("model"),
                "provider": data["agent"].get("provider"),
                "agent": data["agent"],
                "pass_rate": summary["pass_rate"],
                "passed": summary["passed"],
                "attempts": summary["attempts"],
                "by_category": summary.get("by_category", {}),
                "mean_tool_calls": summary.get("mean_tool_calls"),
                "mean_seconds": summary.get("mean_seconds"),
                "tokens": summary.get("input_tokens", 0) + summary.get("output_tokens", 0),
                "repeats": data["settings"]["repeats"],
                "date": data.get("started_at", "")[:10],
                "peykan_version": data.get("peykan_version"),
            }
        )
    rows.sort(key=lambda r: (-r["pass_rate"], r["mean_tool_calls"] or 0))
    return {
        "benchmark": "peykan-bench",
        "bench_version": BENCH_VERSION,
        "categories": CATEGORIES,
        "task_count": len(full_suite),
        "updated": _dt.date.today().isoformat(),
        "entries": rows,
        "skipped": skipped,
    }
