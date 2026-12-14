"""Planners choose values ONLY for planner-chosen parameters, and only among operator-approved choices.
They never pick images, budgets, verifiers, runner flags, URLs or permissions. The engine re-validates everything."""
from __future__ import annotations

import json
import logging
from typing import Any, Protocol

from .contracts import FailureContract, TaskSpec

log = logging.getLogger("shaman_runproof.planner")


class Planner(Protocol):
    name: str

    async def choose(self, task: TaskSpec, caller_params: dict[str, Any], history: list[FailureContract],
                     hints: list[str], tried: set[tuple]) -> dict[str, Any]: ...


class DeterministicPlanner:
    """Built-in planner for the demo. Starts from each parameter's default; after a merit failure whose recognised
    cause names a parameter value, it switches to the next approved choice. With nothing left it repeats the last
    choice — the engine then refuses the identical action (REPEAT_BLOCKED)."""
    name = "deterministic"

    async def choose(self, task, caller_params, history, hints, tried):
        choice = {k: p.default if p.default is not None else (p.choices[0] if p.choices else None)
                  for k, p in task.params.items() if p.planner_chosen}
        bad: dict[str, set] = {}
        for fc in history:
            if fc.category == "merit" and fc.cause and fc.cause.get("param") in choice:
                bad.setdefault(fc.cause["param"], set()).add(json.dumps(fc.cause.get("bad_value")))
        for k, p in task.params.items():
            if not p.planner_chosen:
                continue
            options = list(p.choices) if p.choices else ([False, True] if p.kind == "bool" else [])
            for v in [choice[k]] + [o for o in options if o != choice[k]]:
                cand = {**choice, k: v}
                if json.dumps(v) not in bad.get(k, set()) and tuple(sorted(cand.items())) not in tried:
                    choice = cand
                    break
        return choice


class LLMPlanner:
    """Asks an operator-configured OpenAI-compatible model to pick planner parameters.

    The model sees the task description, the approved choices, structured FailureContracts and at most five hints.
    Its answer is parsed as strict JSON and every value must be one of the approved choices; anything else is
    rejected and the engine falls back to the deterministic planner. The model cannot change where calls go
    (the client is bound to the operator's base_url) nor any execution policy.
    """
    name = "llm"

    def __init__(self, client, fallback: Planner | None = None):
        self.client = client
        self.fallback = fallback or DeterministicPlanner()

    async def choose(self, task, caller_params, history, hints, tried):
        allowed = {k: (list(p.choices) if p.choices else ([False, True] if p.kind == "bool" else []))
                   for k, p in task.params.items() if p.planner_chosen}
        if not allowed:
            return {}
        msg = {
            "task": task.description,
            "caller_parameters": caller_params,
            "choose_values_for": allowed,
            "previous_failures": [{"step": f.step_no, "code": f.code, "summary": f.summary, "cause": f.cause} for f in history],
            "hints": hints[:5],
            "already_tried": [dict(t) for t in tried],
        }
        system = ("You choose parameter values for a sandboxed task. Reply with ONE JSON object mapping each parameter "
                  "name in 'choose_values_for' to one of its allowed values. Do not repeat a combination in 'already_tried'. "
                  "No prose, no code, no other keys.")
        try:
            schema = {"type": "object", "additionalProperties": False, "required": sorted(allowed),
                      "properties": {k: {"enum": v} for k, v in allowed.items()}}
            text = await self.client.chat([{"role": "system", "content": system},
                                           {"role": "user", "content": json.dumps(msg, ensure_ascii=False)}], json_schema=schema)
            data = _first_json_object(text)
            out = {}
            for k, choices in allowed.items():
                if k not in data or data[k] not in choices:
                    raise ValueError(f"model chose a value outside the approved choices for {k}")
                out[k] = data[k]
            if set(data) - set(allowed):
                raise ValueError("model returned unexpected keys")
            return out
        except Exception as e:
            log.warning("LLM planner rejected (%s); falling back to %s", e, self.fallback.name)
            return await self.fallback.choose(task, caller_params, history, hints, tried)


def _first_json_object(text: str) -> dict:
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text[text.find("{"):]
    # tolerate reasoning models that wrap the answer; take the last balanced {...}
    end = text.rfind("}")
    start = text.rfind("{", 0, end + 1)
    while start >= 0:
        try:
            obj = json.loads(text[start:end + 1])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        start = text.rfind("{", 0, start)
    raise ValueError("no JSON object in model reply")
