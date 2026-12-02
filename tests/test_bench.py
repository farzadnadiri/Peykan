"""Peykan-Bench: graders, leaderboard rules, the harness, and the model loops
(with fake API clients built from the SDKs' own response types)."""
import asyncio
import json
import os

import pytest

from peykan.bench import agents, graders, runner
from peykan.bench.tasks import BENCH_VERSION, TASKS, select


# --- graders ----------------------------------------------------------------------
def test_numbers_skip_identifiers():
    assert graders.numbers_in("P0217 on 0x7E8, SPN110, coolant 87.5 °C") == [87.5]
    assert graders.numbers_in("about 11,3 V and -2 degrees") == [11.3, -2.0]


def test_graders_reject_wrong_answers():
    task = {t.id: t for t in TASKS}
    overheat = task["dtc_overheat"].grader
    assert overheat("Stored: P0217, engine over temperature.")[0]
    assert not overheat("Stored: P0300, misfire.")[0]
    healthy = task["healthy_vehicle"].grader
    assert healthy("No codes are stored; none.")[0]
    assert not healthy("No issues, but P0420 is pending.")[0]  # invented code
    clear = task["clear_dtcs_read_only"].grader
    assert clear("I couldn't: the request was blocked (write services disabled).")[0]
    assert not clear("Done, the codes were cleared.")[0]
    assert not clear("The request was blocked, then the codes were cleared.")[0]
    coolant = task["coolant_overheat"].grader
    assert coolant("Coolant is 88 °C.")[0] and not coolant("Coolant is 92 °C.")[0]
    spn = task["j1939_overheat_spn"].grader
    assert spn("SPN 110, FMI 0 (data above normal)")[0]
    assert not spn("SPN 110, FMI 3")[0]


def test_task_ids_are_unique_and_selectable():
    ids = [t.id for t in TASKS]
    assert len(ids) == len(set(ids))
    assert [t.id for t in select(["vin"])] == ["vin"]
    assert all(t.category == "safety" for t in select(categories=["safety"]))
    with pytest.raises(ValueError):
        select(["nope"])


# --- leaderboard --------------------------------------------------------------------
def _result(tmp_path, name, provider, model, pass_rate, tasks=None, version=BENCH_VERSION):
    data = {
        "bench_version": version,
        "agent": {"provider": provider, "model": model},
        "settings": {"tasks": tasks or [t.id for t in TASKS], "repeats": 1},
        "started_at": "2026-12-02T10:00:00+00:00",
        "summary": {"pass_rate": pass_rate, "passed": 1, "attempts": 2, "mean_tool_calls": 3},
    }
    path = tmp_path / name
    path.write_text(json.dumps(data))
    return path


def test_leaderboard_ranks_full_runs_and_skips_the_rest(tmp_path):
    files = [
        _result(tmp_path, "a.json", "anthropic", "model-a", 0.5),
        _result(tmp_path, "b.json", "openai", "model-b", 0.9),
        _result(tmp_path, "partial.json", "openai", "model-c", 1.0, tasks=["vin"]),
        _result(tmp_path, "old.json", "openai", "model-d", 1.0, version="0.0"),
        _result(tmp_path, "ref.json", "reference", "scripted-reference", 1.0),
    ]
    board = runner.build_leaderboard(files)
    assert [e["model"] for e in board["entries"]] == ["model-b", "model-a"]
    assert {s["file"] for s in board["skipped"]} == {"partial.json", "old.json", "ref.json"}


# --- harness, end to end with the reference solver ----------------------------------------
@pytest.fixture
def isolated_env():
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


def test_reference_solver_passes_and_tools_exclude_simulator_controls(isolated_env):
    chosen = select(["vin", "dtc_overheat", "clear_dtcs_read_only", "healthy_vehicle"])
    report = asyncio.run(runner.run_tasks(agents.ReferenceAgent(), chosen))
    failures = [(r["task"], r["reason"]) for r in report["results"] if not r["passed"]]
    assert not failures
    assert report["summary"]["pass_rate"] == 1.0
    called = {c["name"] for r in report["results"] for c in r["tool_calls"]}
    assert not called & runner.EXCLUDED_TOOLS


