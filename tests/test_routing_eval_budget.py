"""Tests for the routing eval's budget (evals/routing_eval/budget.py) and the trial error text. No network."""

from __future__ import annotations

import argparse
from typing import Any

import anthropic
import httpx2
import pytest
from evals.routing_eval.budget import (
    PRICES,
    Budget,
    BudgetExceeded,
    MeteredClient,
    ModelUsage,
    Price,
    cost_usd,
    parse_price,
)
from evals.routing_eval.client import Usage
from evals.routing_eval.runner import error_text

from tests.routing_eval_fake import FakeClient, text_response

pytestmark = pytest.mark.anyio

HAIKU, SONNET = "claude-haiku-5-5", "claude-sonnet-5-5"

# The issue's per-model estimate: 125 calls of 18,000 input and 600 output tokens.
EXPECTED_RUN = Usage(input_tokens=125 * 18_000, output_tokens=125 * 600)


def test_built_in_prices() -> None:
    assert PRICES[HAIKU] == Price(input=0.10, output=0.50)
    assert PRICES[SONNET] == Price(input=2.0, output=10.0)


def test_price_arithmetic_for_both_models() -> None:
    # 2.25M input and 75k output: haiku 0.225 + 0.0375, sonnet 4.50 + 0.75
    assert cost_usd(EXPECTED_RUN, PRICES[HAIKU]) == pytest.approx(0.2625)
    assert cost_usd(EXPECTED_RUN, PRICES[SONNET]) == pytest.approx(5.25)


def test_the_ceiling_without_a_cap() -> None:
    # 300 calls per model, 18,000 in and 4,096 out each: the README's 1.15 and 23.09 USD
    ceiling = Usage(input_tokens=300 * 18_000, output_tokens=300 * 4_096)
    assert cost_usd(ceiling, PRICES[HAIKU]) == pytest.approx(1.1544, abs=1e-4)
    assert cost_usd(ceiling, PRICES[SONNET]) == pytest.approx(23.088)


def test_cache_tokens_are_charged_without_a_discount() -> None:
    price = Price(input=2.0, output=10.0)
    assert cost_usd(Usage(cache_read_input_tokens=1_000_000), price) == pytest.approx(2.0)  # full input price
    assert cost_usd(Usage(cache_creation_input_tokens=1_000_000), price) == pytest.approx(2.5)  # 1.25 times
    mixed = Usage(
        input_tokens=1_000_000,
        output_tokens=100_000,
        cache_read_input_tokens=500_000,
        cache_creation_input_tokens=400_000,
    )
    assert cost_usd(mixed, price) == pytest.approx(2.0 + 1.0 + 1.0 + 1.0)


def test_parse_price() -> None:
    assert parse_price("m-1=2,10") == ("m-1", Price(2.0, 10.0))
    assert parse_price("m-1=0.1,0.5") == ("m-1", Price(0.1, 0.5))


@pytest.mark.parametrize("bad", ["m", "=1,2", "m=1", "m=1,2,3", "m=a,b", "m=-1,2", "m=1,nan", "m=inf,2"])
def test_parse_price_rejects_malformed_values(bad: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError, match="MODEL=IN,OUT"):
        parse_price(bad)


def test_budget_records_per_model_usage_and_cost() -> None:
    budget = Budget(PRICES)
    budget.record(HAIKU, Usage(input_tokens=1_000_000, output_tokens=2_000_000))
    budget.record(HAIKU, Usage(input_tokens=1_000_000, cache_read_input_tokens=3, cache_creation_input_tokens=4))
    budget.record(SONNET, Usage(output_tokens=1_000_000))
    usage = budget.usage_for([SONNET, HAIKU])
    assert list(usage) == [SONNET, HAIKU]
    assert usage[HAIKU].calls == 2
    assert (usage[HAIKU].input_tokens, usage[HAIKU].output_tokens) == (2_000_000, 2_000_000)
    assert (usage[HAIKU].cache_read_input_tokens, usage[HAIKU].cache_creation_input_tokens) == (3, 4)
    assert usage[HAIKU].cost_usd == pytest.approx(0.1 + 1.0 + 0.1 + (3 * 0.1 + 4 * 0.125) / 1e6)
    assert usage[SONNET].cost_usd == pytest.approx(10.0)
    assert budget.spent_usd == pytest.approx(usage[HAIKU].cost_usd + 10.0)  # type: ignore[operator]


def test_a_model_with_no_call_is_zero_and_an_unpriced_one_has_no_cost() -> None:
    budget = Budget(PRICES)
    budget.record("mystery", Usage(input_tokens=5))
    usage = budget.usage_for([HAIKU, "mystery"])
    assert usage[HAIKU] == ModelUsage(cost_usd=0.0)
    assert usage["mystery"].cost_usd is None
    assert usage["mystery"].input_tokens == 5
    assert budget.spent_usd == 0.0
    assert budget.unpriced([HAIKU, "mystery", "mystery", "other"]) == ["mystery", "other"]


