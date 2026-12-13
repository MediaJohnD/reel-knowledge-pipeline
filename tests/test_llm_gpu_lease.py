"""Local Ollama calls must stay off the desktop GPU while another holder has the lease."""

import json
import time
from pathlib import Path

import httpx
import pytest
from test_worker_flow import FakeDownloader, build_pipeline, make_settings

from reel_pipeline import llm_client
from reel_pipeline.config import LlmConfig, PromptsConfig, Settings, WaterfallStep
from reel_pipeline.enricher import Enricher
from reel_pipeline.models import ItemStatus

PROMPTS = Path(__file__).resolve().parents[1] / "config" / "prompts"


def hold(key=None, seconds=600):
    entry = {"who": "bench-session", "until": time.time() + seconds}
    llm_client.GPU_CLAIMS.write_text(
        json.dumps({key or llm_client.gpu_lease_key(): entry}), encoding="utf-8"
    )


def recording_client(sent):
    def handler(request):
        sent.append(request.url.host)
        if request.url.host == "api.groq.com":
            return httpx.Response(500, json={"error": "down"})
        return httpx.Response(200, json={"message": {"content": "ok"}})

    return httpx.Client(transport=httpx.MockTransport(handler))


def settings_for(host="http://127.0.0.1:11435", **llm) -> Settings:
    return Settings(llm=LlmConfig(provider="ollama", ollama_host=host, **llm))


def text_call(settings, client):
    return llm_client.call_llm(settings, "p", model="m", max_tokens=10, client=client)


def vision_call(settings, client, tmp_path):
    image = tmp_path / "a.jpg"
    image.write_bytes(b"x")
    return llm_client.describe_images(
        settings, "p", [image], model="m", max_tokens=10, client=client
    )


@pytest.mark.parametrize("vision", [False, True])
def test_held_lease_sends_nothing_to_local_ollama(tmp_path, vision):
    hold()
    sent: list[str] = []
    with pytest.raises(llm_client.GpuLeaseHeldError, match="bench-session"):
        if vision:
            vision_call(settings_for(), recording_client(sent), tmp_path)
        else:
            text_call(settings_for(), recording_client(sent))
    assert sent == []


def test_cloud_rungs_are_still_tried_before_the_held_local_rung():
    hold()
    steps = [
        WaterfallStep(provider="groq", model="g"),
        WaterfallStep(provider="ollama", model="o"),
    ]
    sent: list[str] = []
    with pytest.raises(llm_client.GpuLeaseHeldError):
        settings = settings_for(text_waterfall=steps)
        settings.groq_api_key = "test-key"
        text_call(settings, recording_client(sent))
    assert set(sent) == {"api.groq.com"}


@pytest.mark.parametrize("registry", [None, "not json", "[]", "{}"])
def test_missing_or_unreadable_registry_is_free(registry):
    if registry is not None:
        llm_client.GPU_CLAIMS.write_text(registry, encoding="utf-8")
    assert text_call(settings_for(), recording_client([])) == "ok"


def test_expired_or_other_machine_lease_is_free():
    hold(seconds=-1)
    assert text_call(settings_for(), recording_client([])) == "ok"
    hold(key=llm_client.gpu_lease_key().replace("local-gpu.lease", "local-gpu-tower.lease"))
    assert text_call(settings_for(), recording_client([])) == "ok"


def test_ollama_on_another_machine_ignores_the_desktop_lease():
    hold()
    assert text_call(settings_for("http://100.64.0.1:11434"), recording_client([])) == "ok"


def test_worker_defers_without_burning_an_attempt(tmp_path):
    hold()
    settings = make_settings(tmp_path)
    settings.llm = LlmConfig(provider="ollama", ollama_host="http://127.0.0.1:11435")
    settings.prompts = PromptsConfig(
        enrich_transcript=str(PROMPTS / "enrich_transcript.md"),
        enrich_text_capture=str(PROMPTS / "enrich_text_capture.md"),
        create_skill=str(PROMPTS / "create_skill.md"),
        describe_image_post=str(PROMPTS / "describe_image_post.md"),
    )
    settings.retry.max_attempts = 1
    sent: list[str] = []
    # The real Enricher: it wraps LlmCallError, which the worker has to see through.
    pipeline = build_pipeline(
        settings, FakeDownloader(), enricher=Enricher(settings, recording_client(sent))
    )
    pipeline.queue_manager.queue_file.write_text(
        "https://www.youtube.com/watch?v=gpuheld\n", encoding="utf-8"
    )

    summary = pipeline.run_once()

    (record,) = pipeline.queue_manager.load_state().values()
    assert sent == []
    assert record.status is ItemStatus.FAILED
    assert record.attempt_count == 0
    assert record.next_retry_at is not None
    assert "bench-session" in (record.error or "")
    assert summary.provider_outage is None  # other items can still finish on cloud rungs
    needs_attention = settings.inbox_dir / "needs-attention.txt"
    assert not needs_attention.exists() or "bench-session" not in needs_attention.read_text("utf-8")


def compat_settings(base_url: str) -> Settings:
    return Settings(llm=LlmConfig(provider="openai_compat", openai_compat_base_url=base_url))


@pytest.mark.parametrize("vision", [False, True])
def test_held_lease_sends_nothing_to_a_local_openai_compat_server(tmp_path, vision):
    """LM Studio, Lemonade or llama.cpp on this machine use the same GPU as Ollama."""
    hold()
    settings = compat_settings("http://localhost:1234/v1")
    sent: list[str] = []
    with pytest.raises(llm_client.GpuLeaseHeldError, match="bench-session"):
        if vision:
            vision_call(settings, recording_client(sent), tmp_path)
        else:
            text_call(settings, recording_client(sent))
    assert sent == []


def test_openai_compat_on_another_machine_ignores_the_desktop_lease():
    hold()
    sent: list[str] = []
    with pytest.raises(llm_client.LlmCallError) as caught:
        text_call(compat_settings("http://100.64.0.1:1234/v1"), recording_client(sent))
    assert not isinstance(caught.value, llm_client.GpuLeaseHeldError)
    assert sent == ["100.64.0.1"]
