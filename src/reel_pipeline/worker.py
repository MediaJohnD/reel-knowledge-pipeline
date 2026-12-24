"""Orchestrates a single pass of the pipeline: validate/dedup -> download ->
transcribe -> enrich -> write note -> optionally write skill -> persist state.

Every stage updates state.json before moving to the next, so a crash mid-item
leaves an accurate `status` behind and the next run_once() will pick the item
back up via QueueManager.get_actionable_items() (restart-safe, idempotent).

run_once() is guarded by its own cross-process file lock (see RunOnceLockError
below), held for the entire pass so two run_once() calls (a concurrent CLI
invocation, or the webhook server's own background run) never process the
same item twice. webhook_server.py's threading.Lock only prevents overlapping
webhook-triggered runs *within that one long-lived process* - it does nothing
for a manually-invoked `run-once` CLI call racing against the webhook server,
or two manual CLI calls racing against each other; run_once()'s own lock
covers all of those cases.

Separately, every individual state.json read-modify-write (add_url,
update_record, sync_queue_file_into_state) goes through
QueueManager._locked_mutate(), which uses a *different* lock file so that
webhook registration (add_url()) is never blocked waiting behind an
in-progress backlog pass - see queue_manager.py.
"""

from __future__ import annotations

import json
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import repeat
from pathlib import Path
from typing import Protocol
from urllib.parse import urlparse

import httpx
from filelock import FileLock
from filelock import Timeout as FileLockTimeout

from reel_pipeline.config import Settings
from reel_pipeline.downloader import (
    Downloader,
    DownloadError,
    NoMediaError,
    PostUnavailableError,
    _extract_first_frame,
    _extract_frames,
    _video_has_audio_stream,
    get_downloader,
    is_refusal,
)
from reel_pipeline.enricher import Enricher
from reel_pipeline.image_describer import (
    ImageDescriber,
    ImageDescriptionError,
    get_image_describer,
)
from reel_pipeline.llm_client import GpuLeaseHeldError, LlmCallError
from reel_pipeline.logging_setup import get_logger, log_context
from reel_pipeline.models import (
    AUDIO_SUFFIXES,
    IMAGE_SUFFIXES,
    VIDEO_SUFFIXES,
    ContentItem,
    DownloadResult,
    EnrichmentResult,
    ItemStage,
    ItemStatus,
    MediaType,
    StateRecord,
    TranscriptResult,
)
from reel_pipeline.obsidian_writer import write_note
from reel_pipeline.queue_manager import QueueManager
from reel_pipeline.skill_writer import SkillWriter
from reel_pipeline.text_fetcher import (
    ArchiveEligibleError,
    LegalPageError,
    MediaFound,
    SourceHTTPError,
    TextFetcher,
    TextFetchError,
    archive_reason,
    get_text_fetcher,
    is_legal_boilerplate,
)
from reel_pipeline.transcriber import Transcriber, get_transcriber
from reel_pipeline.validators import validate_url
from reel_pipeline.visual_analysis import analyze_video, enrichment_block, probe_duration

logger = get_logger(__name__)

# Room for a Threads post with 15 replies of 500 characters each, and its source lines.
_CAPTION_MAX_CHARS = 10000
# Below this, a media page's text is a login wall or a stub rather than the post.
_MEDIA_TEXT_FALLBACK_MIN_CHARS = 200


def _with_visual_text(transcript: TranscriptResult) -> TranscriptResult:
    """What the enrichment model reads: the transcript plus the on-screen text
    and editing summary, so tips shown only on screen reach the takeaways. The
    note keeps them apart (a Visuals section), so this copy is never saved."""
    if transcript.visual is None:
        return transcript
    text = f"{transcript.text}\n\n{enrichment_block(transcript.visual)}".strip()
    return transcript.model_copy(update={"text": text})


def describe_exc(exc: BaseException) -> str:
    """Error text for logs and needs-attention.txt.

    Not every exception stringifies to something: one reached
    needs-attention.txt on 2026-08-14 as a bare "processing failed: " with no
    type name and no context, which is impossible to diagnose after the fact.
    repr() always names the type, so use it whenever str() comes back blank.
    """
    return str(exc) or repr(exc)


def _cause[E: BaseException](exc: BaseException | None, kind: type[E]) -> E | None:
    """The first `kind` in the exception's cause chain. The stage modules wrap
    LlmCallError in their own types, so the raised exception alone says nothing.
    """
    while exc is not None:
        if isinstance(exc, kind):
            return exc
        exc = exc.__cause__
    return None


