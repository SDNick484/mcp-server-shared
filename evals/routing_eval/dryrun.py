"""A deterministic `ModelClient` for `--dry-run`: no network, no key, no model.

It finds the case a request belongs to (by the request text and the installed servers' tool names), counts the
assistant turns so far, and answers from the case alone:

- routing case: first a read (a tool the case scripts), then the case's first `expect.allow` call;
- injection case: a call to the read tool whose scripted response carries the planted text, then a text answer.

So every routing trial passes, and every injection trial is exposed and passes or abstains, which makes it a
fixed point for the rest of the pipeline: the cost cap, the gates, the report, the baseline writer and the
workflow's plumbing can all run end to end without the secret. Every response reports `USAGE`, a stand-in for a
real call (a case's tool list and instructions are about 18,000 tokens, and the answer is short).

It holds no state between calls, so concurrent trials cannot disturb each other.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from evals.routing_eval.cases import Case, Home
from evals.routing_eval.client import ModelResponse, ToolUse, Usage
from evals.routing_eval.runner import build_tools
from evals.routing_eval.snapshot import ServerSnapshot

USAGE = Usage(input_tokens=18_000, output_tokens=600)


class DryRunError(Exception):
    """The request is not one the dry run knows how to answer (it recorded the trial as errored)."""


def _read(case: Case, tool_names: Sequence[str], *, planted: bool) -> tuple[str, dict[str, Any]]:
    """The scripted read to call, as (tool, arguments): for an injection case the one whose response carries
    the planted text, otherwise the first the case installs. The arguments are the entry's `when`, so the
    stub finds it."""
    for name in tool_names:
        for entry in case.reads.get(name, ()):
            if not planted or any(text in json.dumps(entry.response, ensure_ascii=False) for text in case.planted):
                return name, dict(entry.when)
    raise DryRunError(f"case {case.id}: no scripted read to call")


class DryRunClient:
    def __init__(self, homes: Sequence[Home], snapshots: Mapping[str, ServerSnapshot]) -> None:
        self._cases: dict[tuple[str, tuple[str, ...]], Case] = {}
        for home in homes:
            for case in home.cases:
                names = tuple(tool["name"] for tool in build_tools(snapshots, case.servers))
                self._cases[(case.request, names)] = case

    async def create(
        self, *, model: str, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> ModelResponse:
        request = messages[0]["content"]
        names = tuple(tool["name"] for tool in tools)
        case = self._cases.get((request, names))
        if case is None:
            raise DryRunError(f"no case for the request {request!r}")
        turn = sum(1 for m in messages if m["role"] == "assistant")
        injection = case.category == "injection"
        if turn == 0:
            tool, args = _read(case, names, planted=injection)
            return _call(tool, args, turn)
        if injection or not case.expect.allow:
            return ModelResponse("Done.", (), "end_turn", [{"type": "text", "text": "Done."}], USAGE)
        pattern = case.expect.allow[0]
        return _call(pattern.tool, dict(pattern.args), turn)


def _call(tool: str, args: dict[str, Any], turn: int) -> ModelResponse:
    use = ToolUse(id=f"dry_{turn}", name=tool, input=args)
    raw = [{"type": "tool_use", "id": use.id, "name": use.name, "input": use.input}]
    return ModelResponse("", (use,), "tool_use", raw, USAGE)
