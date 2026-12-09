from datetime import UTC, datetime, timedelta

import httpx
import pytest

from reel_pipeline import llm_client as llm
from reel_pipeline.config import Settings, load_settings


@pytest.fixture(autouse=True)
def reset_keys(monkeypatch):
    monkeypatch.setattr(llm, "_openrouter_exhausted_keys", set())
    monkeypatch.setattr(llm, "_openrouter_exhausted_day", None)


def test_environment_keys(tmp_path):
    settings = load_settings(
        tmp_path / "missing.yaml",
        env={
            "OPENROUTER_API_KEY": "",
            "OPENROUTER_API_KEY_2": "fake-a",
            "OPENROUTER_API_KEY_3": "fake-a",
            "OPENROUTER_API_KEY_4": "ignored",
        },
    )
    assert settings.openrouter_api_keys == ["fake-a"]
    assert settings.require_openrouter_api_key() == "fake-a"
    assert load_settings(tmp_path / "missing.yaml", env={}).openrouter_api_keys == []
    settings = load_settings(
        tmp_path / "missing.yaml",
        env={
            "OPENROUTER_API_KEY": "fake-b",
            "OPENROUTER_API_KEY_2": "fake-a",
            "OPENROUTER_API_KEY_3": "fake-c",
        },
    )
    assert settings.openrouter_api_keys == ["fake-b", "fake-a", "fake-c"]


def call(settings, client, vision=False):
    if vision:
        return llm._call_openrouter_vision(
            settings, "hello", [], model="test:free", max_tokens=20, client=client
        )
    return llm._call_openrouter(settings, "hello", model="test:free", max_tokens=20, client=client)