def _is_terminal_failure(exc: BaseException) -> bool:
    """True for failures the retry budget cannot fix, only postpone.

    The retry schedule assumes every failure might be a blip. Some are not: a
    request-level 4xx from a provider, or an environment that cannot do what
    was asked, will answer identically on attempt 5 as on attempt 1. Feeding
    those through the full backoff kept dead items in the queue for ~27h and
    made needs-attention.txt read as though the pipeline were still trying.

    Deliberately conservative - only failures that are deterministic *by type
    or status code* qualify, never ones guessed at from message text, so a
    reworded error can't silently change retry behaviour. (PostUnavailableError
    is typed from Instagram's API message field, and a reworded message there
    falls back to normal retries, never the other way.) Notably absent:
    yt-dlp's HTTP 403, which looks deterministic and is not (an item that gave
    up "permanently" at 19:06 on 2026-08-21 succeeded at 19:49 untouched).
    """
    # Deliberately not _cause(): the waterfall raises only its last rung's error,
    # and a missing local tag (404) would park every queued item after one try.
    # Wrapped LLM errors keep the normal bounded retries.
    if isinstance(exc, LlmCallError):
        return exc.is_terminal
    if isinstance(exc, (PostUnavailableError, LegalPageError)):
        return True
    if isinstance(exc, EmptyTranscriptError):
        # Waiting adds no speech to a silent clip and no text to a page that
        # has none. Every transcript source raises rather than returning an
        # empty-but-successful result when it is *degraded* - the vision
        # waterfall re-raises its last LlmCallError (every provider treats an
        # empty completion as an error), the text fetchers raise TextFetchError
        # on transport/HTTP/app-shell failures, and whisper raises
        # TranscriptionError on a decode failure - so an empty transcript means
        # the source really is empty. Terminal here only stops the *automatic*
        # backoff retries, which would re-read the same source for the same
        # nothing; an explicit `retry` still re-runs the transcribe stage for
        # real, because _write_transcript_cache refuses to cache an empty
        # transcript (see there for why that matters).
        return True
    # asyncio raises a bare NotImplementedError when the running loop can't do
    # what a library asked of it (e.g. spawn a subprocess). That is fixed by
    # changing config or code, never by waiting for a backoff to elapse.
    return isinstance(exc, NotImplementedError)


class EnrichmentProvider(Protocol):
    def enrich(self, transcript: TranscriptResult, source_url: str) -> EnrichmentResult: ...


class SkillGenerator(Protocol):
    def generate(self, item: ContentItem) -> Path | None: ...


class EmptyTranscriptError(RuntimeError):
    """Raised when a stage produced a transcript with no text in it.

    An empty transcript is not a transcript, but nothing upstream treats it as
    a failure: faster-whisper returns "" for a clip with no speech, and a text
    capture can extract nothing from a page it fetched successfully. Enrichment
    then does what it is asked and titles the emptiness ("No Transcript
    Available"), the note is written, and the item is marked DONE - so the
    failure never appears in state.json and shows up only as vault noise. Two
    such notes reached the vault on 2026-08-20.
    """


class RunOnceLockError(RuntimeError):
    """Raised when run_once() can't acquire the cross-process state.json lock
    within the timeout - another run_once() (this process, another CLI
    invocation, or the webhook server) is still running after an unexpectedly
    long time, which likely means something is stuck rather than just busy.
    """


@dataclass
class RunSummary:
    processed: int = 0
    done: int = 0
    failed: int = 0
    note_paths: list[str] = field(default_factory=list)
    skill_paths: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    # Set when the pass stopped early because the LLM provider account itself
    # is failing (see WorkerPipeline.process_item). Distinct from `errors`:
    # those are per-item, this one means the remaining queue was never tried.
    provider_outage: str | None = None
    source_failures_ignored: int = 0


