from __future__ import annotations

import json
import time

import httpx
import pytest
import respx

from reel_pipeline.config import LlmConfig, Settings, WaterfallStep
from reel_pipeline.llm_client import (
    LlmCallError,
    _rate_limit_wait,
    _seconds_to_wait,
    call_llm,
    describe_images,
)


@pytest.fixture
def no_sleep(monkeypatch):
    """Skip the real throttle and rate-limit waits, about 80 s of the suite otherwise."""
    monkeypatch.setattr("reel_pipeline.llm_client.time.sleep", lambda _seconds: None)


def test_call_llm_dispatches_to_ollama(tmp_path):
    settings = Settings(
        project_root=tmp_path,
        llm=LlmConfig(provider="ollama", ollama_host="http://localhost:11434"),
    )

    with respx.mock:
        respx.post("http://localhost:11434/api/chat").mock(
            return_value=httpx.Response(200, json={"message": {"content": "hello from ollama"}})
        )
        result = call_llm(settings, "prompt text", model="qwen2.5:14b", max_tokens=100)

    assert result == "hello from ollama"


def test_call_llm_ollama_raises_clear_error_on_failure(tmp_path):
    settings = Settings(
        project_root=tmp_path,
        llm=LlmConfig(provider="ollama", ollama_host="http://localhost:11434"),
    )

    with respx.mock:
        respx.post("http://localhost:11434/api/chat").mock(
            return_value=httpx.Response(500, json={"error": "model not found"})
        )
        with pytest.raises(LlmCallError, match="Ollama"):
            call_llm(settings, "prompt text", model="missing-model", max_tokens=100)


def test_call_llm_dispatches_to_anthropic(tmp_path):
    settings = Settings(project_root=tmp_path, llm=LlmConfig(provider="anthropic"))
    settings.anthropic_api_key = "sk-ant-test"

    with respx.mock:
        respx.post("https://api.anthropic.com/v1/messages").mock(
            return_value=httpx.Response(
                200, json={"content": [{"type": "text", "text": "hello from claude"}]}
            )
        )
        result = call_llm(settings, "prompt text", model="claude-sonnet-4-5", max_tokens=100)

    assert result == "hello from claude"


def test_call_llm_anthropic_static_prefix_sets_cached_system_block(tmp_path):
    settings = Settings(project_root=tmp_path, llm=LlmConfig(provider="anthropic"))
    settings.anthropic_api_key = "sk-ant-test"

    with respx.mock:
        route = respx.post("https://api.anthropic.com/v1/messages").mock(
            return_value=httpx.Response(
                200, json={"content": [{"type": "text", "text": "hello from claude"}]}
            )
        )
        call_llm(
            settings,
            "prompt text",
            model="claude-sonnet-4-5",
            max_tokens=100,
            static_prefix="shared instructions",
        )

    sent = json.loads(route.calls.last.request.content)
    assert sent["system"] == [
        {
            "type": "text",
            "text": "shared instructions",
            "cache_control": {"type": "ephemeral"},
        }
    ]
    assert sent["messages"] == [{"role": "user", "content": "prompt text"}]


def test_call_llm_anthropic_omits_system_without_static_prefix(tmp_path):
    settings = Settings(project_root=tmp_path, llm=LlmConfig(provider="anthropic"))
    settings.anthropic_api_key = "sk-ant-test"

    with respx.mock:
        route = respx.post("https://api.anthropic.com/v1/messages").mock(
            return_value=httpx.Response(
                200, json={"content": [{"type": "text", "text": "hello from claude"}]}
            )
        )
        call_llm(settings, "prompt text", model="claude-sonnet-4-5", max_tokens=100)

    assert "system" not in json.loads(route.calls.last.request.content)


def test_call_llm_groq_static_prefix_precedes_prompt(tmp_path):
    settings = Settings(project_root=tmp_path, llm=LlmConfig(provider="groq"))
    settings.groq_api_key = "gsk-test"

    with respx.mock:
        route = respx.post("https://api.groq.com/openai/v1/chat/completions").mock(
            return_value=httpx.Response(200, json={"choices": [{"message": {"content": "hello"}}]})
        )
        call_llm(
            settings,
            "variable part",
            model="llama-3.1-8b-instant",
            max_tokens=100,
            static_prefix="shared instructions",
        )

    sent = json.loads(route.calls.last.request.content)
    content = sent["messages"][0]["content"]
    assert content.startswith("shared instructions")
    assert content.endswith("variable part")


def test_call_llm_dispatches_to_groq(tmp_path):
    settings = Settings(project_root=tmp_path, llm=LlmConfig(provider="groq"))
    settings.groq_api_key = "gsk-test"

    with respx.mock:
        respx.post("https://api.groq.com/openai/v1/chat/completions").mock(
            return_value=httpx.Response(
                200, json={"choices": [{"message": {"content": "hello from groq"}}]}
            )
        )
        result = call_llm(settings, "prompt text", model="llama-3.1-8b-instant", max_tokens=100)

    assert result == "hello from groq"


