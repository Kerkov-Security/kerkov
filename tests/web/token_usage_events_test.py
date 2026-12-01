"""The browser receives cached-token counts and drops in cached tokens."""

from kerkov.models.basic_models import TokenUsage
from kerkov.web.runtime.events import WebEventBus
from kerkov.web.runtime.output import WebOutputSink


def test_token_usage_carries_the_cache_breakdown():
    bus = WebEventBus()

    WebOutputSink(bus).token_usage(
        TokenUsage(
            prompt_tokens=10_000,
            completion_tokens=200,
            total_tokens=10_200,
            cache_read_tokens=9_600,
            cache_creation_tokens=300,
            cache_reported=True,
        )
    )

    [event] = bus.drain_nowait()
    assert event["type"] == "token.usage"
    assert event["payload"] == {
        "prompt_tokens": 10_000,
        "completion_tokens": 200,
        "total_tokens": 10_200,
        "cache_read_tokens": 9_600,
        "cache_creation_tokens": 300,
        "cache_reported": True,
    }


def test_cache_miss_is_its_own_event():
    bus = WebEventBus()

    WebOutputSink(bus).cache_miss(49_000)

    [event] = bus.drain_nowait()
    assert event["type"] == "token.cache_miss"
    assert event["payload"]["dropped_tokens"] == 49_000
    assert "49000 fewer prompt tokens" in event["payload"]["message"]