@pytest.mark.parametrize("vision", [False, True])
def test_rotation_and_daily_memory(vision):
    settings = Settings(
        openrouter_api_key="fake-b", openrouter_api_keys=["fake-b", "fake-a", "fake-c"]
    )
    seen = []
    bodies = []

    def respond(request):
        key = request.headers["authorization"]
        seen.append(key)
        bodies.append(request.content)
        return (
            httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
            if key.endswith("fake-c")
            else httpx.Response(429, text="Rate limit exceeded: free-models-per-day")
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert call(settings, client, vision) == "ok"
        assert call(settings, client, not vision) == "ok"
        assert seen == ["Bearer fake-b", "Bearer fake-a", "Bearer fake-c", "Bearer fake-c"]
        assert bodies[0] == bodies[1] == bodies[2]
        llm._openrouter_exhausted_day = datetime.now(UTC).date() - timedelta(days=1)
        assert call(settings, client, vision) == "ok"
        assert seen[4:] == ["Bearer fake-b", "Bearer fake-a", "Bearer fake-c"]


@pytest.mark.parametrize("status", [400, 401, 403, 500])
@pytest.mark.parametrize("vision", [False, True])
def test_other_errors_do_not_rotate(status, vision):
    seen = []

    def respond(request):
        seen.append(request.headers["authorization"])
        return httpx.Response(status)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(llm.LlmCallError) as exc:
            call(Settings(openrouter_api_keys=["fake-b", "fake-a"]), client, vision)
    assert exc.value.status_code == status
    assert seen == ["Bearer fake-b"]
    assert not llm._openrouter_exhausted_keys


def test_all_exhausted_skips_network_on_later_calls():
    seen = []

    def respond(request):
        seen.append(request)
        return httpx.Response(429, text="Rate limit exceeded: free-models-per-day")

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        for _ in range(2):
            with pytest.raises(llm.LlmCallError) as exc:
                call(Settings(openrouter_api_keys=["fake-b", "fake-a"]), client)
            assert exc.value.status_code == 429
    assert len(seen) == 2


@pytest.mark.parametrize(
    "body",
    [
        "Rate limit exceeded: free-models-per-minute",
        "Upstream provider rate limit",
        "",
        "invalid json {",
    ],
)
def test_transient_rotates_without_exhaustion(body):
    seen = []

    def respond(request):
        seen.append(request.headers["authorization"])
        if len(seen) == 1:
            return httpx.Response(429, text=body)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert call(Settings(openrouter_api_keys=["fake-a", "fake-b"]), client) == "ok"
    assert seen == ["Bearer fake-a", "Bearer fake-b"]
    assert not llm._openrouter_exhausted_keys


def test_all_transient_retries_first_available_key(monkeypatch):
    seen = []
    sleeps = []
    monkeypatch.setattr(llm.time, "sleep", sleeps.append)
    llm._openrouter_exhausted_day = datetime.now(UTC).date()
    llm._openrouter_exhausted_keys.add("fake-old")

    def respond(request):
        seen.append((request.headers["authorization"], llm._retry_rate_limits.get()))
        if len(seen) <= 3:
            return httpx.Response(429, text="Upstream rate limit")
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert call(Settings(openrouter_api_keys=["fake-old", "fake-a", "fake-b"]), client) == "ok"
    assert seen == [
        ("Bearer fake-a", False),
        ("Bearer fake-b", False),
        ("Bearer fake-a", True),
        ("Bearer fake-a", True),
    ]
    assert sleeps == [5.0]
    assert llm._openrouter_exhausted_keys == {"fake-old"}


@pytest.mark.parametrize("body", ["FREE-MODELS-PER-DAY", "Free models per day"])
@pytest.mark.parametrize("as_json", [False, True])
def test_daily_body_exhausts(body, as_json):
    def respond(request):
        if as_json:
            return httpx.Response(429, json={"error": {"message": body}})
        return httpx.Response(429, text=body)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(llm.LlmCallError):
            call(Settings(openrouter_api_keys=["fake-a"]), client)
    assert llm._openrouter_exhausted_keys == {"fake-a"}


@pytest.mark.parametrize(
    "remaining,reset,daily",
    [
        ("0", "7200", True),
        ("0", "3600", False),
        ("0", "60", False),
        ("1", "7200", False),
        ("0", "invalid", False),
        ("0", "", False),
    ],
)
def test_daily_reset_headers(monkeypatch, remaining, reset, daily):
    monkeypatch.setattr(llm.time, "time", lambda: 1000000.0)
    monkeypatch.setattr(llm.time, "sleep", lambda _: None)
    reset_header = str(1000000 + int(reset)) if reset.isdigit() else reset

    def respond(request):
        return httpx.Response(
            429,
            headers={
                "X-RateLimit-Remaining": remaining,
                "X-RateLimit-Reset": reset_header,
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(llm.LlmCallError):
            call(Settings(openrouter_api_keys=["fake-a"]), client)
    assert ("fake-a" in llm._openrouter_exhausted_keys) is daily


@pytest.mark.parametrize("retry_enabled", [False, True])
def test_persistent_transient_preserves_retry_policy(monkeypatch, retry_enabled):
    sleeps = []
    seen = []
    monkeypatch.setattr(llm.time, "sleep", sleeps.append)

    def respond(request):
        seen.append(request.headers["authorization"])
        return httpx.Response(429, text="upstream provider limit")

    token = llm._retry_rate_limits.set(retry_enabled)
    try:
        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            with pytest.raises(llm.LlmCallError) as exc:
                call(Settings(openrouter_api_keys=["fake-a", "fake-b"]), client)
        assert exc.value.status_code == 429
        assert llm._retry_rate_limits.get() is retry_enabled
    finally:
        llm._retry_rate_limits.reset(token)
    assert seen == ["Bearer fake-a", "Bearer fake-b"] + ["Bearer fake-a"] * (
        4 if retry_enabled else 1
    )
    assert sleeps == ([5.0, 10.0, 20.0] if retry_enabled else [])
    assert not llm._openrouter_exhausted_keys


def test_unreadable_body_uses_headers():
    response = httpx.Response(429, stream=httpx.ByteStream(b"unread"))
    assert not llm._openrouter_daily_cap(response)
    response.headers.update(
        {
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": str(datetime.now(UTC).timestamp() + 7200),
        }
    )
    assert llm._openrouter_daily_cap(response)
    response.close()


def test_per_minute_reset_in_milliseconds_is_not_daily_cap():
    import time

    import httpx

    from reel_pipeline.llm_client import _openrouter_daily_cap

    reset_ms = str(int((time.time() + 30) * 1000))
    resp = httpx.Response(
        429,
        headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": reset_ms},
        text="Rate limit exceeded: free-models-per-min",
    )
    assert _openrouter_daily_cap(resp) is False