def test_call_llm_groq_never_sends_reasoning_format(tmp_path, no_sleep):
    """Groq 400s on reasoning_format for non-reasoning models, and on "raw"
    specifically for gpt-oss-120b (verified live 2026-08-15) - sending it at
    all made the whole provider unusable. Covers the vision path too, which
    used to send it as well.
    """
    settings = Settings(project_root=tmp_path, llm=LlmConfig(provider="groq"))
    settings.groq_api_key = "gsk-test"
    image = tmp_path / "frame.jpg"
    image.write_bytes(b"\xff\xd8\xff\xdb-not-a-real-jpeg")

    with respx.mock:
        route = respx.post("https://api.groq.com/openai/v1/chat/completions").mock(
            return_value=httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
        )
        call_llm(settings, "prompt", model="openai/gpt-oss-120b", max_tokens=100)
        call_llm(settings, "prompt", model="openai/gpt-oss-120b", max_tokens=100, json_mode=True)
        describe_images(settings, "prompt", [image], model="qwen/qwen3.6-27b", max_tokens=100)

    assert route.call_count == 3
    for call in route.calls:
        assert "reasoning_format" not in json.loads(call.request.content)


def test_call_llm_groq_strips_think_block_from_reasoning_models(tmp_path):
    settings = Settings(project_root=tmp_path, llm=LlmConfig(provider="groq"))
    settings.groq_api_key = "gsk-test"
    raw_content = "\n<think>\nreasoning about the answer\n</think>\n\nhello from qwen"

    with respx.mock:
        respx.post("https://api.groq.com/openai/v1/chat/completions").mock(
            return_value=httpx.Response(
                200, json={"choices": [{"message": {"content": raw_content}}]}
            )
        )
        result = call_llm(settings, "prompt text", model="qwen/qwen3.6-27b", max_tokens=100)

    # Still inlined by qwen/qwen3.6-27b as of 2026-08-15 with no
    # reasoning_format sent at all - see test_call_llm_groq_never_sends_reasoning_format.
    assert result == "hello from qwen"


def test_call_llm_groq_truncated_reasoning_raises_instead_of_leaking_fragment(tmp_path):
    # max_tokens exhausted mid-reasoning, before a closing </think> ever
    # appeared - found live 2026-08-12. There's no confirmed answer text, so
    # this must be a real, diagnosable failure, not a silently "successful"
    # call returning a chopped-off reasoning fragment as the answer.
    settings = Settings(project_root=tmp_path, llm=LlmConfig(provider="groq"))
    settings.groq_api_key = "gsk-test"
    truncated = "\n<think>\nStill reasoning and ran out of budget"

    with respx.mock:
        respx.post("https://api.groq.com/openai/v1/chat/completions").mock(
            return_value=httpx.Response(
                200, json={"choices": [{"message": {"content": truncated}}]}
            )
        )
        with pytest.raises(LlmCallError, match="no text content"):
            call_llm(settings, "prompt text", model="qwen/qwen3.6-27b", max_tokens=50)


def test_gemini_key_goes_in_a_header_and_never_into_an_error_message(tmp_path, no_sleep):
    """A ?key= query param leaks into httpx's HTTPStatusError message, which
    this module wraps into LlmCallError -> record.error ->
    data/inbox/needs-attention.txt. That wrote the real key to disk twice on
    2026-08-12. Covers the vision path too, and asserts on the failure path
    specifically - that is the one that actually leaked.
    """
    settings = Settings(project_root=tmp_path, llm=LlmConfig(provider="gemini"))
    settings.gemini_api_key = "gemini-secret-value"
    image = tmp_path / "frame.jpg"
    image.write_bytes(b"\xff\xd8\xff\xdb-not-a-real-jpeg")
    endpoint = (
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
    )

    with respx.mock:
        route = respx.post(endpoint).mock(return_value=httpx.Response(503))
        for call in (
            lambda: call_llm(settings, "p", model="gemini-2.5-flash", max_tokens=10),
            lambda: describe_images(
                settings, "p", [image], model="gemini-2.5-flash", max_tokens=10
            ),
        ):
            with pytest.raises(LlmCallError) as excinfo:
                call()
            assert "gemini-secret-value" not in str(excinfo.value)

    assert route.call_count == 2
    for sent in route.calls:
        assert "key=" not in str(sent.request.url)
        assert sent.request.headers["x-goog-api-key"] == "gemini-secret-value"