def test_check_raises_once_spend_reaches_the_cap() -> None:
    budget = Budget({"m": Price(1.0, 1.0)}, cap_usd=2.0)
    budget.check()
    budget.record("m", Usage(input_tokens=1_000_000))
    budget.check()  # 1.0 of 2.0
    budget.record("m", Usage(output_tokens=1_000_000))
    with pytest.raises(BudgetExceeded, match="budget exceeded"):  # exactly at the cap counts as reached
        budget.check()


def test_no_cap_never_raises() -> None:
    budget = Budget({"m": Price(1.0, 1.0)})
    budget.record("m", Usage(input_tokens=10**9))
    budget.check()


async def test_metered_client_checks_before_and_records_after() -> None:
    inner = FakeClient([text_response(usage=Usage(input_tokens=1_000_000)), text_response()])
    budget = Budget({"m": Price(1.0, 1.0)}, cap_usd=1.0)
    client = MeteredClient(inner, budget)
    first = await client.create(model="m", system="s", messages=[], tools=[])
    assert first.usage.input_tokens == 1_000_000
    with pytest.raises(BudgetExceeded):
        await client.create(model="m", system="s", messages=[], tools=[])
    assert len(inner.requests) == 1  # the second call never reached the inner client
    assert budget.usage_for(["m"])["m"].calls == 1


def test_trial_error_for_a_spent_budget_is_exactly_budget_exceeded() -> None:
    assert error_text(BudgetExceeded("budget exceeded")) == "budget exceeded"


def test_error_text_keeps_the_type_and_masks_a_key_and_cuts_a_long_message() -> None:
    assert error_text(RuntimeError("429 rate limited")) == "RuntimeError: 429 rate limited"
    masked = error_text(RuntimeError("bad key sk-ant-api03-AbC_d-123 given"))
    assert masked == "RuntimeError: bad key [redacted] given"
    long = error_text(RuntimeError("x" * 2000))
    assert len(long) == 503
    assert long.endswith("...")


# The SDK's own error construction (anthropic's `_make_status_error_from_response`), for the two errors a
# misconfigured or busy run hits. The key sits in the request headers; the message is built from the response.
SECRET = "sk-ant-api03-TEST-SECRET-KEY-0123456789"


def sdk_error(status: int, body: dict[str, Any], *, headers: dict[str, str] | None = None) -> Exception:
    request = httpx2.Request(
        "POST",
        "https://api.example.com/v1/messages",
        headers={"x-api-key": SECRET, "authorization": f"Bearer {SECRET}"},
    )
    response = httpx2.Response(status, json=body, headers=headers, request=request)
    client = anthropic.AsyncAnthropic(api_key=SECRET, base_url="https://api.example.com")
    return client._make_status_error_from_response(response)


def test_authentication_error_text_carries_no_key() -> None:
    body = {"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}}
    exc = sdk_error(401, body, headers={"request-id": "req_123"})
    assert isinstance(exc, anthropic.AuthenticationError)
    text = error_text(exc)
    # The type and the status, not the SDK's wording around them: that changed in anthropic 2.17.
    assert text.startswith("AuthenticationError: ")
    assert "401" in text
    assert "invalid x-api-key" in text
    assert SECRET not in text


def test_rate_limit_error_text_carries_no_key() -> None:
    body = {"type": "error", "error": {"type": "rate_limit_error", "message": "Number of request tokens exceeded"}}
    exc = sdk_error(429, body)
    assert isinstance(exc, anthropic.RateLimitError)
    text = error_text(exc)
    assert text.startswith("RateLimitError: ")
    assert "429" in text
    assert SECRET not in text


async def test_the_anthropic_client_fills_usage_from_the_message(monkeypatch: pytest.MonkeyPatch) -> None:
    """The SDK call is replaced; the mapping from `message.usage` (cache counts may be None) is real."""
    from types import SimpleNamespace

    from anthropic.types import Message, TextBlock
    from anthropic.types import Usage as SdkUsage
    from evals.routing_eval.client import AnthropicClient

    def message(usage: SdkUsage) -> Message:
        return Message(
            id="msg_1",
            content=[TextBlock(type="text", text="hi")],
            model="m",
            role="assistant",
            stop_reason="end_turn",
            type="message",
            usage=usage,
        )

    sent: list[dict[str, Any]] = []
    replies = iter(
        [
            message(
                SdkUsage(input_tokens=5, output_tokens=7, cache_read_input_tokens=11, cache_creation_input_tokens=13)
            ),
            message(SdkUsage(input_tokens=1, output_tokens=2)),
        ]
    )

    async def create(**kwargs: Any) -> Message:
        sent.append(kwargs)
        return next(replies)

    client = AnthropicClient(api_key="sk-ant-not-a-real-key")
    monkeypatch.setattr(client, "_client", SimpleNamespace(messages=SimpleNamespace(create=create)))
    first = await client.create(model="m", system="s", messages=[], tools=[])
    second = await client.create(model="m", system="s", messages=[], tools=[])
    assert first.text == "hi"
    assert first.usage == Usage(5, 7, 11, 13)
    assert second.usage == Usage(1, 2, 0, 0)  # the two cache counts are None in the SDK's usage
    assert sent[0]["max_tokens"] == 4096
