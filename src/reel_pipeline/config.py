"""Typed configuration, loaded from config/settings.yaml with environment overrides.

Non-secret values (paths, model names, allowed domains) live in
config/settings.yaml so they're versioned and reviewable. Secrets (API keys,
webhook shared secret) are only ever read from environment variables /.env -
never hardcoded and never written to settings.yaml.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SETTINGS_PATH = PROJECT_ROOT / "config" / "settings.yaml"


class MissingLlmCredentialError(RuntimeError):
    """An optional hosted LLM provider is configured without its API key."""


class PathsConfig(BaseModel):
    inbox_dir: str = "data/inbox"
    queue_file: str = "data/inbox/queue.txt"
    state_file: str = "data/inbox/state.json"
    needs_attention_file: str = "data/inbox/needs-attention.txt"
    logs_dir: str = "data/logs"
    tmp_dir: str = "data/tmp"
    vault_dir: str = "data/notes"
    skills_dir: str = "data/generated_skills"


class PromptsConfig(BaseModel):
    enrich_transcript: str = "config/prompts/enrich_transcript.md"
    enrich_text_capture: str = "config/prompts/enrich_text_capture.md"
    create_skill: str = "config/prompts/create_skill.md"
    describe_image_post: str = "config/prompts/describe_image_post.md"


class TranscriptionConfig(BaseModel):
    backend: str = "local"  # "local" | "openai"
    local_model_size: str = "base"
    openai_model: str = "whisper-1"
    # Passed straight through to faster-whisper's WhisperModel(device=..., compute_type=...) -
    # both libraries already support "auto"/"default" as an auto-select sentinel, so no
    # translation layer is needed here. Override either if auto-detection picks wrong on
    # a given machine. device: "auto"|"cpu"|"cuda". compute_type: "default"|"int8"|"float16"|...
    device: str = "auto"
    compute_type: str = "default"
    # Comma-separated terms faster-whisper should favor when a sound is ambiguous, so
    # product names don't decode as near-homophones. Local backend only; None disables.
    hotwords: str | None = None


class WaterfallStep(BaseModel):
    """One rung of an llm.text_waterfall/vision_waterfall chain - a provider
    and the model id to use on it. call_llm()/describe_images() try each step
    in order, moving to the next on any LlmCallError (see llm_client.py).
    """

    provider: str
    model: str


class LlmConfig(BaseModel):
    # "anthropic" | "ollama" | "groq" | "gemini" | "openrouter" | "mistral" | "nvidia"
    # | "openai_compat"
    provider: str = "anthropic"
    ollama_host: str = "http://localhost:11434"
    # Base URL for provider "openai_compat": any local OpenAI-style server.
    # LM Studio's default is below; for Lemonade use the URL it prints at startup.
    openai_compat_base_url: str = "http://localhost:1234/v1"
    # Ordered provider+model fallback chain for text calls (enrichment, skill
    # writing). Empty (the default) means "no waterfall" - call_llm() falls
    # back to the single `provider` above with whatever model the caller
    # passed, exactly as before this existed. When non-empty, the `provider`/
    # per-call `model` are ignored in favor of these steps - see call_llm().
    text_waterfall: list[WaterfallStep] = Field(default_factory=list)
    # Ollama model for text calls that must stay on this machine (screenshot and
    # text shares - personal content), bypassing text_waterfall entirely.
    # gpt-oss:20b-64k since 2026-11-26 evening: the pinned local text model, always called
    # at reasoning medium (llm_client._call_ollama). Bonsai 2.5 is the vision model.
    local_text_model: str = "gpt-oss:20b-64k"
    # Same shape, for describe_images() (photo/carousel vision calls). Empty
    # means "no waterfall" - falls back to image_description.provider (or
    # llm.provider) with the caller's model, as before.
    vision_waterfall: list[WaterfallStep] = Field(default_factory=list)
    # Ollama defaults every request to a 4096-token context window regardless of
    # the model's actual capacity, silently truncating (or, for vision requests,
    # erroring) on long transcripts. Set generously, but not blindly: this sizes
    # the KV cache per request, and on a machine where the model only just fits
    # in VRAM a larger window pushes it out. Measured 2026-08-21 with
    # mistral-small3.1: 16384 needs 17.2GB with 15.0GB resident, 32768 needs
    # 18.7GB with 14.8GB resident - the extra ~2GB spilled to system RAM was
    # enough to make vision calls time out against the client timeout.
    # Carousels are bounded by image_description.max_images_per_call, not by
    # this, so raising it does not help them.
    # 0 (default) = don't send num_ctx; the tag's own context applies (see
    # llm_client._ollama_options - a mismatched num_ctx forces a model reload
    # that fights Hermes and every other caller sharing the one Ollama).
    ollama_num_ctx: int = 0
    # "think" for Ollama *text* calls. None sends nothing (the model's default);
    # False turns thinking off on models that think by default. Vision calls
    # always send False (see llm_client._call_ollama_vision).
    ollama_think: bool | None = None
    # Minimum seconds between consecutive calls to a given provider - worker.py
    # processes actionable items back-to-back with no natural pacing (a backlog
    # re-queue can fire a dozen+ LLM calls in under a minute), which is exactly
    # what tripped a hosted-provider 429 on 2026-08-12. Ollama is local with no vendor
    # rate limit, so it defaults to 0 (no throttling). Missing keys also default
    # to 0 via .get() in llm_client.py, not an error.
    min_interval_seconds: dict[str, float] = Field(
        default_factory=lambda: {
            "anthropic": 1.0,
            "ollama": 0.0,
            "groq": 2.0,
            "gemini": 6.0,
            "openrouter": 2.0,
            "mistral": 30.0,
            "nvidia": 2.0,
        }
    )


class EnrichmentConfig(BaseModel):
    # Model name meaning depends on llm.provider: an Anthropic model id (e.g.
    # "claude-sonnet-5") when provider is "anthropic", or a locally-pulled
    # Ollama model tag (e.g. "qwen2.5:14b") when provider is "ollama".
    model: str = "claude-sonnet-5"
    max_tokens: int = 4096


class SkillWriterConfig(BaseModel):
    model: str = "claude-sonnet-5"
    max_tokens: int = 2048
    enabled: bool = True


class ImageDescriptionConfig(BaseModel):
    # Must be a vision-capable model - e.g. an Ollama model tagged "vision" in
    # `ollama list` (gemma4:12b, mistral-small3.1, llava, ...), any current
    # Claude model (all support image input) when provider is "anthropic", any
    # current Gemini model (all are natively multimodal) when "gemini", or a
    # Groq model whose input_modalities includes "image" (check GET
    # /openai/v1/models - most Groq text models do NOT support images) when
    # "groq".
    model: str = "lfm3-vl:2b-16k"
    # 1024 cut off three pages of dense text (a posted guide, 2026-12-24).
    max_tokens: int = 4096
    # Vision works on "ollama", "anthropic", "gemini", or "groq"
    # (describe_images() in llm_client.py) - some providers have no vision path wired
    # in here. Defaults to null, meaning "use llm.provider" - only set this
    # when llm.provider is switched to something vision-incapable (e.g. a text-only provider)
    # so image/carousel posts keep working on ollama instead of erroring.
    provider: str | None = None
    # Images per vision request. A carousel longer than this is split across
    # several calls and the descriptions joined (LlmImageDescriber.describe).
    # Sending all of them at once overflowed the model's context and returned a
    # permanent HTTP 400: a real 20-image post measured 20667 prompt tokens
    # against llm.ollama_num_ctx of 16384 (2026-08-21), so ~1000 tokens per
    # image at Instagram carousel resolution. 6 leaves ~2.5x headroom for
    # higher-resolution images; that same 20-image carousel was verified
    # end-to-end at this value, described across 4 batches. Note the cap, not
    # ollama_num_ctx, is the lever here: batching bounds a request to at most
    # this many images no matter how long the post is.
    # Fixed count, not a token estimate - a batch of unusually large
    # images could still overflow. Measure real prompt token counts and size
    # batches against ollama_num_ctx if that starts happening.
    # Lowered to 3 on 2026-10-24: Groq's qwen/qwen3.8-27b caps a request at 3
    # images (HTTP 400 "Too many images provided"), and every rung accepts 3.
    max_images_per_call: int = 3


class VisualConfig(BaseModel):
    """Frame, on-screen text and editing analysis for video reels
    (visual_analysis.py). Runs on the CPU with ffmpeg plus a local OCR engine;
    nothing is uploaded. Optional: a failure here never fails the item.
    """

    enabled: bool = True
    # yt-dlp fetches audio only. When the download has no video file, fetch a
    # 720p copy just for this analysis - one extra download per item.
    fetch_video: bool = True
    # Longer videos (talks, podcasts) are skipped: the extra download and the
    # scan buy little for a 40-minute YouTube video.
    max_duration_seconds: float = 600
    # Frames read for on-screen text: two per second (word-by-word captions
    # change about that fast), at most this many (spread evenly over a longer
    # clip).
    ocr_fps: float = 2.0
    ocr_max_frames: int = 90
    # Also read a copy of each frame that keeps only near-white pixels, as dark
    # text on white. Thin white captions over bright footage were missed
    # without it (desktop trial, 2026-12-15). Doubles the OCR time.
    ocr_white_text_pass: bool = True
    ocr_white_level: int = 235
    # "auto" picks the Windows built-in OCR on Windows and Tesseract elsewhere
    # (if installed). "windows" | "tesseract" | "none".
    ocr_backend: str = "auto"
    # Contact sheet: this many evenly spaced frames, each labelled with its time.
    sheet_frames: int = 12
    sheet_columns: int = 4
    sheet_tile_width: int = 240
    # Where the contact sheet is copied, relative to the vault. Notes embed it.
    attachments_subdir: str = "_attachments/reel-frames"
    # A scene-change score above this is always a cut; below it, a frame is
    # still a cut when it stands out from its neighbours (see detect_cuts).
    cut_threshold: float = 0.3
    cut_min_score: float = 0.08
    cut_local_ratio: float = 4.0
    # Two cuts closer than this count once (a transition often scores twice).
    min_shot_seconds: float = 0.5


class DownloadConfig(BaseModel):
    allowed_domains: list[str] = Field(default_factory=list)
    blocked_domains: list[str] = Field(default_factory=list)
    # REEL_YTDLP_COOKIES_* never go to these hosts, even when set.
    anonymous_domains: list[str] = Field(default_factory=list)


class RenderFallbackConfig(BaseModel):
    # Off switch for the whole browser-render fallback - false makes
    # GenericHtmlFetcher behave exactly as it did before this feature existed
    # (raise TextFetchError on an app shell, no browser ever launched).
    enabled: bool = True
    # Playwright treats timeout=0 as "no timeout" (disabled), not "instant" -
    # ge=1 keeps this a genuine upper bound rather than accidentally unbounded.
    timeout_seconds: int = Field(default=20, ge=1)


class TextCaptureConfig(BaseModel):
    # Any http(s) URL not matched by download.allowed_domains routes to
    # TextFetcher by default (see validators.classify_url_kind()) - this list is
    # only for explicitly excluding a domain from that catch-all.
    blocked_domains: list[str] = Field(default_factory=list)
    render_fallback: RenderFallbackConfig = Field(default_factory=RenderFallbackConfig)
    # Size caps for what text capture will pull down. Going over either one raises
    # a clear TextFetchError instead of filling the disk.
    max_document_mb: int = Field(default=100, ge=1)
    max_media_mb: int = Field(default=2048, ge=1)
    # Hosts where a post can be text with no media at all. The worker tries text
    # capture for these when the media path finds nothing (see worker.py).
    media_text_fallback_domains: list[str] = Field(
        default_factory=lambda: [
            "x.com",
            "twitter.com",
            "facebook.com",
            "fb.watch",
            "linkedin.com",
            "reddit.com",
        ]
    )


class CommentGateConfig(BaseModel):
    # Comment-gated links (comment_gate.py). Limits are deliberately far below
    # every third-party estimate of Instagram's (unpublished) limits, and spaced
    # so there are no bursts - see
    # docs/superpowers/specs/2026-09-26-comment-gated-links-design.md.
    queue_file: str = "data/review/comment_queue.json"
    window_minutes: int = Field(default=15, ge=1)
    window_max_writes: int = Field(default=3, ge=1)
    gap_min_seconds: float = 180
    gap_max_seconds: float = 360
    day_start_hour: int = Field(default=7, ge=0, le=23)  # daily budgets reset here, local time
    daily_max_writes: int = 15
    daily_max_comments: int = 8
    first_week_days: int = 7
    first_week_daily_max_comments: int = 3
    follow_wait_seconds: tuple[float, float] = (60, 180)
    first_week_follow_wait_seconds: tuple[float, float] = (1200, 5400)
    dm_min_wait_seconds: int = 120
    dm_timeout_hours: int = 48
    expire_days: int = Field(default=30, ge=0)  # unfinished entries close; 0 turns it off
    # Read-only second looks at timed-out threads, for links that came late or after
    # the owner tapped a bot button in the app. Never presses or types anything.
    dm_recheck_per_run: int = Field(default=10, ge=0)  # 0 turns it off
    dm_recheck_days: int = Field(default=7, ge=1)
    dm_recheck_max: int = Field(default=6, ge=0)
    dm_recheck_gap_seconds: tuple[float, float] = (20, 60)
    halt_hours: int = 24
    max_attempts: int = 3
    max_button_presses: int = 2
    reply_keyword: bool = True  # type the keyword back once when the bot asks for it


class WebhookConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8787
    # How long serve-webhook waits for `host` to become bindable before giving
    # up. Only matters when host is an address that appears late in boot - a
    # Tailscale IP here - where uvicorn would otherwise exit within ~2s of
    # losing the race. Set to 0 to disable waiting and fail immediately.
    bind_retry_seconds: int = 300


class MaintenanceConfig(BaseModel):
    # Bounds disk/log growth without needing an external cron job - both sweeps run
    # at the top of every run_once(), which already fires on every webhook hit and
    # queue check. Set either to 0 to disable that sweep entirely.
    tmp_retention_days: int = 30
    needs_attention_retention_days: int = 30
    # state.json is fully reparsed and rewritten on every single mutation
    # (O(n) per stage transition, so O(n^2) over a full backlog pass) - a
    # deliberate, documented tradeoff at this project's "handful of reels"
    # scale (see docs/superpowers/specs/2026-07-29-state-reliability-design.md's
    # "Deferred" section: a SQLite/WAL migration would fix it but costs
    # state.json's human-readability). This threshold turns that into a
    # *monitored* deferral instead of a silent one - once item count reaches
    # it, run_once() logs a warning so growth beyond this project's original
    # assumptions gets noticed instead of just slowly degrading. Set to 0 to
    # disable the check.
    state_size_warning_threshold: int = 5000


class AgentListsConfig(BaseModel):
    """Reading lists for the agents that use the saves - see agent_lists.py."""

    enabled: bool = False


class RetryConfig(BaseModel):
    # Exponential backoff in minutes, indexed by (attempt_count - 1); clamped to
    # the last entry once attempt_count exceeds the schedule's length (only
    # possible if max_attempts > len(backoff_schedule_minutes)). min_length=1 is
    # required: worker.py computes schedule[min(attempt_count, len(schedule)) - 1],
    # which would raise IndexError on an empty list - inside the exception handler
    # itself, aborting the whole run_once() pass instead of just failing the one
    # item. Catch the misconfiguration at config-load time instead.
    backoff_schedule_minutes: list[int] = Field(
        default_factory=lambda: [1, 5, 30, 120, 480], min_length=1
    )
    # After this many failed attempts, an item's status becomes FAILED_PERMANENT
    # instead of FAILED, so run_once() stops retrying it automatically.
    max_attempts: int = 5


class Settings(BaseModel):
    """Root configuration object used throughout the pipeline."""

    project_root: Path = PROJECT_ROOT
    # Operational control, not a code change - flip to DEBUG via REEL_LOG_LEVEL when
    # diagnosing a stuck run, no restart-with-edited-source needed.
    log_level: str = "INFO"
    paths: PathsConfig = Field(default_factory=PathsConfig)
    prompts: PromptsConfig = Field(default_factory=PromptsConfig)
    transcription: TranscriptionConfig = Field(default_factory=TranscriptionConfig)
    llm: LlmConfig = Field(default_factory=LlmConfig)
    enrichment: EnrichmentConfig = Field(default_factory=EnrichmentConfig)
    skill_writer: SkillWriterConfig = Field(default_factory=SkillWriterConfig)
    image_description: ImageDescriptionConfig = Field(default_factory=ImageDescriptionConfig)
    download: DownloadConfig = Field(default_factory=DownloadConfig)
    text_capture: TextCaptureConfig = Field(default_factory=TextCaptureConfig)
    webhook: WebhookConfig = Field(default_factory=WebhookConfig)
    maintenance: MaintenanceConfig = Field(default_factory=MaintenanceConfig)
    retry: RetryConfig = Field(default_factory=RetryConfig)
    comment_gate: CommentGateConfig = Field(default_factory=CommentGateConfig)
    visual: VisualConfig = Field(default_factory=VisualConfig)
    agent_lists: AgentListsConfig = Field(default_factory=AgentListsConfig)

    # Secrets - never sourced from settings.yaml, only environment variables.
    webhook_secret: str | None = None
    anthropic_api_key: str | None = None
    openai_api_key: str | None = None
    groq_api_key: str | None = None
    gemini_api_key: str | None = None
    openrouter_api_key: str | None = None
    openrouter_api_keys: list[str] = Field(default_factory=list, repr=False)
    mistral_api_key: str | None = None
    nvidia_api_key: str | None = None

    # Instagram requires an authenticated session to download reliably (see
    # docs/runbook.md). Treated like a secret - a cookies file/browser choice is as
    # sensitive as a session token - so it's env-only, never written to settings.yaml.
    instagram_cookies_file: str | None = None
    instagram_cookies_browser: str | None = None

    # Generic cookies for everything yt-dlp handles (YouTube, Facebook, LinkedIn,
    # TikTok, X/Twitter, Vimeo) - unlike Instagram's, these are optional: public
    # YouTube already works anonymously, but Facebook and LinkedIn generally gate
    # most content behind a login the same way Instagram does. Same env-only,
    # never-in-settings.yaml treatment as the Instagram cookies above.
    ytdlp_cookies_file: str | None = None
    ytdlp_cookies_browser: str | None = None

    # comment_gate.py's dedicated, hand-logged-in browser profile (outside the
    # repo) and the handle it must be logged in as - checked before every action.
    ig_browser_profile: str | None = None
    ig_owner_handle: str | None = None

    model_config = {"arbitrary_types_allowed": True}

    def resolve(self, relative_path: str) -> Path:
        """Resolve a configured path against the project root (absolute paths pass through)."""
        path = Path(relative_path)
        return path if path.is_absolute() else self.project_root / path

    @property
    def inbox_dir(self) -> Path:
        return self.resolve(self.paths.inbox_dir)

    @property
    def queue_file(self) -> Path:
        return self.resolve(self.paths.queue_file)

    @property
    def state_file(self) -> Path:
        return self.resolve(self.paths.state_file)

    @property
    def needs_attention_file(self) -> Path:
        return self.resolve(self.paths.needs_attention_file)

    @property
    def logs_dir(self) -> Path:
        return self.resolve(self.paths.logs_dir)

    @property
    def tmp_dir(self) -> Path:
        return self.resolve(self.paths.tmp_dir)

    @property
    def vault_dir(self) -> Path:
        return self.resolve(self.paths.vault_dir)

    @property
    def skills_dir(self) -> Path:
        return self.resolve(self.paths.skills_dir)

    @property
    def enrich_transcript_prompt(self) -> Path:
        return self.resolve(self.prompts.enrich_transcript)

    @property
    def enrich_text_capture_prompt(self) -> Path:
        return self.resolve(self.prompts.enrich_text_capture)

    @property
    def create_skill_prompt(self) -> Path:
        return self.resolve(self.prompts.create_skill)

    @property
    def describe_image_post_prompt(self) -> Path:
        return self.resolve(self.prompts.describe_image_post)

    def require_webhook_secret(self) -> str:
        if not self.webhook_secret:
            raise RuntimeError(
                "REEL_WEBHOOK_SECRET is not set. Set it in your environment or .env "
                "before starting the webhook server."
            )
        return self.webhook_secret

    def require_anthropic_api_key(self) -> str:
        if not self.anthropic_api_key:
            raise MissingLlmCredentialError(
                "ANTHROPIC_API_KEY is not set. Set it in your environment or .env "
                "before running enrichment or skill generation."
            )
        return self.anthropic_api_key

    def require_groq_api_key(self) -> str:
        if not self.groq_api_key:
            raise MissingLlmCredentialError(
                "GROQ_API_KEY is not set. Set it in your environment or .env "
                "before running enrichment or skill generation with llm.provider: groq."
            )
        return self.groq_api_key

    def require_gemini_api_key(self) -> str:
        if not self.gemini_api_key:
            raise MissingLlmCredentialError(
                "GEMINI_API_KEY is not set. Set it in your environment or .env "
                "before running enrichment or skill generation with llm.provider: gemini."
            )
        return self.gemini_api_key

    def require_openrouter_api_key(self) -> str:
        if self.openrouter_api_key:
            return self.openrouter_api_key
        if not self.openrouter_api_keys:
            raise MissingLlmCredentialError(
                "OPENROUTER_API_KEY is not set. Set it in your environment or .env "
                "before running enrichment or skill generation with llm.provider: openrouter."
            )
        return self.openrouter_api_keys[0]

    def require_mistral_api_key(self) -> str:
        if not self.mistral_api_key:
            raise MissingLlmCredentialError(
                "MISTRAL_API_KEY is not set. Set it in your environment or .env "
                "before running enrichment or skill generation with llm.provider: mistral."
            )
        return self.mistral_api_key

    def require_nvidia_api_key(self) -> str:
        if not self.nvidia_api_key:
            raise MissingLlmCredentialError(
                "NVIDIA_API_KEY is not set. Set it in your environment or .env "
                "before using an llm.text_waterfall step with provider: nvidia."
            )
        return self.nvidia_api_key

    def require_instagram_cookies(self) -> tuple[str, str]:
        """Returns (kind, value): ("file", path) or ("browser", browser_name)."""
        if self.instagram_cookies_file:
            return "file", self.instagram_cookies_file
        if self.instagram_cookies_browser:
            return "browser", self.instagram_cookies_browser
        raise RuntimeError(
            "Instagram downloads require a logged-in session. Set "
            "REEL_INSTAGRAM_COOKIES_FILE (a Netscape-format cookies.txt) or "
            "REEL_INSTAGRAM_COOKIES_BROWSER (e.g. 'chrome') in .env - see docs/runbook.md."
        )

    def optional_ytdlp_cookies(self) -> tuple[str, str] | None:
        """Returns (kind, value) if configured, else None - unlike Instagram's cookies,
        these are optional: public YouTube works without them, but gated platforms
        (Facebook, LinkedIn) will fail with a clear "log in" error from yt-dlp itself
        if content requires auth and none is configured.
        """
        if self.ytdlp_cookies_file:
            return "file", self.ytdlp_cookies_file
        if self.ytdlp_cookies_browser:
            return "browser", self.ytdlp_cookies_browser
        return None

    def ensure_directories(self) -> None:
        for directory in (
            self.inbox_dir,
            self.logs_dir,
            self.tmp_dir,
            self.vault_dir,
            self.skills_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)


# Explicit environment override keys. Kept as a plain mapping (rather than generic
# prefix-scanning) so overrides are grep-able and typo-proof.
_ENV_OVERRIDES: dict[str, tuple[str, ...]] = {
    "REEL_VAULT_DIR": ("paths", "vault_dir"),
    "REEL_SKILLS_DIR": ("paths", "skills_dir"),
    "REEL_TRANSCRIPTION_BACKEND": ("transcription", "backend"),
    "REEL_WEBHOOK_HOST": ("webhook", "host"),
    "REEL_WEBHOOK_PORT": ("webhook", "port"),
    "REEL_WEBHOOK_BIND_RETRY_SECONDS": ("webhook", "bind_retry_seconds"),
    "REEL_LLM_PROVIDER": ("llm", "provider"),
    "REEL_OLLAMA_HOST": ("llm", "ollama_host"),
    "REEL_OPENAI_COMPAT_BASE_URL": ("llm", "openai_compat_base_url"),
    "REEL_LOG_LEVEL": ("log_level",),
}


def _apply_env_overrides(raw: dict, env: dict[str, str]) -> dict:
    for env_key, path in _ENV_OVERRIDES.items():
        value = env.get(env_key)
        if value is None or value == "":
            continue
        node = raw
        for key in path[:-1]:
            node = node.setdefault(key, {})
        leaf = path[-1]
        node[leaf] = int(value) if leaf == "port" else value
    return raw


def load_settings(
    config_path: Path | None = None,
    env: dict[str, str] | None = None,
) -> Settings:
    """Load Settings from a YAML file plus environment overrides.

    Args:
        config_path: path to settings.yaml. Defaults to config/settings.yaml at the project root.
        env: environment mapping to read overrides/secrets from. Defaults to os.environ,
            after loading PROJECT_ROOT/.env into it (real .env values never override
            already-set process env vars). Pass an explicit dict (e.g. in tests) to
            bypass .env loading entirely.
    """
    if env is None:
        load_dotenv(PROJECT_ROOT / ".env")
        env = dict(os.environ)
    else:
        env = dict(env)
    config_path = config_path or DEFAULT_SETTINGS_PATH

    raw: dict = {}
    if config_path.exists():
        loaded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        raw = loaded or {}

    raw = _apply_env_overrides(raw, env)

    return Settings(
        log_level=raw.get("log_level", "INFO"),
        paths=PathsConfig(**raw.get("paths", {})),
        prompts=PromptsConfig(**raw.get("prompts", {})),
        transcription=TranscriptionConfig(**raw.get("transcription", {})),
        llm=LlmConfig(**raw.get("llm", {})),
        enrichment=EnrichmentConfig(**raw.get("enrichment", {})),
        skill_writer=SkillWriterConfig(**raw.get("skill_writer", {})),
        image_description=ImageDescriptionConfig(**raw.get("image_description", {})),
        download=DownloadConfig(**raw.get("download", {})),
        text_capture=TextCaptureConfig(**raw.get("text_capture", {})),
        webhook=WebhookConfig(**raw.get("webhook", {})),
        maintenance=MaintenanceConfig(**raw.get("maintenance", {})),
        retry=RetryConfig(**raw.get("retry", {})),
        comment_gate=CommentGateConfig(**raw.get("comment_gate", {})),
        visual=VisualConfig(**raw.get("visual", {})),
        agent_lists=AgentListsConfig(**raw.get("agent_lists", {})),
        webhook_secret=env.get("REEL_WEBHOOK_SECRET") or None,
        anthropic_api_key=env.get("ANTHROPIC_API_KEY") or None,
        openai_api_key=env.get("OPENAI_API_KEY") or None,
        groq_api_key=env.get("GROQ_API_KEY") or None,
        gemini_api_key=env.get("GEMINI_API_KEY") or None,
        openrouter_api_key=env.get("OPENROUTER_API_KEY") or None,
        openrouter_api_keys=list(
            dict.fromkeys(
                key
                for name in ("OPENROUTER_API_KEY", "OPENROUTER_API_KEY_2", "OPENROUTER_API_KEY_3")
                if (key := env.get(name))
            )
        ),
        mistral_api_key=env.get("MISTRAL_API_KEY") or None,
        nvidia_api_key=env.get("NVIDIA_API_KEY") or None,
        instagram_cookies_file=env.get("REEL_INSTAGRAM_COOKIES_FILE") or None,
        instagram_cookies_browser=env.get("REEL_INSTAGRAM_COOKIES_BROWSER") or None,
        ytdlp_cookies_file=env.get("REEL_YTDLP_COOKIES_FILE") or None,
        ytdlp_cookies_browser=env.get("REEL_YTDLP_COOKIES_BROWSER") or None,
        ig_browser_profile=env.get("REEL_IG_BROWSER_PROFILE") or None,
        ig_owner_handle=env.get("REEL_IG_OWNER_HANDLE") or None,
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Cached process-wide Settings, loaded from the default location.

    Tests and callers needing custom config/env should use load_settings() directly
    instead of this cached accessor.
    """
    return load_settings()