def test_call_llm_dispatches_to_gemini(tmp_path):
    settings = Settings(project_root=tmp_path, llm=LlmConfig(provider="gemini"))
    settings.gemini_api_key = "gemini-test-key"

    with respx.mock:
        respx.post(
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
        ).mock(
            return_value=httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": "hello from gemini"}]}}]},
            )
        )
        result = call_llm(settings, "prompt text", model="gemini-2.5-flash", max_tokens=100)

    assert result == "hello from gemini"


def test_call_llm_gemini_max_tokens_exhaustion_raises_diagnosable_error(tmp_path):
    # Gemini 2.5's internal "thinking" can consume the whole max_tokens budget
    # before any answer text - finishReason="MAX_TOKENS" with empty parts.
    # Found live 2026-08-12 testing the vision path; the error should say what
    # actually happened instead of dumping the raw response payload.
    settings = Settings(project_root=tmp_path, llm=LlmConfig(provider="gemini"))
    settings.gemini_api_key = "gemini-test-key"

    with respx.mock:
        respx.post(
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
        ).mock(
            return_value=httpx.Response(
                200,
                json={"candidates": [{"content": {"role": "model"}, "finishReason": "MAX_TOKENS"}]},
            )
        )
        with pytest.raises(LlmCallError, match="max_tokens was exhausted"):
            call_llm(settings, "prompt text", model="gemini-2.5-flash", max_tokens=50)


def test_call_llm_groq_json_mode_sets_response_format(tmp_path):
    settings = Settings(project_root=tmp_path, llm=LlmConfig(provider="groq"))
    settings.groq_api_key = "gsk-test"

    with respx.mock:
        route = respx.post("https://api.groq.com/openai/v1/chat/completions").mock(
            return_value=httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})
        )
        call_llm(
            settings, "prompt text", model="llama-3.1-8b-instant", max_tokens=100, json_mode=True
        )

    sent = json.loads(route.calls.last.request.content)
    assert sent["response_format"] == {"type": "json_object"}
    # "raw" reasoning_format isn't supported alongside JSON mode.
    assert "reasoning_format" not in sent


def test_call_llm_groq_omits_response_format_by_default(tmp_path):
    settings = Settings(project_root=tmp_path, llm=LlmConfig(provider="groq"))
    settings.groq_api_key = "gsk-test"

    with respx.mock:
        route = respx.post("https://api.groq.com/openai/v1/chat/completions").mock(
            return_value=httpx.Response(200, json={"choices": [{"message": {"content": "hello"}}]})
        )
        call_llm(settings, "prompt text", model="llama-3.1-8b-instant", max_tokens=100)

    assert "response_format" not in json.loads(route.calls.last.request.content)


def test_call_llm_gemini_json_mode_sets_response_mime_type(tmp_path):
    settings = Settings(project_root=tmp_path, llm=LlmConfig(provider="gemini"))
    settings.gemini_api_key = "gemini-test-key"

    with respx.mock:
        route = respx.post(
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
        ).mock(
            return_value=httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": "{}"}]}}]},
            )
        )
        call_llm(settings, "prompt text", model="gemini-2.5-flash", max_tokens=100, json_mode=True)

    sent = json.loads(route.calls.last.request.content)
    assert sent["generationConfig"]["response_mime_type"] == "application/json"


def test_call_llm_raises_for_unknown_provider(tmp_path):
    settings = Settings(project_root=tmp_path, llm=LlmConfig(provider="not-a-real-provider"))

    with pytest.raises(ValueError, match="not-a-real-provider"):
        call_llm(settings, "prompt text", model="whatever", max_tokens=100)


def test_seconds_to_wait_is_zero_on_first_call():
    assert _seconds_to_wait(min_interval=2.0, elapsed_since_last_call=None) == 0.0


def test_seconds_to_wait_is_zero_when_interval_disabled():
    assert _seconds_to_wait(min_interval=0.0, elapsed_since_last_call=0.0) == 0.0


def test_seconds_to_wait_returns_remaining_gap():
    assert _seconds_to_wait(min_interval=2.0, elapsed_since_last_call=0.5) == 1.5


def test_seconds_to_wait_is_zero_once_interval_has_elapsed():
    assert _seconds_to_wait(min_interval=2.0, elapsed_since_last_call=5.0) == 0.0


def test_call_llm_throttles_consecutive_calls_to_same_provider(tmp_path):
    settings = Settings(
        project_root=tmp_path,
        llm=LlmConfig(provider="ollama", min_interval_seconds={"ollama": 0.2}),
    )

    with respx.mock:
        respx.post("http://localhost:11434/api/chat").mock(
            return_value=httpx.Response(200, json={"message": {"content": "ok"}})
        )
        start = time.monotonic()
        call_llm(settings, "first", model="m", max_tokens=10)
        call_llm(settings, "second", model="m", max_tokens=10)
        elapsed = time.monotonic() - start

    assert elapsed >= 0.2


