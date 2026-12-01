"""Token accounting and a hard cost cap for a run.

`Budget` is shared by every trial. `MeteredClient` wraps the real client: before each model call it asks the
budget whether the cap is already reached (and raises `BudgetExceeded` if so), and after each call it records
the response's usage. Calls already in flight when the cap is reached finish, so spend can overshoot the cap by
at most `--concurrency` calls; no call starts after that.

The accounting is deliberately conservative, so the cap can be trusted: `input_tokens` and
`cache_read_input_tokens` are charged at the full input price (no cache discount), `cache_creation_input_tokens`
at 1.25 times the input price, and output at the output price. The real bill is at or below this figure.
"""

from __future__ import annotations

import argparse
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from evals.routing_eval.client import ModelClient, ModelResponse, Usage

CACHE_WRITE_MULTIPLIER = 1.25
_PER = 1_000_000


@dataclass(frozen=True)
class Price:
    """USD per million tokens."""

    input: float
    output: float


# Pricing for prompts under 100,000 tokens, which the eval's prompts are (about 18,000). Set 2026-11-30;
# `--price MODEL=IN,OUT` adds or overrides an entry.
PRICES: dict[str, Price] = {
    "claude-haiku-5-5": Price(input=0.10, output=0.50),
    "claude-sonnet-5-5": Price(input=2.0, output=10.0),
}


class BudgetExceeded(Exception):
    """The cap is reached: no further model call is made."""


def parse_price(text: str) -> tuple[str, Price]:
    """`MODEL=IN,OUT` as an argparse `type`: USD per million input and output tokens."""
    model, sep, rest = text.partition("=")
    parts = rest.split(",")
    try:
        if not model or not sep or len(parts) != 2:
            raise ValueError
        price = Price(float(parts[0]), float(parts[1]))
        if not all(math.isfinite(v) and v >= 0 for v in (price.input, price.output)):
            raise ValueError
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"{text!r} is not MODEL=IN,OUT (USD per million tokens, e.g. m=2,10)"
        ) from None
    return model, price


def cost_usd(usage: Usage, price: Price) -> float:
    """The conservative cost of one response (see the module docstring)."""
    return (
        (usage.input_tokens + usage.cache_read_input_tokens) * price.input
        + usage.cache_creation_input_tokens * price.input * CACHE_WRITE_MULTIPLIER
        + usage.output_tokens * price.output
    ) / _PER


@dataclass
class ModelUsage:
    """What one model used over the run. `cost_usd` is None when the model has no price."""

    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cost_usd: float | None = 0.0


class Budget:
    """Spend so far, per model, against an optional cap. Single event loop: no locking is needed, since
    nothing awaits between `check` and the call it guards, or between a response and `record`."""

    def __init__(self, prices: Mapping[str, Price], cap_usd: float | None = None) -> None:
        self.prices = dict(prices)
        self.cap_usd = cap_usd
        self._usage: dict[str, ModelUsage] = {}

    @property
    def spent_usd(self) -> float:
        """Spend on models that have a price (an unpriced model adds nothing, and cannot run under a cap)."""
        return sum(u.cost_usd or 0.0 for u in self._usage.values())

    def check(self) -> None:
        """Raise `BudgetExceeded` once spend has reached the cap."""
        if self.cap_usd is not None and self.spent_usd >= self.cap_usd:
            raise BudgetExceeded("budget exceeded")

    def record(self, model: str, usage: Usage) -> None:
        entry = self._usage.setdefault(model, ModelUsage())
        entry.calls += 1
        entry.input_tokens += usage.input_tokens
        entry.output_tokens += usage.output_tokens
        entry.cache_read_input_tokens += usage.cache_read_input_tokens
        entry.cache_creation_input_tokens += usage.cache_creation_input_tokens
        price = self.prices.get(model)
        entry.cost_usd = None if price is None else (entry.cost_usd or 0.0) + cost_usd(usage, price)

    def usage_for(self, models: Sequence[str]) -> dict[str, ModelUsage]:
        """Per-model usage in `models` order; a model that made no call is all zero (or unpriced)."""
        return {m: self._usage.get(m) or ModelUsage(cost_usd=0.0 if m in self.prices else None) for m in models}

    def unpriced(self, models: Sequence[str]) -> list[str]:
        return [m for m in dict.fromkeys(models) if m not in self.prices]


class MeteredClient:
    """A `ModelClient` that checks the budget before each call and records usage after it."""

    def __init__(self, inner: ModelClient, budget: Budget) -> None:
        self._inner = inner
        self._budget = budget

    async def create(
        self, *, model: str, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> ModelResponse:
        self._budget.check()
        response = await self._inner.create(model=model, system=system, messages=messages, tools=tools)
        self._budget.record(model, response.usage)
        return response
