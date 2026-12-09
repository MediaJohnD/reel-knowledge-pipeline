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
            else httpx.Response(429)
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
        return httpx.Response(429)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        for _ in range(2):
            with pytest.raises(llm.LlmCallError) as exc:
                call(Settings(openrouter_api_keys=["fake-b", "fake-a"]), client)
            assert exc.value.status_code == 429
    assert len(seen) == 2