def test_rate_limit_wait_honours_retry_after_header():
    response = httpx.Response(429, headers={"retry-after": "7"})
    assert _rate_limit_wait(response, attempt=0) == 7.0


def test_rate_limit_wait_backs_off_without_a_usable_retry_after():
    # An HTTP-date Retry-After (also legal) is unparseable as seconds, so it
    # must fall back to the schedule rather than blow up.
    response = httpx.Response(429, headers={"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"})
    assert _rate_limit_wait(response, attempt=0) == 5.0
    assert _rate_limit_wait(response, attempt=2) == 20.0


def test_call_llm_retries_a_429_and_succeeds(tmp_path, monkeypatch):
    settings = Settings(
        project_root=tmp_path,
        llm=LlmConfig(provider="groq", min_interval_seconds={"groq": 0.0}),
    )
    settings.groq_api_key = "gsk-test"
    monkeypatch.setattr("reel_pipeline.llm_client.time.sleep", lambda _seconds: None)

    with respx.mock:
        route = respx.post("https://api.groq.com/openai/v1/chat/completions").mock(
            side_effect=[
                httpx.Response(429, headers={"retry-after": "1"}),
                httpx.Response(200, json={"choices": [{"message": {"content": "recovered"}}]}),
            ]
        )
        result = call_llm(settings, "prompt", model="gpt-oss-120b", max_tokens=100)

    assert result == "recovered"
    assert route.call_count == 2


def test_call_llm_gives_up_on_a_persistent_429(tmp_path, monkeypatch):
    settings = Settings(
        project_root=tmp_path,
        llm=LlmConfig(provider="groq", min_interval_seconds={"groq": 0.0}),
    )
    settings.groq_api_key = "gsk-test"
    monkeypatch.setattr("reel_pipeline.llm_client.time.sleep", lambda _seconds: None)

    with respx.mock:
        route = respx.post("https://api.groq.com/openai/v1/chat/completions").mock(
            return_value=httpx.Response(429)
        )
        with pytest.raises(LlmCallError, match="429"):
            call_llm(settings, "prompt", model="gpt-oss-120b", max_tokens=100)

    assert route.call_count == 1 + 3  # initial attempt plus _RATE_LIMIT_RETRIES


def test_call_llm_does_not_sleep_out_a_quota_length_retry_after(tmp_path, monkeypatch):
    """A daily-quota Retry-After must fail fast for the item-level retry to
    handle, not stall the whole run_once() pass.
    """
    settings = Settings(
        project_root=tmp_path,
        llm=LlmConfig(provider="groq", min_interval_seconds={"groq": 0.0}),
    )
    settings.groq_api_key = "gsk-test"
    slept: list[float] = []
    monkeypatch.setattr("reel_pipeline.llm_client.time.sleep", slept.append)

    with respx.mock:
        route = respx.post("https://api.groq.com/openai/v1/chat/completions").mock(
            return_value=httpx.Response(429, headers={"retry-after": "3600"})
        )
        with pytest.raises(LlmCallError, match="429"):
            call_llm(settings, "prompt", model="gpt-oss-120b", max_tokens=100)

    assert route.call_count == 1
    assert slept == []


def test_provider_402_is_flagged_as_an_account_level_error(tmp_path):
    """A 402 says the account is out of credit, not that this prompt is bad -
    a dead-provider outage. Callers need to tell the two apart, so the
    status code has to survive the wrap into LlmCallError.
    """
    settings = Settings(project_root=tmp_path, llm=LlmConfig(provider="groq"))
    settings.groq_api_key = "gsk-test"

    with respx.mock:
        respx.post("https://api.groq.com/openai/v1/chat/completions").mock(
            return_value=httpx.Response(402, json={"error": "payment required"})
        )
        with pytest.raises(LlmCallError) as excinfo:
            call_llm(settings, "prompt text", model="openai/gpt-oss-120b", max_tokens=100)

    assert excinfo.value.status_code == 402
    assert excinfo.value.is_account_level


@pytest.mark.parametrize("status", [401, 403])
def test_auth_failures_are_also_account_level(tmp_path, status):
    settings = Settings(project_root=tmp_path, llm=LlmConfig(provider="groq"))
    settings.groq_api_key = "gsk-test"

    with respx.mock:
        respx.post("https://api.groq.com/openai/v1/chat/completions").mock(
            return_value=httpx.Response(status, json={"error": "nope"})
        )
        with pytest.raises(LlmCallError) as excinfo:
            call_llm(settings, "prompt text", model="openai/gpt-oss-120b", max_tokens=100)

    assert excinfo.value.is_account_level


