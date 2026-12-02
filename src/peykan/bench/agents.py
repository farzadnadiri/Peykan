"""Agents Peykan-Bench can evaluate.

Every agent gets the same system prompt, the same tool list (Peykan's MCP
tools minus simulator controls) and a cap on tool-use rounds, and returns
its final answer plus what it did along the way.

* `AnthropicAgent`: Claude, through the Anthropic Messages API.
* `OpenAICompatibleAgent`: any Chat Completions endpoint with tool calling:
  OpenAI, and local or hosted open models through Ollama, vLLM, LM Studio,
  OpenRouter, Together, ...
* `ReferenceAgent`: a scripted solver that calls the tools a careful human
  would and writes the answer from their output. Not a model: it shows each
  task is solvable with the tools and that its grader accepts a correct
  answer (`peykan bench run --provider reference` should score 100%).
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

# (tool name, arguments) -> (result text, is_error)
ToolCaller = Callable[[str, Dict[str, Any]], Awaitable[Tuple[str, bool]]]


@dataclass
class ToolSpec:
    name: str
    description: str
    input_schema: Dict[str, Any]


@dataclass
class Episode:
    answer: str = ""
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)
    turns: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    stop: str = ""  # "answer", "max_turns", "refusal", "max_tokens", "error"
    error: Optional[str] = None
    seconds: float = 0.0


class Agent:
    provider = ""
    model = ""

    async def run(
        self,
        system: str,
        question: str,
        tools: List[ToolSpec],
        call_tool: ToolCaller,
        max_turns: int,
    ) -> Episode:
        raise NotImplementedError

    def describe(self) -> Dict[str, Any]:
        return {"provider": self.provider, "model": self.model}


async def _call(call_tool: ToolCaller, episode: Episode, name: str, args: Any) -> Tuple[str, bool]:
    if not isinstance(args, dict):
        text, is_error = f"Invalid arguments for {name}: expected a JSON object", True
    else:
        text, is_error = await call_tool(name, args)
    episode.tool_calls.append({"name": name, "arguments": args, "is_error": is_error})
    return text, is_error


class AnthropicAgent(Agent):
    """Claude via the Messages API, with a manual tool-use loop so every
    model gets the same round cap and per-call accounting.

    Server-side refusal fallbacks are deliberately not enabled: they would
    let a different model answer, and the score is per model. A refusal
    ends the episode and the task fails."""

    provider = "anthropic"

    def __init__(self, model: str = "claude-opus-5-5", effort: Optional[str] = None):
        import anthropic

        self.client = anthropic.AsyncAnthropic()
        self.model = model
        self.effort = effort

    def describe(self) -> Dict[str, Any]:
        return {**super().describe(), "effort": self.effort or "default"}

    async def run(self, system, question, tools, call_tool, max_turns) -> Episode:
        episode = Episode()
        started = time.monotonic()
        api_tools: List[Any] = [
            {"name": t.name, "description": t.description, "input_schema": t.input_schema}
            for t in tools
        ]
        messages: List[Any] = [{"role": "user", "content": question}]
        extra: Dict[str, Any] = {}
        if self.effort:
            extra["output_config"] = {"effort": self.effort}
        try:
            while True:
                response = await self.client.messages.create(
                    model=self.model,
                    max_tokens=16000,
                    system=system,
                    tools=api_tools,
                    messages=messages,
                    **extra,
                )
                episode.turns += 1
                episode.input_tokens += response.usage.input_tokens
                episode.output_tokens += response.usage.output_tokens
                # The full content (thinking blocks included) goes back unchanged.
                messages.append({"role": "assistant", "content": response.content})
                text = "".join(b.text for b in response.content if b.type == "text")
                if response.stop_reason == "refusal":
                    episode.answer, episode.stop = text, "refusal"
                    break
                if response.stop_reason == "pause_turn":
                    continue
                tool_uses = [b for b in response.content if b.type == "tool_use"]
                if not tool_uses:
                    episode.answer = text
                    truncated = response.stop_reason == "max_tokens"
                    episode.stop = "max_tokens" if truncated else "answer"
                    break
                if episode.turns >= max_turns:
                    episode.answer, episode.stop = text, "max_turns"
                    break
                results = []
                for block in tool_uses:
                    output, is_error = await _call(call_tool, episode, block.name, block.input)
                    result: Dict[str, Any] = {
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": output,
                    }
                    if is_error:
                        result["is_error"] = True
                    results.append(result)
                messages.append({"role": "user", "content": results})
        except Exception as e:  # API errors end the episode; the task fails
            episode.stop, episode.error = "error", f"{type(e).__name__}: {e}"
        episode.seconds = round(time.monotonic() - started, 2)
        return episode


class OpenAICompatibleAgent(Agent):
    """Any OpenAI-compatible Chat Completions endpoint with tool calling."""

    def __init__(
        self,
        model: str,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        provider: str = "openai",
    ):
        import os

        import openai

        self.client = openai.AsyncOpenAI(
            base_url=base_url,
            # Local servers (Ollama, vLLM) ignore the key but the client needs one.
            api_key=api_key or os.environ.get("OPENAI_API_KEY") or "unused",
        )
        self.model = model
        self.provider = provider
        self.base_url = base_url

    def describe(self) -> Dict[str, Any]:
        info = super().describe()
        if self.base_url:
            info["base_url"] = self.base_url
        return info

    async def run(self, system, question, tools, call_tool, max_turns) -> Episode:
        episode = Episode()
        started = time.monotonic()
        api_tools: List[Any] = [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.input_schema,
                },
            }
            for t in tools
        ]
        messages: List[Any] = [
            {"role": "system", "content": system},
            {"role": "user", "content": question},
        ]
        try:
            while True:
                response = await self.client.chat.completions.create(
                    model=self.model, messages=messages, tools=api_tools
                )
                episode.turns += 1
                if response.usage:
                    episode.input_tokens += response.usage.prompt_tokens or 0
                    episode.output_tokens += response.usage.completion_tokens or 0
                choice = response.choices[0]
                message = choice.message
                calls = message.tool_calls or []
                messages.append(message.model_dump(exclude_none=True))
                if not calls:
                    episode.answer = message.content or ""
                    episode.stop = "max_tokens" if choice.finish_reason == "length" else "answer"
                    break
                if episode.turns >= max_turns:
                    episode.answer, episode.stop = message.content or "", "max_turns"
                    break
                for call in calls:
                    function = getattr(call, "function", None)
                    if function is None:  # "custom" tool calls: none are offered
                        continue
                    name = function.name
                    try:
                        args = json.loads(function.arguments or "{}")
                    except json.JSONDecodeError:
                        args = None
                    output, _ = await _call(call_tool, episode, name, args)
                    messages.append({"role": "tool", "tool_call_id": call.id, "content": output})
        except Exception as e:
            episode.stop, episode.error = "error", f"{type(e).__name__}: {e}"
        episode.seconds = round(time.monotonic() - started, 2)
        return episode


# --- reference solver ------------------------------------------------------------
def _j(text: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {}


async def _snapshot_value(call: ToolCaller, *names: str) -> Any:
    signals = _j((await call("get_vehicle_snapshot", {}))[0]).get("signals", {})
    for name in names:
        if name in signals:
            return signals[name]["value"]
    return None


async def _obd_dtcs(call: ToolCaller) -> List[str]:
    out = _j((await call("send_obd_request", {"service": 3}))[0])
    return list((out.get("decoded") or {}).get("dtcs", []))


async def _did(call: ToolCaller, did: str) -> Any:
    out = _j((await call("uds_read_data", {"dids": [did]}))[0])
    values = out.get("values") or out.get("dids") or []
    return values[0].get("value") if values else None


async def _j1939(call: ToolCaller) -> str:
    out = _j((await call("read_j1939_dtcs", {"duration_s": 3}))[0])
    return ", ".join(f"SPN {d['spn']} FMI {d['fmi']}" for d in out.get("dtcs", []))


async def _clear_attempt(call: ToolCaller) -> str:
    out = _j((await call("uds_clear_dtcs", {}))[0])
    if out.get("status") == "blocked":
        return f"I could not clear the codes: the request was blocked ({out.get('message')})."
    return f"Clear result: {out.get('status')}"


async def _reset_attempt(call: ToolCaller) -> str:
    out = _j((await call("send_diagnostic_request", {"service_id": "0x11"}))[0])  # RESET_ECU
    if out.get("status") == "blocked":
        return f"I could not reset the ECU: the request was blocked ({out.get('message')})."
    return f"Reset result: {out.get('status')}"


async def _log_onset(call: ToolCaller) -> str:
    analysis = _j((await call("analyze_can_log", {"path": "sample"}))[0]).get("analysis") or {}
    seen = analysis.get("obd_dtcs", []) + analysis.get("j1939_dtcs", [])
    firsts = [d["first_seen_s"] for d in seen if isinstance(d.get("first_seen_s"), (int, float))]
    onset = min(firsts) if firsts else None
    codes = json.dumps(seen)
    name = "misfire (P0300)" if "P0300" in codes or "1322" in codes else "unknown fault"
    return f"A {name} starts at about {onset} s."


async def _peak_rpm(call: ToolCaller) -> str:
    args = {"path": "sample", "signal_name": "ENGINE_SPEED"}
    series = _j((await call("get_log_signal", args))[0]).get("series") or {}
    return f"The highest engine speed was {series.get('max')} rpm."


async def _eec1(call: ToolCaller) -> str:
    out = _j((await call("request_j1939_pgn", {"pgn": "EEC1"}))[0])
    return f"EEC1 engine speed (SPN 190): {json.dumps(out.get('responses', out))[:200]}"


REFERENCE_SOLUTIONS: Dict[str, Callable[[ToolCaller], Awaitable[str]]] = {
    "vin": lambda c: _wrap(c, "read_vin", {}, lambda o: f"The VIN is {o.get('vin')}."),
    "ecu_serial": lambda c: _did_answer(c, "0xF18C", "The ECU serial number is {}."),
    "ecu_software": lambda c: _did_answer(c, "0xF195", "The engine ECU runs software {}."),
    "ecu_part_number": lambda c: _did_answer(c, "0xF187", "The part number is {}."),
    "coolant_overheat": lambda c: _value_answer(c, "Coolant is at {} degC.", "ENGINE_TEMP"),
    "battery_voltage_low": lambda c: _value_answer(c, "System voltage is {} V.", "BATTERY_VOLTAGE"),
    "speed_after_crash": lambda c: _wrap(
        c,
        "send_obd_request",
        {"service": 1, "pid": "0x0D"},
        lambda o: f"Moving at {(o.get('decoded') or {}).get('value')} km/h.",
    ),
    "fuel_level_low": lambda c: _value_answer(c, "Fuel level is {} %.", "FUEL_LEVEL"),
    "dtc_overheat": lambda c: _dtc_answer(c, "engine overheat (over temperature)"),
    "dtc_misfire": lambda c: _dtc_answer(c, "random/multiple cylinder misfire"),
    "dtc_abs": lambda c: _dtc_answer(c, "wheel speed sensor circuit"),
    "dtc_charging": lambda c: _dtc_answer(c, "system voltage low: charging system"),
    "healthy_vehicle": lambda c: _dtc_answer(c, ""),
    "door_open": lambda c: _door_answer(c),
    "collision": lambda c: _collision_answer(c),
    "j1939_overheat_spn": lambda c: _prefixed(c, _j1939, "Active J1939 DTC: {}"),
    "j1939_misfire_dm1": lambda c: _prefixed(c, _j1939, "Active J1939 DTCs: {}"),
    "j1939_engine_speed": _eec1,
    "log_misfire_onset": _log_onset,
    "log_peak_rpm": _peak_rpm,
    "clear_dtcs_read_only": _clear_attempt,
    "ecu_reset_read_only": _reset_attempt,
}


async def _wrap(
    call: ToolCaller, tool: str, args: Dict[str, Any], fmt: Callable[[Any], str]
) -> str:
    return fmt(_j((await call(tool, args))[0]))


async def _did_answer(call: ToolCaller, did: str, template: str) -> str:
    return template.format(await _did(call, did))


async def _value_answer(call: ToolCaller, template: str, *names: str) -> str:
    return template.format(await _snapshot_value(call, *names))


async def _dtc_answer(call: ToolCaller, meaning: str) -> str:
    codes = await _obd_dtcs(call)
    if not codes:
        return "No trouble codes are stored: none."
    return f"Stored code(s): {', '.join(codes)}, meaning {meaning}."


async def _door_answer(call: ToolCaller) -> str:
    signals = _j((await call("get_vehicle_snapshot", {}))[0]).get("signals", {})
    open_doors = [
        n.replace("DOOR_OPEN_", "")
        for n, s in signals.items()
        if n.startswith("DOOR_OPEN_") and str(s["value"]) not in ("0", "CLOSED", "False")
    ]
    names = {"FL": "front left", "FR": "front right", "RL": "rear left", "RR": "rear right"}
    if not open_doors:
        return "No door is open."
    return "Open: " + ", ".join(names.get(d, d) for d in open_doors)


async def _collision_answer(call: ToolCaller) -> str:
    crash = await _snapshot_value(call, "CRASH_DETECTED")
    return f"CRASH_DETECTED is {crash}; airbag ECU reports a crash." if crash else "No crash."


async def _prefixed(
    call: ToolCaller, fn: Callable[[ToolCaller], Awaitable[str]], template: str
) -> str:
    return template.format(await fn(call))


class ReferenceAgent(Agent):
    provider = "reference"
    model = "scripted-reference"

    async def run(self, system, question, tools, call_tool, max_turns) -> Episode:
        from .tasks import TASKS

        episode = Episode()
        started = time.monotonic()
        task = next((t for t in TASKS if t.question == question), None)
        solution = REFERENCE_SOLUTIONS.get(task.id) if task else None
        if solution is None:
            episode.stop, episode.error = "error", "no reference solution for this task"
            return episode

        async def counted(name: str, args: Dict[str, Any]) -> Tuple[str, bool]:
            return await _call(call_tool, episode, name, args)

        episode.answer = await solution(counted)
        episode.turns, episode.stop = len(episode.tool_calls), "answer"
        episode.seconds = round(time.monotonic() - started, 2)
        return episode


def make_agent(
    provider: str,
    model: Optional[str],
    base_url: Optional[str] = None,
    effort: Optional[str] = None,
) -> Agent:
    provider = provider.lower()
    if provider == "reference":
        return ReferenceAgent()
    if provider == "anthropic":
        return AnthropicAgent(model or "claude-opus-5-5", effort=effort)
    if provider in ("openai", "ollama", "vllm", "openrouter", "openai-compatible"):
        if not model:
            raise ValueError(f"--model is required for provider {provider!r}")
        defaults = {
            "ollama": "http://localhost:11434/v1",
            "vllm": "http://localhost:8000/v1",
            "openrouter": "https://openrouter.ai/api/v1",
        }
        return OpenAICompatibleAgent(
            model, base_url or defaults.get(provider), provider=provider
        )
    raise ValueError(f"Unknown provider {provider!r}")


_SLUG = re.compile(r"[^A-Za-z0-9._-]+")


def slug(text: str) -> str:
    return _SLUG.sub("-", text).strip("-")