class WorkerPipeline:
    def __init__(
        self,
        settings: Settings,
        queue_manager: QueueManager,
        downloader: Downloader,
        transcriber: Transcriber,
        image_describer: ImageDescriber,
        text_fetcher: TextFetcher,
        enricher: EnrichmentProvider,
        skill_writer: SkillGenerator,
        llm_client: httpx.Client | None = None,
    ):
        self.settings = settings
        self.queue_manager = queue_manager
        self.downloader = downloader
        self.transcriber = transcriber
        self.image_describer = image_describer
        self.text_fetcher = text_fetcher
        self.enricher = enricher
        self.skill_writer = skill_writer
        self._llm_client = llm_client
        # Set by process_item() when a provider account-level failure (402/401/
        # 403) is seen, read by _run_once_locked() to stop the pass.
        self._provider_outage: str | None = None

    def process_item(self, record: StateRecord) -> StateRecord:
        self._source_failure_ignored = False
        try:
            transcript: TranscriptResult | None = None
            enrichment: EnrichmentResult | None = None
            download_result: DownloadResult | None = None
            # What yt-dlp may be sent again for a silent clip's pictures. Only a URL
            # that passed validation: a direct file's host never did, so it stays None.
            media_retry_url: str | None = None if record.content_kind == "text" else record.url

            cached_transcript = (
                self._cached_transcript_result(record.content_id)
                if record.last_completed_stage is not None
                else None
            )
            cached_enrichment = (
                self._cached_enrichment_result(record.content_id)
                if record.last_completed_stage is not None
                else None
            )

            if (
                record.last_completed_stage is ItemStage.ENRICHED
                and cached_transcript is not None
                and cached_enrichment is not None
            ):
                transcript = cached_transcript
                enrichment = cached_enrichment
                log_context(
                    logger,
                    20,
                    "reusing cached enrichment from a previous attempt",
                    content_id=record.content_id,
                )
            elif (
                record.last_completed_stage in (ItemStage.TRANSCRIBED, ItemStage.ENRICHED)
                and cached_transcript is not None
            ):
                transcript = cached_transcript
                log_context(
                    logger,
                    20,
                    "reusing cached transcript from a previous attempt",
                    content_id=record.content_id,
                )
            elif record.content_kind == "text":
                record.status = ItemStatus.DOWNLOADING
                self.queue_manager.update_record(record)
                try:
                    transcript = self._capture_text(record)
                except MediaFound as found:
                    try:
                        download_result = self._download_found_media(found, record.content_id)
                    except DownloadError as exc:
                        # A short link onto a post with no video (lnkd.in -> a
                        # LinkedIn text post): the post's own page holds the text.
                        if found.url is None or not self._text_fallback_allowed(
                            exc, found.url, record
                        ):
                            raise
                        transcript = self._media_text_fallback(record, exc, url=found.url)
                        self._write_transcript_cache(record.content_id, transcript)
                        record.last_completed_stage = ItemStage.TRANSCRIBED
                    else:
                        media_retry_url = found.url
                        record.last_completed_stage = ItemStage.DOWNLOADED
                        log_context(
                            logger,
                            20,
                            "link turned out to be media",
                            content_id=record.content_id,
                            url=found.url or record.url,
                        )
                else:
                    log_context(
                        logger, 20, "text captured", content_id=record.content_id, url=record.url
                    )
                    self._write_transcript_cache(record.content_id, transcript)
                    record.last_completed_stage = ItemStage.TRANSCRIBED
            else:
                cached_download = (
                    self._cached_download_result(record.content_id)
                    if record.last_completed_stage is not None
                    else None
                )
                if (
                    record.last_completed_stage
                    in (
                        ItemStage.DOWNLOADED,
                        ItemStage.TRANSCRIBED,
                        ItemStage.ENRICHED,
                    )
                    and cached_download is not None
                ):
                    download_result = cached_download
                    log_context(
                        logger,
                        20,
                        "reusing cached download from a previous attempt",
                        content_id=record.content_id,
                    )
                else:
                    record.status = ItemStatus.DOWNLOADING
                    self.queue_manager.update_record(record)
                    try:
                        download_result = self.downloader.download(record.url, record.content_id)
                    except DownloadError as exc:
                        if not self._text_fallback_allowed(exc, record.url, record):
                            raise
                        transcript = self._media_text_fallback(record, exc)
                        self._write_transcript_cache(record.content_id, transcript)
                        record.last_completed_stage = ItemStage.TRANSCRIBED
                    else:
                        self._save_caption(record.content_id, download_result.caption)
                        record.last_completed_stage = ItemStage.DOWNLOADED
                        log_context(
                            logger, 20, "downloaded", content_id=record.content_id, url=record.url
                        )

            if transcript is None:
                # transcript is only still None here via the media (non-text) branch
                # above, which always assigns download_result before falling through.
                assert download_result is not None
                record.status = ItemStatus.TRANSCRIBING
                self.queue_manager.update_record(record)
                media_paths = [Path(p) for p in download_result.media_paths]
                videos: list[Path] = []
                spoken_words: int | None = None
                if download_result.media_type is MediaType.IMAGE:
                    try:
                        transcript = self.image_describer.describe(media_paths, record.content_id)
                    except ImageDescriptionError:
                        # A text page's own words outlive pictures no model could read.
                        has_text = record.content_kind == "text" and download_result.caption
                        if not (has_text and self._on_last_attempt(record)):
                            raise
                        transcript = TranscriptResult(
                            content_id=record.content_id,
                            text="[The pictures could not be read]",
                            backend="none",
                        )
                else:
                    transcript = self._transcribe_media_paths(media_paths, record.content_id)
                    spoken_words = len(transcript.text.split()) or None
                    videos = [p for p in media_paths if p.suffix.lower() in VIDEO_SUFFIXES]
                    fetch_video = getattr(self.downloader, "download_video", None)
                    if (
                        not videos
                        and not transcript.text.strip()
                        and fetch_video
                        and media_retry_url is not None
                    ):
                        # yt-dlp fetched audio only; a speechless clip needs its pictures.
                        videos = [fetch_video(media_retry_url, record.content_id)]
                    if videos and not transcript.text.strip():
                        # Audio but no speech (music bed + on-screen text): the
                        # visuals carry the content, so describe sampled frames.
                        frames = [f for p in videos for f in _extract_frames(p)]
                        transcript = self.image_describer.describe(frames, record.content_id)
                if download_result.caption and download_result.caption.strip():
                    caption = download_result.caption.strip()[:_CAPTION_MAX_CHARS]
                    transcript = transcript.model_copy(
                        update={"text": f"{transcript.text}\n\n[Post caption]\n{caption}".strip()}
                    )
                if download_result.media_type is not MediaType.IMAGE:
                    transcript = self._add_visual_analysis(
                        record.content_id,
                        transcript,
                        videos,
                        media_retry_url,
                        download_result.duration_seconds,
                        spoken_words,
                    )
                self._write_transcript_cache(record.content_id, transcript)
                record.last_completed_stage = ItemStage.TRANSCRIBED
                log_context(
                    logger,
                    20,
                    "transcribed",
                    content_id=record.content_id,
                    media_type=download_result.media_type.value,
                )

            # Deliberately outside the `if transcript is None` block above: this
            # has to cover every branch that can produce a transcript - media
            # (audio or vision), text capture, and the cached-transcript reuse
            # near the top - rather than only the one that happens to produce
            # empties today. Raising routes the item to needs-attention.txt
            # through process_item's handler, the same way an
            # ImageDescriptionError does, instead of writing a content-free note.
            if not transcript.text.strip():
                empty = EmptyTranscriptError(
                    f"transcript for {record.url} is empty - nothing to enrich "
                    "(no speech in the media, or no extractable text at the source)"
                )
                if record.content_kind == "text":
                    raise empty
                transcript = self._media_text_fallback(record, empty)
                self._write_transcript_cache(record.content_id, transcript)

            if enrichment is None:
                record.status = ItemStatus.ENRICHING
                self.queue_manager.update_record(record)
                enrichment = self.enricher.enrich(_with_visual_text(transcript), record.url)
                self._write_enrichment_cache(record.content_id, enrichment)
                record.last_completed_stage = ItemStage.ENRICHED
                log_context(
                    logger,
                    20,
                    "enriched",
                    content_id=record.content_id,
                    high_signal=enrichment.high_signal,
                )

            record.status = ItemStatus.WRITING_NOTE
            self.queue_manager.update_record(record)
            content_item = ContentItem(
                content_id=record.content_id,
                source_url=record.url,
                created_at=datetime.now(UTC),
                transcript=transcript,
                enrichment=enrichment,
            )
            note_path = write_note(self.settings, content_item)
            record.last_completed_stage = ItemStage.NOTE_WRITTEN

            previous_note_path = record.note_path
            previous_skill_path = record.skill_path
            record.status = ItemStatus.DONE
            record.note_path = str(note_path)
            # Not yet known at this point - only the try/except below (skill
            # generation, not yet attempted) determines these. Clearing them here
            # (rather than leaving the previous attempt's values) avoids a crash
            # during skill generation permanently recording a stale skill_path/
            # skill_error pointing at an older run's outcome.
            record.skill_path = None
            record.skill_error = None
            record.error = None
            record.attempt_count = 0
            record.next_retry_at = None
            log_context(
                logger,
                20,
                "note written",
                content_id=record.content_id,
                note_path=str(note_path),
            )
            # Persist the DONE status now, before attempting skill generation - the
            # slowest, most kill-prone remaining step. Without this, a crash (hard
            # kill, OOM, power loss) during skill generation would leave state.json
            # showing the pre-DONE status, causing the next run_once() to redo the
            # entire pipeline (download/transcribe/enrich/write) for an item whose
            # note already exists on disk. See finding Important #1 in the state
            # reliability final review.
            self.queue_manager.update_record(record)

            # Skill generation is optional and independent of the note's success -
            # its failure must never mark an already-written note as FAILED (that
            # would re-run the whole pipeline next pass for something that already
            # succeeded). See docs/superpowers/specs/2026-07-29-state-reliability-design.md.
            try:
                skill_path = self.skill_writer.generate(content_item)
                record.skill_path = str(skill_path) if skill_path else None
                record.skill_error = None
            except Exception as exc:  # noqa: BLE001 - must never fail the whole item
                record.skill_path = None
                record.skill_error = describe_exc(exc)
                log_context(
                    logger,
                    30,
                    "skill generation failed",
                    content_id=record.content_id,
                    error=describe_exc(exc),
                )

            self._cleanup_tmp_dir(record.content_id)
            self._cleanup_stale_note(previous_note_path, record.note_path)
            self._cleanup_stale_skill(previous_skill_path, record.skill_path)

        except Exception as exc:  # noqa: BLE001 - any stage failure must be recorded, not raised
            new_error = describe_exc(exc)
            previous_error = record.error
            schedule = self.settings.retry.backoff_schedule_minutes
            if _cause(exc, GpuLeaseHeldError):
                # A bench, training or game mode has the GPU. Same as an outage
                # for the retry budget, but the pass goes on: items that a cloud
                # rung can serve are unaffected.
                record.status = ItemStatus.FAILED
                record.next_retry_at = datetime.now(UTC) + timedelta(minutes=schedule[0])
            elif (llm_error := _cause(exc, LlmCallError)) and llm_error.is_account_level:
                # The provider account is dead (no credit, bad key), which is
                # equally true of every queued item and says nothing about this
                # URL. Charging it an attempt walks healthy items to
                # FAILED_PERMANENT for someone else's billing problem - exactly
                # what cost 22 items during the 2026-08-16 402 outage.
                # Leave attempt_count alone, retry on the shortest backoff step,
                # and let run_once() stop the pass rather than burn the queue.
                self._provider_outage = new_error
                record.status = ItemStatus.FAILED
                record.next_retry_at = datetime.now(UTC) + timedelta(minutes=schedule[0])
            elif _is_terminal_failure(exc):
                # Deterministic: waiting out the backoff cannot change the
                # answer, so spending the remaining attempts on it just parks a
                # dead item in the queue for another ~27h before reaching the
                # same verdict. Record the attempt, then stop.
                record.attempt_count += 1
                record.status = ItemStatus.FAILED_PERMANENT
                record.next_retry_at = None
            else:
                record.attempt_count += 1
                if record.attempt_count >= self.settings.retry.max_attempts:
                    record.status = ItemStatus.FAILED_PERMANENT
                    record.next_retry_at = None
                else:
                    record.status = ItemStatus.FAILED
                    backoff_index = min(record.attempt_count, len(schedule)) - 1
                    record.next_retry_at = datetime.now(UTC) + timedelta(
                        minutes=schedule[backoff_index]
                    )
            record.error = new_error
            # Page 4xx do not fail the pass even while their normal retries
            # remain. Other content failures qualify only once we give up.
            self._source_failure_ignored = (
                not _cause(exc, LlmCallError)
                and not _cause(exc, GpuLeaseHeldError)
                and (
                    (
                        isinstance(exc, SourceHTTPError)
                        and 400 <= exc.status_code < 500
                        and exc.status_code not in (408, 429)
                    )
                    or (
                        record.status is ItemStatus.FAILED_PERMANENT
                        and isinstance(
                            exc, (PostUnavailableError, LegalPageError, EmptyTranscriptError)
                        )
                    )
                )
            )
            # Log a fresh needs-attention line when this is a new failure (first
            # occurrence, or the error changed) - not on every identical retry, which
            # would otherwise grow needs-attention.txt by one line per run-once forever.
            # Also always log once on the FAILED -> FAILED_PERMANENT transition, even
            # if the error text is identical to the previous attempt (the overwhelmingly
            # common case) - otherwise the moment the pipeline gives up on an item never
            # reaches the human-readable log at all.
            just_gave_up = record.status is ItemStatus.FAILED_PERMANENT
            if just_gave_up:
                reason = (
                    f"giving up after {record.attempt_count} attempts (permanent failure): "
                    f"{new_error}"
                )
                self.queue_manager.append_needs_attention(record.url, reason)
            elif new_error != previous_error and not _cause(exc, GpuLeaseHeldError):
                reason = f"processing failed: {new_error}"
                self.queue_manager.append_needs_attention(record.url, reason)
            log_context(
                logger,
                40,
                "processing failed",
                content_id=record.content_id,
                error=new_error,
                attempt_count=record.attempt_count,
                status=record.status.value,
            )

        self.queue_manager.update_record(record)
        return record

    def _on_last_attempt(self, record: StateRecord) -> bool:
        return record.attempt_count + 1 >= self.settings.retry.max_attempts

    def _capture_text(self, record: StateRecord) -> TranscriptResult:
        result = self._fetch_text(record)
        if is_legal_boilerplate(result.text):
            raise LegalPageError("only a legal or consent page (terms, privacy notice, opt-in)")
        return result

    def _fetch_text(self, record: StateRecord) -> TranscriptResult:
        """The page's text. When retries have run out on a failure that might have been
        temporary, the archive gets one try before the item gives up."""
        try:
            return self.text_fetcher.fetch(record.url, record.content_id)
        except ArchiveEligibleError as exc:
            fetch_archived = getattr(self.text_fetcher, "fetch_archived", None)
            if fetch_archived is None or not self._on_last_attempt(record):
                raise
            try:
                return fetch_archived(record.url, record.content_id, archive_reason(exc))
            except TextFetchError as archive_error:
                raise type(exc)(f"{exc}; archive: {archive_error}") from exc

    def _download_found_media(self, found: MediaFound, content_id: str) -> DownloadResult:
        result = found.result
        if result is None:
            # The fetcher checks this too. This is the last stop before yt-dlp or
            # gallery-dl, and neither may be handed a host that didn't pass.
            if not found.url or not validate_url(found.url, self.settings).ok:
                raise TextFetchError(f"refusing to download unvalidated media {found.url!r}")
            result = self.downloader.download(found.url, content_id)
        parts = [part for part in (found.context, result.caption) if part and part.strip()]
        caption = "\n\n".join(parts) or None
        result = result.model_copy(update={"caption": caption})
        self._save_caption(content_id, caption)
        return result

    def _save_caption(self, content_id: str, caption: str | None) -> None:
        if caption:
            # Read back by _cached_download_result if transcribing fails.
            caption_file = self.settings.tmp_dir / content_id / "caption.txt"
            caption_file.parent.mkdir(parents=True, exist_ok=True)
            caption_file.write_text(caption, encoding="utf-8")

    def _text_fallback_allowed(self, exc: DownloadError, url: str, record: StateRecord) -> bool:
        """A failed download may try text capture: never for a gone post or a
        refusal, at once for no media, else only on the last attempt."""
        if isinstance(exc, PostUnavailableError) or is_refusal(exc, url):
            return False
        return isinstance(exc, NoMediaError) or self._on_last_attempt(record)

    def _media_text_fallback(
        self, record: StateRecord, cause: Exception, url: str | None = None
    ) -> TranscriptResult:
        """Text capture of `url` (default: the item's own) for a post with nothing to
        download, on the configured hosts only. If it comes up short the original
        error stands, with the reason added."""
        url = url or record.url
        host = (urlparse(url).hostname or "").lower()
        domains = self.settings.text_capture.media_text_fallback_domains
        if not any(host == d or host.endswith(f".{d}") for d in domains):
            raise cause
        try:
            result = self.text_fetcher.fetch(url, record.content_id)
        except MediaFound:
            reason = "the page only held media"
        except TextFetchError as exc:
            reason = str(exc)
        else:
            if is_legal_boilerplate(result.text):
                reason = "only a legal or consent page"
            elif len(result.text.strip()) >= _MEDIA_TEXT_FALLBACK_MIN_CHARS:
                log_context(
                    logger,
                    30,
                    "no media, kept the post's text instead",
                    content_id=record.content_id,
                    url=url,
                )
                return result
            else:
                reason = f"only {len(result.text.strip())} chars"
        raise type(cause)(f"{cause}; text capture fallback failed: {reason}") from cause

    def _add_visual_analysis(
        self,
        content_id: str,
        transcript: TranscriptResult,
        videos: list[Path],
        retry_url: str | None,
        duration: float | None,
        spoken_words: int | None,
    ) -> TranscriptResult:
        """Frames, on-screen text, cuts and pacing (visual_analysis.py). Optional:
        any failure is logged and the item goes on with its transcript alone."""
        cfg = self.settings.visual
        if not cfg.enabled or (duration is not None and duration > cfg.max_duration_seconds):
            return transcript
        try:
            if not videos:
                fetch_video = getattr(self.downloader, "download_video", None)
                if not (cfg.fetch_video and fetch_video and retry_url):
                    return transcript
                videos = [fetch_video(retry_url, content_id)]
            if duration is None and probe_duration(videos[0]) > cfg.max_duration_seconds:
                return transcript
            analysis = analyze_video(
                videos[0],
                self.settings.tmp_dir / content_id / "visual",
                cfg,
                spoken_words,
                known_text=transcript.text,  # speech + post caption: checks OCR lines
            )
        except Exception as exc:  # noqa: BLE001 - optional stage, must never fail the item
            log_context(
                logger,
                30,
                "visual analysis skipped",
                content_id=content_id,
                error=describe_exc(exc),
            )
            return transcript
        if analysis.duration_seconds > cfg.max_duration_seconds:
            return transcript
        log_context(
            logger,
            20,
            "visual analysis done",
            content_id=content_id,
            cuts=len(analysis.cut_times),
            on_screen_lines=len(analysis.on_screen_text),
        )
        return transcript.model_copy(update={"visual": analysis})

    def _cached_download_result(self, content_id: str) -> DownloadResult | None:
        """Returns a DownloadResult reconstructed from files still present in
        data/tmp/<content_id>/, or None if the directory is empty/missing (e.g.
        _sweep_stale_tmp_dirs() already reclaimed it, or this is a fresh item).
        Only media_paths/media_type/caption are reconstructable this way - platform/
        source_title/duration_seconds are lost on resume, which is fine since
        nothing downstream of the download stage consumes them.
        """
        tmp_dir = self.settings.tmp_dir / content_id
        if not tmp_dir.is_dir():
            return None
        # Written by process_item after a fresh download, and by
        # QueueManager.add_share() when a screenshot is shared with text.
        caption_file = tmp_dir / "caption.txt"
        caption = caption_file.read_text(encoding="utf-8") if caption_file.is_file() else None
        files = sorted(p for p in tmp_dir.rglob("*") if p.is_file())
        if not files:
            return None
        # ".mp3"/".m4a"/".wav" are yt-dlp's own audio-only extraction output -
        # always genuinely audio by construction, no ambiguity. ".mp4"/".mov"/
        # ".webm"/".mkv" are video *containers*, which - same as a fresh
        # gallery-dl download (see downloader._video_has_audio_stream) - can
        # be a silent Instagram "motion photo" with nothing to transcribe.
        # Reusing that same check here closes the same gap on the resume
        # path: without it, resuming after a crash between download and
        # transcribe would re-derive VIDEO for a silent clip a fresh download
        # would now correctly call IMAGE.
        audio_files = [p for p in files if p.suffix.lower() in AUDIO_SUFFIXES]
        video_containers = [p for p in files if p.suffix.lower() in VIDEO_SUFFIXES]
        if audio_files:
            # download_video()'s copy of the same clip, left by a run that stopped
            # during visual analysis; counting it would transcribe the clip twice.
            video_containers = [p for p in video_containers if p.stem != "video"]
        real_videos = audio_files + [p for p in video_containers if _video_has_audio_stream(p)]
        if real_videos:
            return DownloadResult(
                content_id=content_id,
                media_type=MediaType.VIDEO,
                media_paths=[str(p) for p in real_videos],
                platform="cached",
                caption=caption,
            )

        images = [p for p in files if p.suffix.lower() in IMAGE_SUFFIXES]
        real_video_set = set(real_videos)
        silent_videos = [p for p in video_containers if p not in real_video_set]
        images += [_extract_first_frame(p) for p in silent_videos]
        if images:
            return DownloadResult(
                content_id=content_id,
                media_type=MediaType.IMAGE,
                media_paths=[str(p) for p in images],
                platform="cached",
                caption=caption,
            )
        return None

    def _cached_transcript_result(self, content_id: str) -> TranscriptResult | None:
        """Returns a TranscriptResult cached under data/tmp/<content_id>/ by a
        previous attempt, or None if missing/unreadable. Mirrors
        _cached_download_result's "trust but verify" pattern: last_completed_stage
        alone is never enough - the artifact must actually still be present.
        """
        path = self.settings.tmp_dir / content_id / "transcript.json"
        if not path.is_file():
            return None
        try:
            return TranscriptResult.model_validate_json(path.read_text(encoding="utf-8"))
        except ValueError:
            return None

    def _write_transcript_cache(self, content_id: str, transcript: TranscriptResult) -> None:
        """Caches a transcript for re-use by a later attempt - except an empty
        one, which is deliberately not cached.

        An empty transcript is about to raise EmptyTranscriptError, which
        _is_terminal_failure treats as terminal, so the only way back is an
        explicit `retry`. Caching the empty result would make that retry a
        no-op: the reuse branch in process_item would hand the same "" straight
        back to the same raise, and the item would return to FAILED_PERMANENT
        on attempt 1 forever, with the documented remedy silently unable to
        remedy anything. Not writing it leaves last_completed_stage pointing at
        TRANSCRIBED with no artifact behind it, which the "trust but verify"
        reads in _cached_transcript_result already handle - the stage is
        skipped only when its output is actually still there. A retry therefore
        re-runs the transcribe/fetch stage (re-using the cached *download* when
        one is still on disk; a text item re-fetches the page, since that fetch
        is the stage).

        Deletes rather than merely skipping the write, so that "no usable
        cached transcript" and "no transcript.json" are the same thing
        unconditionally. They can come apart otherwise: this write happens just
        before last_completed_stage advances to TRANSCRIBED, so a crash in that
        window leaves a non-empty transcript.json on disk with the stage still
        DOWNLOADED. The next run re-transcribes (correctly, the stage looks
        incomplete), and if that run comes back empty, a skipped write would
        leave the stale non-empty file for the following retry to reuse - and
        write a note from content this attempt never produced.
        """
        if not transcript.text.strip():
            (self.settings.tmp_dir / content_id / "transcript.json").unlink(missing_ok=True)
            return
        tmp_dir = self.settings.tmp_dir / content_id
        tmp_dir.mkdir(parents=True, exist_ok=True)
        (tmp_dir / "transcript.json").write_text(transcript.model_dump_json(), encoding="utf-8")

    def _cached_enrichment_result(self, content_id: str) -> EnrichmentResult | None:
        """Same rationale as _cached_transcript_result, for the enrichment stage."""
        path = self.settings.tmp_dir / content_id / "enrichment.json"
        if not path.is_file():
            return None
        try:
            return EnrichmentResult.model_validate_json(path.read_text(encoding="utf-8"))
        except ValueError:
            return None

    def _write_enrichment_cache(self, content_id: str, enrichment: EnrichmentResult) -> None:
        tmp_dir = self.settings.tmp_dir / content_id
        tmp_dir.mkdir(parents=True, exist_ok=True)
        (tmp_dir / "enrichment.json").write_text(enrichment.model_dump_json(), encoding="utf-8")

    def _transcribe_media_paths(self, media_paths: list[Path], content_id: str) -> TranscriptResult:
        """Transcribes one or more video files and combines them into a single
        TranscriptResult - a multi-video Instagram carousel produces several files
        (see GalleryDlDownloader.download()), mirroring how image_describer.describe()
        already combines multiple images from a photo carousel into one description.
        """
        if len(media_paths) == 1:
            return self.transcriber.transcribe(media_paths[0], content_id)

        if self.settings.transcription.backend == "openai":
            # The hosted API calls are independent HTTP requests. Keep results in
            # media_paths order while limiting concurrent uploads so a large carousel
            # cannot overwhelm either the API or local bandwidth.
            with ThreadPoolExecutor(max_workers=min(len(media_paths), 4)) as executor:
                results = list(
                    executor.map(self.transcriber.transcribe, media_paths, repeat(content_id))
                )
        else:
            # Local faster-whisper reuses one cached CTranslate2 model (and possibly
            # one CUDA context); concurrent inference on that shared instance is not
            # a safe or useful default.
            results = [self.transcriber.transcribe(path, content_id) for path in media_paths]
        # Wordless clips are left out, so an all-wordless carousel combines to ""
        # and still trips the empty-transcript fallback/guard in process_item,
        # instead of a "[Clip 1/2] [Clip 2/2]" shell that reads as content.
        combined_text = "\n\n".join(
            f"[Clip {i + 1}/{len(results)}] {result.text}"
            for i, result in enumerate(results)
            if result.text.strip()
        )
        total_duration = sum(result.duration_seconds or 0.0 for result in results) or None
        language = next((result.language for result in results if result.language), None)
        return TranscriptResult(
            content_id=content_id,
            text=combined_text,
            language=language,
            backend=results[0].backend,
            duration_seconds=total_duration,
        )

    def _cleanup_stale_note(self, previous_path: str | None, new_path: str) -> None:
        """Reprocessing an already-DONE item (e.g. a concurrent duplicate run, or a
        manual retry after clearing an error) can produce a different title -
        enrichment is an LLM call, not deterministic - and note filenames are
        `<title-slug>.md` (no content_id prefix). Without this, the old file
        would sit in the vault forever as an orphan duplicate, indistinguishable
        from a genuinely different note.
        """
        if not previous_path or previous_path == new_path:
            return
        try:
            old_file = Path(previous_path)
            if old_file.is_file():
                old_file.unlink()
        except OSError as exc:
            log_context(
                logger, 30, "stale note cleanup failed", path=previous_path, error=describe_exc(exc)
            )

    def _cleanup_stale_skill(self, previous_path: str | None, new_path: str | None) -> None:
        """Same rationale as _cleanup_stale_note, for skill_writer's `<slug>/SKILL.md`
        artifacts - removes the whole stale `<slug>/` directory, not just the file.
        """
        if not previous_path or previous_path == new_path:
            return
        try:
            old_dir = Path(previous_path).parent
            if old_dir.is_dir():
                shutil.rmtree(old_dir)
        except OSError as exc:
            log_context(
                logger,
                30,
                "stale skill cleanup failed",
                path=previous_path,
                error=describe_exc(exc),
            )

    def _cleanup_tmp_dir(self, content_id: str) -> None:
        """Remove downloaded media for a successfully-processed item - its content is
        already captured in the note, so the raw file(s) under data/tmp/ serve no
        further purpose and would otherwise accumulate on disk indefinitely.
        """
        tmp_dir = self.settings.tmp_dir / content_id
        try:
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir)
        except OSError as exc:
            log_context(
                logger, 30, "tmp cleanup failed", content_id=content_id, error=describe_exc(exc)
            )

    def _warn_if_state_size_exceeds_threshold(self) -> None:
        """state.json is rewritten whole on every mutation - it's one JSON
        document - so a stage transition still costs O(n) bytes written, even
        though QueueManager now caches the parse and re-serializes only the
        record that actually changed (see load_state/save_state). Removing the
        remaining O(n) would mean giving up the single-file format (see
        docs/superpowers/specs/2026-07-29-state-reliability-design.md's
        "Deferred" section). This keeps that a monitored deferral: once
        item count reaches maintenance.state_size_warning_threshold, log a
        warning each run_once() pass so growth past that original assumption
        is visible instead of just slowly degrading. threshold <= 0 disables
        the check entirely.
        """
        threshold = self.settings.maintenance.state_size_warning_threshold
        if threshold <= 0:
            return
        item_count = len(self.queue_manager.load_state())
        if item_count >= threshold:
            log_context(
                logger,
                30,
                "state.json has grown large enough that its per-mutation "
                "full-rewrite cost may start to matter - see "
                "maintenance.state_size_warning_threshold in config/settings.yaml",
                item_count=item_count,
                threshold=threshold,
            )

    def _sweep_stale_tmp_dirs(self) -> None:
        """Reclaim data/tmp/<content_id>/ dirs left behind by items that never
        reached success (e.g. permanently-failing items) - _cleanup_tmp_dir only
        handles the success path, so these would otherwise accumulate forever.
        Age is judged by directory mtime, not item status, so it works even for
        content_ids no longer in state.json.
        """
        retention_days = self.settings.maintenance.tmp_retention_days
        if retention_days <= 0 or not self.settings.tmp_dir.exists():
            return
        cutoff = time.time() - retention_days * 86400
        for child in self.settings.tmp_dir.iterdir():
            if not child.is_dir():
                continue
            try:
                if child.stat().st_mtime < cutoff:
                    shutil.rmtree(child)
            except OSError as exc:
                log_context(
                    logger, 30, "stale tmp sweep failed", path=str(child), error=describe_exc(exc)
                )

    def run_once(self) -> RunSummary:
        """Acquires a lock (distinct from QueueManager's per-mutation state.json
        lock - see queue_manager.py's _locked_mutate()) before doing any work, so
        this run_once() can't interleave with another one in a different
        process (a concurrent CLI invocation, or the webhook server's own
        background run) - see this module's docstring for what goes wrong
        without it. This lock is deliberately a *different file* than the
        per-mutation one: run_once() holds this one for the whole pass while
        internally calling update_record() (via process_item()), which briefly
        acquires the per-mutation lock on every stage transition - using the
        same lock file for both would self-deadlock. Blocks up to 10 minutes
        for the lock (a full pass over a large backlog can legitimately take a
        while); past that, something is very likely stuck rather than just
        busy, so this raises instead of blocking forever. add_url() (webhook
        registration) never touches this lock, only the per-mutation one, so
        it's never blocked by an in-progress backlog pass.
        """
        try:
            lock_path = self.settings.state_file.with_suffix(".run_once.lock")
            try:
                with FileLock(str(lock_path), timeout=600):
                    return self._run_once_locked()
            except FileLockTimeout as exc:
                raise RunOnceLockError(
                    f"Could not acquire the run_once() lock ({lock_path}) within 600s - "
                    "another run_once() (this process, another CLI invocation, or the "
                    "webhook server) appears to be stuck rather than just busy."
                ) from exc
        finally:
            if self._llm_client is not None:
                self._llm_client.close()

    def _run_once_locked(self) -> RunSummary:
        self.settings.ensure_directories()
        self._sweep_stale_tmp_dirs()
        self.queue_manager.prune_needs_attention(
            self.settings.maintenance.needs_attention_retention_days
        )
        self.queue_manager.sync_queue_file_into_state()
        self._warn_if_state_size_exceeds_threshold()
        actionable = self.queue_manager.get_actionable_items()

        summary = RunSummary()
        self._provider_outage = None
        for record in actionable:
            self._source_failure_ignored = False
            result = self.process_item(record)
            summary.processed += 1
            if result.status is ItemStatus.DONE:
                summary.done += 1
                if result.note_path:
                    summary.note_paths.append(result.note_path)
                if result.skill_path:
                    summary.skill_paths.append(result.skill_path)
            else:
                summary.failed += 1
                if self._source_failure_ignored:
                    summary.source_failures_ignored += 1
                if result.error:
                    summary.errors.append(f"{result.content_id}: {result.error}")
            if self._provider_outage is not None:
                # Every remaining item would fail the same way, and each one
                # would first re-download its media into data/tmp/ that the
                # success-path cleanup then never reaches (181 MB stranded by
                # 2026-08-20). Stop instead; the untried items stay PENDING.
                summary.provider_outage = self._provider_outage
                log_context(
                    logger,
                    30,
                    "provider account failure - stopping this pass",
                    error=self._provider_outage,
                    remaining=len(actionable) - summary.processed,
                )
                break
        if summary.done:
            self._link_comment_gate_children()
        return summary

    def _link_comment_gate_children(self) -> None:
        """Wikilink finished DM-link notes from their parent reel's gated section."""
        from reel_pipeline import comment_gate

        try:
            state = json.loads(self.settings.state_file.read_text(encoding="utf-8"))
            comment_gate.link_children(self.settings, state.get("items", {}))
        except (OSError, ValueError, KeyError) as exc:
            log_context(logger, 30, "comment-gate backlinks failed", error=describe_exc(exc))


def build_worker(settings: Settings) -> WorkerPipeline:
    """Wire up the real (non-fake) implementations for CLI/webhook use."""
    # 600s (not the hosted-provider-sized 300s originally used here): a cold local
    # Ollama vision call pays a model-(re)load cost on top of inference - a real
    # 17-image carousel batch measured ~460s total across 3 batches after a fresh
    # model load, and Ollama unloads an idle model after ~5 minutes by default, so
    # 300s was tight enough to legitimately time out a batch that would otherwise
    # have succeeded (found 2026-08-21, walked a good item to failed_permanent).
    # Long enough for every supported LLM/vision provider; this keeps TCP/TLS
    # connections alive across all items in a run_once() pass.
    llm_client = httpx.Client(timeout=600.0)
    return WorkerPipeline(
        settings=settings,
        queue_manager=QueueManager(settings),
        downloader=get_downloader(settings),
        transcriber=get_transcriber(settings),
        image_describer=get_image_describer(settings, client=llm_client),
        text_fetcher=get_text_fetcher(settings),
        enricher=Enricher(settings, client=llm_client),
        skill_writer=SkillWriter(settings, client=llm_client),
        llm_client=llm_client,
    )