def test_server_errors_are_not_account_level(tmp_path):
    """A 500 is the provider having a bad moment, not the account being shut
    off - it must stay item-attributable so retries still count against it.
    """
    settings = Settings(project_root=tmp_path, llm=LlmConfig(provider="groq"))
    settings.groq_api_key = "gsk-test"

    with respx.mock:
        respx.post("https://api.groq.com/openai/v1/chat/completions").mock(
            return_value=httpx.Response(500, json={"error": "boom"})
        )
        with pytest.raises(LlmCallError) as excinfo:
            call_llm(settings, "prompt text", model="openai/gpt-oss-120b", max_tokens=100)

    assert excinfo.value.status_code == 500
    assert not excinfo.value.is_account_level


def test_non_http_failures_have_no_status_and_are_not_account_level(tmp_path):
    """A connection error never reached the provider, so there is no status to
    read - is_account_level must not blow up on the None.
    """
    settings = Settings(
        project_root=tmp_path,
        llm=LlmConfig(provider="ollama", ollama_host="http://localhost:11434"),
    )

    with respx.mock:
        respx.post("http://localhost:11434/api/chat").mock(
            side_effect=httpx.ConnectError("connection refused")
        )
        with pytest.raises(LlmCallError) as excinfo:
            call_llm(settings, "prompt text", model="qwen2.5:14b", max_tokens=100)

    assert excinfo.value.status_code is None
    assert not excinfo.value.is_account_level


def test_http_error_message_includes_the_provider_response_body(tmp_path):
    """httpx's HTTPStatusError string is only "Client error '400 Bad Request'
    for url ..." - the body, which is the part that says *why*, is dropped. The
    Ollama vision path then appended its own guess ("Is Ollama running, and is
    the model pulled?"), so needs-attention.txt recorded a cause that was not
    merely vague but wrong: verified 2026-08-21 that Ollama was running and the
    model was pulled, while the real error was a context overflow on a 20-image
    carousel. Every provider goes through _post_json, so this is asserted once.
    """
    settings = Settings(
        project_root=tmp_path,
        llm=LlmConfig(provider="ollama", ollama_host="http://localhost:11434"),
    )
    image = tmp_path / "frame.jpg"
    image.write_bytes(b"fake-jpg-bytes")

    with respx.mock:
        respx.post("http://localhost:11434/api/chat").mock(
            return_value=httpx.Response(
                400,
                json={
                    "error": {
                        "code": 400,
                        "message": (
                            "request (20667 tokens) exceeds the available "
                            "context size (16384 tokens), try increasing it"
                        ),
                        "type": "exceed_context_size_error",
                    }
                },
            )
        )
        with pytest.raises(LlmCallError, match="exceeds the available context size"):
            describe_images(settings, "p", [image], model="mistral-small3.1", max_tokens=100)


def test_http_error_body_does_not_leak_an_api_key_the_provider_echoed_back(tmp_path):
    """Including the response body re-opens the leak path closed on 2026-08-12
    (LlmCallError -> record.error -> needs-attention.txt on disk) if a provider
    quotes the credential back in its error text. Auth always travels as a
    request header here, so any header value appearing in the body is scrubbed.
    """
    settings = Settings(project_root=tmp_path, llm=LlmConfig(provider="groq"))
    settings.groq_api_key = "gsk-secret-value-1234"

    with respx.mock:
        respx.post("https://api.groq.com/openai/v1/chat/completions").mock(
            return_value=httpx.Response(
                401,
                json={"error": {"message": "Invalid API key: gsk-secret-value-1234"}},
            )
        )
        with pytest.raises(LlmCallError) as excinfo:
            call_llm(settings, "prompt text", model="openai/gpt-oss-120b", max_tokens=10)

    message = str(excinfo.value)
    assert "gsk-secret-value-1234" not in message
    # The body still has to arrive - proving it was included, then scrubbed,
    # rather than dropped wholesale (which would pass the leak check trivially).
    assert "Invalid API key" in message


def test_request_level_4xx_is_terminal(tmp_path):
    """A 400 means the provider understood the request and rejected it - the
    same bytes get the same answer on attempt 5, so the retry budget is pure
    delay. This is the 2026-08-21 vision 400, which took ~27h to reach a
    verdict it could have reached at once.
    """
    settings = Settings(project_root=tmp_path, llm=LlmConfig(provider="groq"))
    settings.groq_api_key = "gsk-test"

    with respx.mock:
        respx.post("https://api.groq.com/openai/v1/chat/completions").mock(
            return_value=httpx.Response(400, json={"error": "bad request"})
        )
        with pytest.raises(LlmCallError) as excinfo:
            call_llm(settings, "prompt text", model="openai/gpt-oss-120b", max_tokens=100)

    assert excinfo.value.status_code == 400
    assert excinfo.value.is_terminal
    assert not excinfo.value.is_account_level