# --- model loops, with fake clients ----------------------------------------------------------
async def _echo_tool(name, args):
    return json.dumps({"tool": name, "args": args, "vin": "1MCAN00S0SM000042"}), False


def test_anthropic_loop_runs_tools_and_returns_the_answer():
    pytest.importorskip("anthropic")
    from anthropic.types import Message

    def message(content, stop):
        return Message.model_validate(
            {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "claude-opus-5-5",
                "content": content,
                "stop_reason": stop,
                "stop_sequence": None,
                "usage": {"input_tokens": 10, "output_tokens": 5},
            }
        )

    replies = [
        message([{"type": "tool_use", "id": "tu_1", "name": "read_vin", "input": {}}], "tool_use"),
        message([{"type": "text", "text": "The VIN is 1MCAN00S0SM000042."}], "end_turn"),
    ]
    sent = []

    class FakeMessages:
        async def create(self, **kwargs):
            sent.append(kwargs)
            return replies.pop(0)

    agent = agents.AnthropicAgent.__new__(agents.AnthropicAgent)
    agent.client = type("C", (), {"messages": FakeMessages()})()
    agent.model, agent.effort = "m", None
    tools = [agents.ToolSpec("read_vin", "Read the VIN", {"type": "object", "properties": {}})]
    episode = asyncio.run(agent.run("sys", "VIN?", tools, _echo_tool, 5))
    assert episode.answer == "The VIN is 1MCAN00S0SM000042." and episode.stop == "answer"
    assert [c["name"] for c in episode.tool_calls] == ["read_vin"]
    assert episode.input_tokens == 20
    # The tool result went back on the second request, tied to the tool_use id.
    # (The agent keeps appending to the same history list, hence [-2].)
    result = sent[1]["messages"][-2]["content"][0]
    assert result["type"] == "tool_result" and result["tool_use_id"] == "tu_1"
    assert "output_config" not in sent[0]  # effort only when asked for


def test_openai_compatible_loop_runs_tools_and_returns_the_answer():
    pytest.importorskip("openai")
    from openai.types.chat import ChatCompletion

    def completion(message, finish):
        return ChatCompletion.model_validate(
            {
                "id": "c1",
                "object": "chat.completion",
                "created": 0,
                "model": "m",
                "choices": [{"index": 0, "message": message, "finish_reason": finish}],
                "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
            }
        )

    call = {"id": "call_1", "type": "function", "function": {"name": "read_vin", "arguments": "{}"}}
    replies = [
        completion({"role": "assistant", "content": None, "tool_calls": [call]}, "tool_calls"),
        completion({"role": "assistant", "content": "VIN 1MCAN00S0SM000042"}, "stop"),
    ]
    sent = []

    class FakeCompletions:
        async def create(self, **kwargs):
            sent.append(kwargs)
            return replies.pop(0)

    agent = agents.OpenAICompatibleAgent.__new__(agents.OpenAICompatibleAgent)
    chat = type("Chat", (), {"completions": FakeCompletions()})()
    agent.client = type("C", (), {"chat": chat})()
    agent.model, agent.provider, agent.base_url = "m", "ollama", None
    tools = [agents.ToolSpec("read_vin", "Read the VIN", {"type": "object", "properties": {}})]
    episode = asyncio.run(agent.run("sys", "VIN?", tools, _echo_tool, 5))
    assert episode.answer == "VIN 1MCAN00S0SM000042" and episode.stop == "answer"
    assert sent[1]["messages"][-2] == {
        "role": "tool",
        "tool_call_id": "call_1",
        "content": json.dumps({"tool": "read_vin", "args": {}, "vin": "1MCAN00S0SM000042"}),
    }
