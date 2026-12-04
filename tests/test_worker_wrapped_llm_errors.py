"""The stage modules wrap LlmCallError; the worker has to classify it anyway."""

import httpx
import pytest
from test_llm_gpu_lease import PROMPTS
from test_worker_flow import FakeDownloader, build_pipeline, make_settings

from reel_pipeline import worker
from reel_pipeline.config import LlmConfig, PromptsConfig, Settings, WaterfallStep
from reel_pipeline.enricher import Enricher
from reel_pipeline.image_describer import ImageDescriptionError, LlmImageDescriber
from reel_pipeline.llm_client import LlmCallError
from reel_pipeline.models import ItemStatus


def run_with_statuses(tmp_path, **statuses):
    settings = make_settings(tmp_path)
    settings.llm = LlmConfig(
        provider="groq",
        ollama_host="http://127.0.0.1:11435",
        text_waterfall=[WaterfallStep(provider=p, model="m") for p in statuses],
    )
    settings.groq_api_key = "test-key"
    settings.prompts = PromptsConfig(
        enrich_transcript=str(PROMPTS / "enrich_transcript.md"),
        enrich_text_capture=str(PROMPTS / "enrich_text_capture.md"),
        create_skill=str(PROMPTS / "create_skill.md"),
        describe_image_post=str(PROMPTS / "describe_image_post.md"),
    )
    settings.retry.max_attempts = 3

    def handler(request):
        name = "groq" if request.url.host == "api.groq.com" else "ollama"
        return httpx.Response(statuses[name], json={"error": "x"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    pipeline = build_pipeline(settings, FakeDownloader(), enricher=Enricher(settings, client))
    pipeline.queue_manager.queue_file.write_text(
        "https://www.youtube.com/watch?v=wrapped\n", encoding="utf-8"
    )
    summary = pipeline.run_once()
    (record,) = pipeline.queue_manager.load_state().values()
    return summary, record


@pytest.mark.parametrize("status_code", [401, 402])
def test_wrapped_account_error_does_not_burn_attempts(tmp_path, status_code):
    summary, record = run_with_statuses(tmp_path, groq=status_code)

    assert record.attempt_count == 0
    assert record.status is ItemStatus.FAILED
    assert summary.provider_outage


def test_local_rung_404_keeps_retrying(tmp_path):
    """The waterfall raises its last rung's error. A missing local tag (404)
    must not park every queued item for good after a cloud blip.
    """
    summary, record = run_with_statuses(tmp_path, groq=500, ollama=404)

    assert record.status is ItemStatus.FAILED
    assert record.attempt_count == 1
    assert record.next_retry_at is not None
    assert summary.provider_outage is None


def test_account_error_is_visible_through_the_image_describer(tmp_path):
    settings = Settings(llm=LlmConfig(provider="groq"))
    settings.groq_api_key = "test-key"
    settings.image_description.provider = "groq"
    settings.prompts = PromptsConfig(describe_image_post=str(PROMPTS / "describe_image_post.md"))
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(402)))
    image = tmp_path / "a.jpg"
    image.write_bytes(b"x")

    with pytest.raises(ImageDescriptionError) as raised:
        LlmImageDescriber(settings, client=client).describe([image], "c1")

    found = worker._cause(raised.value, LlmCallError)
    assert found is not None and found.is_account_level