@pytest.mark.parametrize("status", [408, 429])
def test_transient_client_errors_are_not_terminal(tmp_path, status, no_sleep):
    """408 and 429 are 4xx that genuinely change on retry - they must stay on
    the normal backoff rather than being parked immediately.
    """
    settings = Settings(project_root=tmp_path, llm=LlmConfig(provider="groq"))
    settings.groq_api_key = "gsk-test"

    with respx.mock:
        respx.post("https://api.groq.com/openai/v1/chat/completions").mock(
            return_value=httpx.Response(status, json={"error": "slow down"})
        )
        with pytest.raises(LlmCallError) as excinfo:
            call_llm(settings, "prompt text", model="openai/gpt-oss-120b", max_tokens=100)

    assert not excinfo.value.is_terminal


def test_account_level_and_server_errors_are_not_terminal(tmp_path):
    """The two categories that already have their own handling must not be
    swallowed by the terminal branch: an account failure is not this item's
    fault, and a 500 is worth retrying.
    """
    assert not LlmCallError("no credit", status_code=402).is_terminal
    assert not LlmCallError("auth", status_code=401).is_terminal
    assert not LlmCallError("boom", status_code=500).is_terminal
    assert not LlmCallError("connection reset").is_terminal


def test_call_llm_waterfall_falls_through_a_dead_provider(tmp_path):
    """A 402 (dead OpenRouter key) on the first step must not fail the call -
    the next step in text_waterfall should serve it instead.
    """
    settings = Settings(
        project_root=tmp_path,
        llm=LlmConfig(
            provider="groq",
            text_waterfall=[
                WaterfallStep(provider="openrouter", model="openai/gpt-oss-120b:free"),
                WaterfallStep(provider="groq", model="openai/gpt-oss-120b"),
            ],
        ),
    )
    settings.openrouter_api_key = "dead-key"
    settings.groq_api_key = "gsk-test"

    with respx.mock:
        respx.post("https://openrouter.ai/api/v1/chat/completions").mock(
            return_value=httpx.Response(402, json={"error": "Payment Required"})
        )
        respx.post("https://api.groq.com/openai/v1/chat/completions").mock(
            return_value=httpx.Response(
                200, json={"choices": [{"message": {"content": "hello from groq"}}]}
            )
        )
        result = call_llm(settings, "prompt text", model="ignored", max_tokens=100)

    assert result == "hello from groq"


def test_call_llm_waterfall_raises_last_error_when_every_step_fails(tmp_path, no_sleep):
    settings = Settings(
        project_root=tmp_path,
        llm=LlmConfig(
            provider="groq",
            text_waterfall=[
                WaterfallStep(provider="openrouter", model="openai/gpt-oss-120b:free"),
                WaterfallStep(provider="groq", model="openai/gpt-oss-120b"),
            ],
        ),
    )
    settings.openrouter_api_key = "dead-key"
    settings.groq_api_key = "gsk-test"

    with respx.mock:
        respx.post("https://openrouter.ai/api/v1/chat/completions").mock(
            return_value=httpx.Response(402, json={"error": "Payment Required"})
        )
        respx.post("https://api.groq.com/openai/v1/chat/completions").mock(
            return_value=httpx.Response(429, json={"error": "rate limited"})
        )
        with pytest.raises(LlmCallError) as excinfo:
            call_llm(settings, "prompt text", model="ignored", max_tokens=100)

    # last() step's error is the one surfaced - Groq's 429, not OpenRouter's 402.
    assert excinfo.value.status_code == 429


def test_call_llm_waterfall_skips_an_unconfigured_provider(tmp_path):
    settings = Settings(
        project_root=tmp_path,
        llm=LlmConfig(
            text_waterfall=[
                WaterfallStep(provider="gemini", model="gemini-2.5-flash"),
                WaterfallStep(provider="groq", model="openai/gpt-oss-120b"),
            ]
        ),
    )
    settings.groq_api_key = "gsk-test"

    with respx.mock:
        route = respx.post("https://api.groq.com/openai/v1/chat/completions").mock(
            return_value=httpx.Response(
                200, json={"choices": [{"message": {"content": "hello from groq"}}]}
            )
        )
        result = call_llm(settings, "prompt text", model="ignored", max_tokens=100)

    assert result == "hello from groq"
    assert route.call_count == 1


def test_call_llm_waterfall_does_not_retry_a_nonfinal_429(tmp_path, monkeypatch):
    settings = Settings(
        project_root=tmp_path,
        llm=LlmConfig(
            text_waterfall=[
                WaterfallStep(provider="groq", model="openai/gpt-oss-120b"),
                WaterfallStep(provider="gemini", model="gemini-2.5-flash"),
            ]
        ),
    )
    settings.groq_api_key = "gsk-test"
    settings.gemini_api_key = "gm-test"
    slept: list[float] = []
    monkeypatch.setattr("reel_pipeline.llm_client.time.sleep", slept.append)

    with respx.mock:
        groq_route = respx.post("https://api.groq.com/openai/v1/chat/completions").mock(
            return_value=httpx.Response(429, json={"error": "rate limited"})
        )
        respx.post(
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
        ).mock(
            return_value=httpx.Response(
                200, json={"candidates": [{"content": {"parts": [{"text": "recovered"}]}}]}
            )
        )
        result = call_llm(settings, "prompt text", model="ignored", max_tokens=100)

    assert result == "recovered"
    assert groq_route.call_count == 1
    assert slept == []


def test_describe_images_waterfall_falls_through(tmp_path):
    image_path = tmp_path / "photo.jpg"
    image_path.write_bytes(b"fake-jpeg-bytes")
    settings = Settings(
        project_root=tmp_path,
        llm=LlmConfig(
            provider="groq",
            vision_waterfall=[
                WaterfallStep(provider="gemini", model="gemini-2.5-flash"),
                WaterfallStep(provider="ollama", model="mistral-small3.1"),
            ],
            ollama_host="http://localhost:11434",
        ),
    )
    settings.gemini_api_key = "gm-test"

    with respx.mock:
        respx.post(
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
        ).mock(return_value=httpx.Response(429, json={"error": "rate limited"}))
        respx.post("http://localhost:11434/api/chat").mock(
            return_value=httpx.Response(200, json={"message": {"content": "a photo of a cat"}})
        )
        result = describe_images(
            settings, "describe this", [image_path], model="ignored", max_tokens=100
        )

    assert result == "a photo of a cat"


def test_describe_images_dispatches_to_openrouter(tmp_path):
    image_path = tmp_path / "photo.jpg"
    image_path.write_bytes(b"fake-jpeg-bytes")
    settings = Settings(project_root=tmp_path, llm=LlmConfig(provider="groq"))
    settings.openrouter_api_key = "sk-or-test"

    with respx.mock:
        respx.post("https://openrouter.ai/api/v1/chat/completions").mock(
            return_value=httpx.Response(
                200, json={"choices": [{"message": {"content": "a photo of a dog"}}]}
            )
        )
        result = describe_images(
            settings,
            "describe this",
            [image_path],
            model="google/gemma-4-31b-it:free",
            max_tokens=100,
            provider="openrouter",
        )

    assert result == "a photo of a dog"


def test_local_only_ignores_the_cloud_waterfall_and_calls_ollama(tmp_path):
    settings = Settings(
        project_root=tmp_path,
        llm=LlmConfig(
            provider="groq",
            ollama_host="http://localhost:11434",
            text_waterfall=[WaterfallStep(provider="groq", model="openai/gpt-oss-120b")],
            local_text_model="gpt-oss:20b-64k",
        ),
    )

    with respx.mock(assert_all_mocked=True) as mock:
        route = mock.post("http://localhost:11434/api/chat").mock(
            return_value=httpx.Response(200, json={"message": {"content": "local"}})
        )
        result = call_llm(
            settings, "p", model="openai/gpt-oss-120b", max_tokens=10, local_only=True
        )

    assert result == "local"
    assert json.loads(route.calls[0].request.content)["model"] == "gpt-oss:20b-64k"


@pytest.mark.parametrize(("num_ctx", "expected"), [(0, None), (8192, 8192)])
def test_ollama_sends_num_ctx_only_when_configured(tmp_path, num_ctx, expected):
    # An unrequested num_ctx makes Ollama reload a tag Hermes already has loaded.
    settings = Settings(
        project_root=tmp_path,
        llm=LlmConfig(
            provider="ollama", ollama_host="http://localhost:11434", ollama_num_ctx=num_ctx
        ),
    )
    with respx.mock(assert_all_mocked=True) as mock:
        route = mock.post("http://localhost:11434/api/chat").mock(
            return_value=httpx.Response(200, json={"message": {"content": "ok"}})
        )
        call_llm(settings, "p", model="qwen2.5:7b-64k", max_tokens=10)

    assert json.loads(route.calls[0].request.content)["options"].get("num_ctx") == expected


def test_openai_compat_text_and_vision_hit_configured_base_url(tmp_path):
    """LM Studio and Lemonade both speak OpenAI's chat API at a user-set base
    URL; no key, no response_format (LM Studio rejects json_object)."""
    settings = Settings(
        project_root=tmp_path,
        llm=LlmConfig(provider="openai_compat", openai_compat_base_url="http://localhost:1234/v1/"),
    )
    image = tmp_path / "frame.jpg"
    image.write_bytes(b"\xff\xd8\xff\xdb-not-a-real-jpeg")

    with respx.mock:
        route = respx.post("http://localhost:1234/v1/chat/completions").mock(
            return_value=httpx.Response(
                200, json={"choices": [{"message": {"content": "<think>x</think>hello"}}]}
            )
        )
        text = call_llm(settings, "prompt", model="qwen3-8b", max_tokens=100, json_mode=True)
        seen = describe_images(settings, "describe", [image], model="gemma-3-4b", max_tokens=100)

    assert text == "hello"
    assert seen == "hello"
    text_body, vision_body = (json.loads(c.request.content) for c in route.calls)
    assert "response_format" not in text_body
    assert "authorization" not in route.calls[0].request.headers
    parts = vision_body["messages"][0]["content"]
    assert parts[0] == {"type": "text", "text": "describe"}
    assert parts[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")


def test_openai_compat_raises_clear_error_when_server_down(tmp_path):
    settings = Settings(project_root=tmp_path, llm=LlmConfig(provider="openai_compat"))

    with respx.mock:
        respx.post("http://localhost:1234/v1/chat/completions").mock(
            side_effect=httpx.ConnectError("refused")
        )
        with pytest.raises(LlmCallError, match="OpenAI-compatible"):
            call_llm(settings, "prompt", model="qwen3-8b", max_tokens=100)


def test_openai_compat_null_content_raises_llm_call_error(tmp_path):
    """A reasoning model that spends all of max_tokens thinking returns
    "content": null; that must be an LlmCallError so the waterfall falls through."""
    settings = Settings(project_root=tmp_path, llm=LlmConfig(provider="openai_compat"))

    with respx.mock:
        respx.post("http://localhost:1234/v1/chat/completions").mock(
            return_value=httpx.Response(200, json={"choices": [{"message": {"content": None}}]})
        )
        with pytest.raises(LlmCallError, match="no text content"):
            call_llm(settings, "prompt", model="qwen3-8b", max_tokens=100)


def test_call_llm_nvidia_rung_sends_bearer_key_and_json_mode(tmp_path):
    # Added 2026-11-25 to host Mistral Large 4 on NVIDIA NIM after the direct
    # Mistral key started returning 402.
    settings = Settings(
        project_root=tmp_path,
        llm=LlmConfig(
            text_waterfall=[
                WaterfallStep(provider="nvidia", model="mistralai/mistral-large-4-1t-a52b")
            ]
        ),
    )
    settings.nvidia_api_key = "nvapi-test"

    with respx.mock:
        route = respx.post("https://integrate.api.nvidia.com/v1/chat/completions").mock(
            return_value=httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"content": '{"ok": true}', "reasoning_content": "hmm"}}
                    ]
                },
            )
        )
        result = call_llm(settings, "prompt", model="ignored", max_tokens=100, json_mode=True)

    assert result == '{"ok": true}'
    sent = route.calls.last.request
    assert sent.headers["Authorization"] == "Bearer nvapi-test"
    body = json.loads(sent.content)
    assert body["model"] == "mistralai/mistral-large-4-1t-a52b"
    assert body["response_format"] == {"type": "json_object"}


def test_call_llm_skips_nvidia_rung_without_key(tmp_path):
    settings = Settings(
        project_root=tmp_path,
        llm=LlmConfig(
            text_waterfall=[
                WaterfallStep(provider="nvidia", model="mistralai/mistral-large-4-1t-a52b"),
                WaterfallStep(provider="groq", model="openai/gpt-oss-120b"),
            ]
        ),
    )
    settings.nvidia_api_key = None
    settings.groq_api_key = "gsk-test"

    with respx.mock:
        respx.post("https://api.groq.com/openai/v1/chat/completions").mock(
            return_value=httpx.Response(200, json={"choices": [{"message": {"content": "g"}}]})
        )
        assert call_llm(settings, "prompt", model="ignored", max_tokens=100) == "g"


@pytest.mark.parametrize(("think", "expected"), [(False, False), (None, "absent")])
def test_ollama_text_call_sends_think_only_when_configured(tmp_path, think, expected):
    # 2026-11-25: Bonsai 2.5 thinks by default; think=false cut a real enrichment
    # from 73 s to 19 s with the JSON still valid. None leaves the model default.
    settings = Settings(
        project_root=tmp_path,
        llm=LlmConfig(
            ollama_think=think,
            text_waterfall=[WaterfallStep(provider="ollama", model="bonsai-2.5:27b-64k")],
        ),
    )

    with respx.mock:
        route = respx.post(f"{settings.llm.ollama_host}/api/chat").mock(
            return_value=httpx.Response(200, json={"message": {"content": "ok"}})
        )
        assert call_llm(settings, "prompt", model="ignored", max_tokens=10) == "ok"

    body = json.loads(route.calls.last.request.content)
    assert body.get("think", "absent") == expected
