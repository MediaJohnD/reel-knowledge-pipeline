from __future__ import annotations

import sys
import types
from datetime import UTC, datetime, timedelta

import pytest

from reel_pipeline.config import DownloadConfig, Settings, TextCaptureConfig
from reel_pipeline.models import ItemStatus, QueueSource
from reel_pipeline.queue_manager import QueueManager


def _install_fake_yt_dlp(monkeypatch, *, raises: bool):
    """Same pattern as tests/test_validators.py's helper - fakes yt_dlp for
    _classify_drive_url_kind()'s metadata-only probe.
    """

    class FakeYoutubeDL:
        def __init__(self, opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

        def extract_info(self, url, download=True):
            if raises:
                raise RuntimeError("[GoogleDrive] Unable to download JSON metadata: 400")
            return {"ext": "mp4"}

    fake_module = types.ModuleType("yt_dlp")
    fake_module.YoutubeDL = FakeYoutubeDL  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "yt_dlp", fake_module)


def make_settings(tmp_path) -> Settings:
    return Settings(
        project_root=tmp_path,
        download=DownloadConfig(
            allowed_domains=["youtube.com", "vimeo.com"],
            blocked_domains=["instagram.com"],
        ),
    )


def make_settings_with_text_capture(tmp_path) -> Settings:
    return Settings(
        project_root=tmp_path,
        download=DownloadConfig(allowed_domains=["youtube.com"], blocked_domains=["instagram.com"]),
        text_capture=TextCaptureConfig(blocked_domains=["evil.example.com"]),
    )


def test_get_actionable_items_excludes_failed_permanent(tmp_path):
    settings = make_settings(tmp_path)
    qm = QueueManager(settings)
    now = datetime.now(UTC)

    from reel_pipeline.models import StateRecord

    permanent = StateRecord(
        content_id="perm1",
        url="https://youtube.com/1",
        normalized_url="https://youtube.com/1",
        source=QueueSource.QUEUE_FILE,
        status=ItemStatus.FAILED_PERMANENT,
        added_at=now,
        updated_at=now,
    )
    qm.save_state({"perm1": permanent})

    assert qm.get_actionable_items() == []


def test_get_actionable_items_excludes_failed_item_whose_backoff_has_not_elapsed(tmp_path):
    settings = make_settings(tmp_path)
    qm = QueueManager(settings)
    now = datetime.now(UTC)

    from reel_pipeline.models import StateRecord

    waiting = StateRecord(
        content_id="wait1",
        url="https://youtube.com/1",
        normalized_url="https://youtube.com/1",
        source=QueueSource.QUEUE_FILE,
        status=ItemStatus.FAILED,
        added_at=now,
        updated_at=now,
        attempt_count=1,
        next_retry_at=now + timedelta(minutes=5),
    )
    ready = StateRecord(
        content_id="ready1",
        url="https://youtube.com/2",
        normalized_url="https://youtube.com/2",
        source=QueueSource.QUEUE_FILE,
        status=ItemStatus.FAILED,
        added_at=now,
        updated_at=now,
        attempt_count=1,
        next_retry_at=now - timedelta(minutes=1),
    )
    qm.save_state({"wait1": waiting, "ready1": ready})

    actionable_ids = {r.content_id for r in qm.get_actionable_items()}
    assert actionable_ids == {"ready1"}


def test_reset_for_retry_by_content_id_resets_failed_permanent_record(tmp_path):
    settings = make_settings(tmp_path)
    qm = QueueManager(settings)
    now = datetime.now(UTC)

    from reel_pipeline.models import ItemStage, StateRecord

    # Deliberately stale: Windows' clock granularity is coarse enough that a
    # `now` captured microseconds earlier can compare equal to the timestamp
    # reset_for_retry() writes, which says nothing either way.
    stale = now - timedelta(minutes=5)
    permanent = StateRecord(
        content_id="perm1",
        url="https://youtube.com/1",
        normalized_url="https://youtube.com/1",
        source=QueueSource.QUEUE_FILE,
        status=ItemStatus.FAILED_PERMANENT,
        added_at=stale,
        updated_at=stale,
        attempt_count=5,
        error="boom",
        last_completed_stage=ItemStage.DOWNLOADED,
    )
    qm.save_state({"perm1": permanent})

    reset_ids = qm.reset_for_retry(content_id="perm1")

    assert reset_ids == ["perm1"]
    record = qm.load_state()["perm1"]
    assert record.status == ItemStatus.PENDING
    assert record.attempt_count == 0
    assert record.next_retry_at is None
    assert record.error is None
    # Already-completed download stage is preserved so a retry doesn't
    # redownload media that's still on disk.
    assert record.last_completed_stage == ItemStage.DOWNLOADED
    # Regression: reset_for_retry() used to leave updated_at stale, unlike
    # every other mutation path in this file (update_record, _register, etc).
    assert record.updated_at > stale


def test_reset_for_retry_ignores_content_id_not_in_failed_permanent_status(tmp_path):
    settings = make_settings(tmp_path)
    qm = QueueManager(settings)
    now = datetime.now(UTC)

    from reel_pipeline.models import StateRecord

    still_failing = StateRecord(
        content_id="stillfailing",
        url="https://youtube.com/1",
        normalized_url="https://youtube.com/1",
        source=QueueSource.QUEUE_FILE,
        status=ItemStatus.FAILED,
        added_at=now,
        updated_at=now,
        attempt_count=2,
    )
    qm.save_state({"stillfailing": still_failing})

    reset_ids = qm.reset_for_retry(content_id="stillfailing")

    assert reset_ids == []
    record = qm.load_state()["stillfailing"]
    assert record.status == ItemStatus.FAILED
    assert record.attempt_count == 2


def test_reset_for_retry_all_failed_permanent_resets_only_those(tmp_path):
    settings = make_settings(tmp_path)
    qm = QueueManager(settings)
    now = datetime.now(UTC)

    from reel_pipeline.models import StateRecord

    perm_a = StateRecord(
        content_id="perma",
        url="https://youtube.com/a",
        normalized_url="https://youtube.com/a",
        source=QueueSource.QUEUE_FILE,
        status=ItemStatus.FAILED_PERMANENT,
        added_at=now,
        updated_at=now,
        attempt_count=5,
    )
    perm_b = StateRecord(
        content_id="permb",
        url="https://youtube.com/b",
        normalized_url="https://youtube.com/b",
        source=QueueSource.QUEUE_FILE,
        status=ItemStatus.FAILED_PERMANENT,
        added_at=now,
        updated_at=now,
        attempt_count=5,
    )
    still_failing = StateRecord(
        content_id="stillfailing",
        url="https://youtube.com/c",
        normalized_url="https://youtube.com/c",
        source=QueueSource.QUEUE_FILE,
        status=ItemStatus.FAILED,
        added_at=now,
        updated_at=now,
        attempt_count=1,
    )
    qm.save_state({"perma": perm_a, "permb": perm_b, "stillfailing": still_failing})

    reset_ids = qm.reset_for_retry(all_failed_permanent=True)

    assert set(reset_ids) == {"perma", "permb"}
    state = qm.load_state()
    assert state["perma"].status == ItemStatus.PENDING
    assert state["permb"].status == ItemStatus.PENDING
    assert state["stillfailing"].status == ItemStatus.FAILED


def test_sync_registers_new_pending_item_and_drains_queue_file(tmp_path):
    settings = make_settings(tmp_path)
    qm = QueueManager(settings)
    qm.queue_file.write_text("https://www.youtube.com/watch?v=abc123\n", encoding="utf-8")

    registered = qm.sync_queue_file_into_state()

    assert len(registered) == 1
    assert registered[0].status == ItemStatus.PENDING
    assert qm.queue_file.read_text(encoding="utf-8").strip() == ""

    state = qm.load_state()
    assert len(state) == 1


def test_sync_is_idempotent_across_restarts(tmp_path):
    settings = make_settings(tmp_path)
    qm = QueueManager(settings)
    qm.queue_file.write_text("https://www.youtube.com/watch?v=abc123\n", encoding="utf-8")

    first = qm.sync_queue_file_into_state()
    # Simulate re-adding the exact same URL (e.g. pasted twice) plus a restart with an
    # empty queue.txt (already drained) - state.json must be the thing that prevents dupes.
    qm.queue_file.write_text("https://www.youtube.com/watch?v=abc123\n", encoding="utf-8")
    second = qm.sync_queue_file_into_state()

    assert len(first) == 1
    assert len(second) == 0  # already known -> no new registration
    assert len(qm.load_state()) == 1


def test_blocked_domain_routes_to_needs_attention_not_state_pending(tmp_path):
    settings = make_settings(tmp_path)
    qm = QueueManager(settings)
    qm.queue_file.write_text("https://www.instagram.com/reel/xyz/\n", encoding="utf-8")

    registered = qm.sync_queue_file_into_state()

    assert len(registered) == 1
    assert registered[0].status == ItemStatus.BLOCKED
    needs_attention_content = qm.needs_attention_file.read_text(encoding="utf-8")
    assert "instagram" in needs_attention_content.lower()

    # Blocked items must never show up as actionable work for the worker.
    assert qm.get_actionable_items() == []


def test_needs_attention_is_not_duplicated_on_repeated_sync(tmp_path):
    settings = make_settings(tmp_path)
    qm = QueueManager(settings)
    qm.queue_file.write_text("https://www.instagram.com/reel/xyz/\n", encoding="utf-8")
    qm.sync_queue_file_into_state()

    qm.queue_file.write_text("https://www.instagram.com/reel/xyz/\n", encoding="utf-8")
    qm.sync_queue_file_into_state()

    content = qm.needs_attention_file.read_text(encoding="utf-8")
    lines = [line for line in content.splitlines() if line]
    assert len(lines) == 1


def test_webhook_add_url_dedups_against_queue_file_entry(tmp_path):
    settings = make_settings(tmp_path)
    qm = QueueManager(settings)
    qm.queue_file.write_text("https://www.youtube.com/watch?v=abc123\n", encoding="utf-8")
    qm.sync_queue_file_into_state()

    record = qm.add_url("https://youtube.com/watch?v=abc123", source=QueueSource.WEBHOOK)

    assert len(qm.load_state()) == 1
    assert record.source == QueueSource.QUEUE_FILE  # original registration wins


def test_get_actionable_items_excludes_done_and_blocked_but_includes_crash_interrupted(tmp_path):
    settings = make_settings(tmp_path)
    qm = QueueManager(settings)
    now = datetime.now(UTC)

    from reel_pipeline.models import StateRecord

    done = StateRecord(
        content_id="done1",
        url="https://youtube.com/1",
        normalized_url="https://youtube.com/1",
        source=QueueSource.QUEUE_FILE,
        status=ItemStatus.DONE,
        added_at=now,
        updated_at=now,
    )
    blocked = StateRecord(
        content_id="blocked1",
        url="https://instagram.com/1",
        normalized_url="https://instagram.com/1",
        source=QueueSource.QUEUE_FILE,
        status=ItemStatus.BLOCKED,
        added_at=now,
        updated_at=now,
    )
    crashed = StateRecord(
        content_id="crashed1",
        url="https://youtube.com/2",
        normalized_url="https://youtube.com/2",
        source=QueueSource.QUEUE_FILE,
        status=ItemStatus.TRANSCRIBING,
        added_at=now,
        updated_at=now,
    )
    qm.save_state({"done1": done, "blocked1": blocked, "crashed1": crashed})

    actionable_ids = {r.content_id for r in qm.get_actionable_items()}
    assert actionable_ids == {"crashed1"}


def test_state_record_new_reliability_fields_have_safe_defaults(tmp_path):
    """Regression test: existing state.json files on disk predate attempt_count/
    next_retry_at/last_completed_stage/skill_error - they must deserialize with
    safe defaults, not raise a validation error.
    """
    settings = make_settings(tmp_path)
    qm = QueueManager(settings)
    qm.state_file.write_text(
        '{"items": {"legacy1": {'
        '"content_id": "legacy1", "url": "https://youtube.com/1", '
        '"normalized_url": "https://youtube.com/1", "source": "queue_file", '
        '"status": "pending", "added_at": "2026-01-01T00:00:00+00:00", '
        '"updated_at": "2026-01-01T00:00:00+00:00"}}}',
        encoding="utf-8",
    )

    state = qm.load_state()

    record = state["legacy1"]
    assert record.attempt_count == 0
    assert record.next_retry_at is None
    assert record.last_completed_stage is None
    assert record.skill_error is None


def test_prune_needs_attention_drops_lines_older_than_retention(tmp_path):
    settings = make_settings(tmp_path)
    qm = QueueManager(settings)
    old_ts = (datetime.now(UTC) - timedelta(days=45)).isoformat()
    recent_ts = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    qm.needs_attention_file.write_text(
        f"{old_ts}\thttps://youtube.com/old\tstale failure\n"
        f"{recent_ts}\thttps://youtube.com/recent\trecent failure\n",
        encoding="utf-8",
    )

    removed = qm.prune_needs_attention(retention_days=30)

    assert removed == 1
    remaining = qm.needs_attention_file.read_text(encoding="utf-8")
    assert "recent failure" in remaining
    assert "stale failure" not in remaining


def test_prune_needs_attention_disabled_when_retention_is_zero(tmp_path):
    settings = make_settings(tmp_path)
    qm = QueueManager(settings)
    old_ts = (datetime.now(UTC) - timedelta(days=999)).isoformat()
    qm.needs_attention_file.write_text(
        f"{old_ts}\thttps://youtube.com/old\tstale failure\n", encoding="utf-8"
    )

    removed = qm.prune_needs_attention(retention_days=0)

    assert removed == 0
    assert "stale failure" in qm.needs_attention_file.read_text(encoding="utf-8")


def test_prune_needs_attention_keeps_malformed_lines(tmp_path):
    settings = make_settings(tmp_path)
    qm = QueueManager(settings)
    qm.needs_attention_file.write_text("not-a-timestamp\tsome garbage line\n", encoding="utf-8")

    removed = qm.prune_needs_attention(retention_days=30)

    assert removed == 0
    assert "some garbage line" in qm.needs_attention_file.read_text(encoding="utf-8")


def test_github_url_registers_as_pending_with_text_content_kind(tmp_path):
    settings = make_settings_with_text_capture(tmp_path)
    qm = QueueManager(settings)
    qm.queue_file.write_text("https://github.com/owner/repo\n", encoding="utf-8")

    registered = qm.sync_queue_file_into_state()

    assert len(registered) == 1
    assert registered[0].status == ItemStatus.PENDING
    assert registered[0].content_kind == "text"


def test_youtube_url_registers_with_media_content_kind(tmp_path):
    settings = make_settings_with_text_capture(tmp_path)
    qm = QueueManager(settings)
    qm.queue_file.write_text("https://www.youtube.com/watch?v=abc123\n", encoding="utf-8")

    registered = qm.sync_queue_file_into_state()

    assert registered[0].content_kind == "media"


def _make_drive_settings(tmp_path) -> Settings:
    return Settings(
        project_root=tmp_path,
        download=DownloadConfig(allowed_domains=["drive.google.com"]),
    )


def test_drive_video_url_registers_with_media_content_kind(tmp_path, monkeypatch):
    _install_fake_yt_dlp(monkeypatch, raises=False)
    settings = _make_drive_settings(tmp_path)
    qm = QueueManager(settings)
    qm.queue_file.write_text("https://drive.google.com/file/d/abc123/view\n", encoding="utf-8")

    registered = qm.sync_queue_file_into_state()

    assert registered[0].content_kind == "media"


def test_drive_document_url_registers_with_text_content_kind(tmp_path, monkeypatch):
    """A shared Drive document (not a video) - the real case that surfaced
    this: a shared .md skill file that yt-dlp's GoogleDrive video extractor
    couldn't handle - registers as text instead of an unfetchable "media"
    item that would exhaust its retries and land in failed_permanent.
    """
    _install_fake_yt_dlp(monkeypatch, raises=True)
    settings = _make_drive_settings(tmp_path)
    qm = QueueManager(settings)
    qm.queue_file.write_text("https://drive.google.com/file/d/abc123/view\n", encoding="utf-8")

    registered = qm.sync_queue_file_into_state()

    assert registered[0].status == ItemStatus.PENDING
    assert registered[0].content_kind == "text"


def test_unenumerated_domain_registers_as_text_by_default(tmp_path):
    """2026-08-10 catch-all policy: an arbitrary knowledge-source domain is
    text-capture by default, not rejected, as long as it isn't explicitly
    blocked - see CLAUDE.md's 2026-08-10 entry.
    """
    settings = make_settings_with_text_capture(tmp_path)
    qm = QueueManager(settings)
    qm.queue_file.write_text("https://airtable.com/base/abc\n", encoding="utf-8")

    registered = qm.sync_queue_file_into_state()

    assert registered[0].status == ItemStatus.PENDING
    assert registered[0].content_kind == "text"


def test_blocked_text_capture_domain_still_rejected(tmp_path):
    settings = make_settings_with_text_capture(tmp_path)
    qm = QueueManager(settings)
    qm.queue_file.write_text("https://evil.example.com/base/abc\n", encoding="utf-8")

    registered = qm.sync_queue_file_into_state()

    assert registered[0].status == ItemStatus.BLOCKED


def _record(cid: str, **overrides):
    from reel_pipeline.models import StateRecord

    now = datetime.now(UTC)
    fields = {
        "content_id": cid,
        "url": f"https://youtube.com/{cid}",
        "normalized_url": f"https://youtube.com/{cid}",
        "source": QueueSource.QUEUE_FILE,
        "status": ItemStatus.PENDING,
        "added_at": now,
        "updated_at": now,
    }
    fields.update(overrides)
    return StateRecord(**fields)


def test_save_state_output_matches_the_plain_full_dump_byte_for_byte(tmp_path):
    """save_state() now assembles the file from per-record cached JSON instead
    of one json.dumps() over everything, so pin the format: it must stay
    byte-identical to the straightforward full dump, both empty and populated.
    """
    import json

    qm = QueueManager(make_settings(tmp_path))

    qm.save_state({})
    assert qm.state_file.read_text(encoding="utf-8") == json.dumps({"items": {}}, indent=2)

    state = {"b1": _record("b1"), "a1": _record("a1", error="boom", attempt_count=2)}
    qm.save_state(state)
    expected = json.dumps(
        {"items": {cid: json.loads(r.model_dump_json()) for cid, r in state.items()}},
        indent=2,
        sort_keys=True,
    )
    assert qm.state_file.read_text(encoding="utf-8") == expected


def test_updated_record_is_reserialized_not_served_from_the_cache(tmp_path):
    """The serialization cache is only safe if every in-place mutation path
    invalidates its record - otherwise a mutated record silently persists as
    its stale text.
    """
    qm = QueueManager(make_settings(tmp_path))
    record = _record("x1")
    qm.save_state({"x1": record})

    record.status = ItemStatus.DONE
    record.note_path = "/vault/x1.md"
    qm.update_record(record)

    reloaded = QueueManager(make_settings(tmp_path)).load_state()["x1"]
    assert reloaded.status == ItemStatus.DONE
    assert reloaded.note_path == "/vault/x1.md"


def test_load_state_picks_up_another_writers_changes(tmp_path):
    """The parse cache must never hide a write from another process (a webhook
    add_url(), a concurrent CLI run) - it's keyed on the file's own mtime/size.
    """
    settings = make_settings(tmp_path)
    qm = QueueManager(settings)
    qm.save_state({"x1": _record("x1")})
    assert set(qm.load_state()) == {"x1"}

    other = QueueManager(settings)
    other_state = other.load_state()
    other_state["x2"] = _record("x2")
    other.save_state(other_state)

    assert set(qm.load_state()) == {"x1", "x2"}


def test_mutate_state_in_place_changes_are_persisted(tmp_path):
    qm = QueueManager(make_settings(tmp_path))
    qm.save_state({"x1": _record("x1", status=ItemStatus.DONE)})

    def mutate(state):
        state["x1"].note_path = "/vault/renamed.md"

    qm.mutate_state(mutate)

    assert QueueManager(make_settings(tmp_path)).load_state()["x1"].note_path == "/vault/renamed.md"


def test_add_url_waits_for_a_concurrently_held_state_lock_instead_of_racing(tmp_path):
    """Regression test: add_url() used to do an unlocked load-modify-save, so a
    webhook arriving while another process held the state.json lock could read a
    stale snapshot and clobber that process's write. Now it must wait for the
    lock (briefly) instead of proceeding unguarded.
    """
    import threading
    import time

    from filelock import FileLock

    settings = make_settings(tmp_path)
    qm = QueueManager(settings)
    qm.queue_file.write_text("https://www.youtube.com/watch?v=held1\n", encoding="utf-8")
    qm.sync_queue_file_into_state()  # ensure state.json exists on disk

    lock_path = qm.state_file.with_suffix(".lock")
    held = threading.Event()
    release = threading.Event()

    def hold_lock():
        with FileLock(str(lock_path), timeout=5):
            held.set()
            release.wait(timeout=5)

    holder = threading.Thread(target=hold_lock)
    holder.start()
    held.wait(timeout=5)

    start = time.monotonic()
    release_soon = threading.Timer(0.3, release.set)
    release_soon.start()
    qm.add_url("https://www.youtube.com/watch?v=new1", source=QueueSource.WEBHOOK)
    elapsed = time.monotonic() - start

    holder.join(timeout=5)
    assert elapsed >= 0.25  # actually waited for the externally-held lock
    assert len(qm.load_state()) == 2


def test_plain_link_after_mcp_token_link_is_a_duplicate(tmp_path):
    settings = Settings(project_root=tmp_path)
    qm = QueueManager(settings)
    first = qm.add_url("https://github.com/x/y?mcp_token=abc.def", source=QueueSource.WEBHOOK)
    again = qm.add_url("https://github.com/x/y", source=QueueSource.COMMENT_GATE)
    assert again.content_id == first.content_id
    assert len(qm.load_state()) == 1


def test_url_saved_with_an_old_ad_param_still_catches_a_resubmission(tmp_path):
    """Items saved before utm_adname etc. were stripped keep them in normalized_url and
    their old content_id, so only re-normalizing the stored URL finds the match."""
    settings = Settings(project_root=tmp_path)
    qm = QueueManager(settings)
    first = qm.add_url("https://consultantgigs.org/onboarding", source=QueueSource.WEBHOOK)
    state = qm.load_state()
    saved = state.pop(first.content_id).model_copy(
        update={
            "content_id": "old_id",
            "normalized_url": "https://consultantgigs.org/onboarding?utm_adname=INT-481",
        }
    )
    qm.save_state({"old_id": saved})

    again = qm.add_url(
        "https://consultantgigs.org/onboarding?utm_adset=b", source=QueueSource.COMMENT_GATE
    )

    assert again.content_id == "old_id"
    assert list(qm.load_state()) == ["old_id"]


def test_google_doc_view_variants_are_one_item(tmp_path):
    settings = Settings(project_root=tmp_path)
    qm = QueueManager(settings)
    doc = "https://docs.google.com/document/d/1Gyao"
    first = qm.add_url(f"{doc}/mobilebasic", source=QueueSource.WEBHOOK)
    for variant in (f"{doc}/edit?usp=sharing", "https://docs.google.com/document/u/0/d/1Gyao/"):
        assert qm.add_url(variant, source=QueueSource.COMMENT_GATE).content_id == first.content_id
    other = qm.add_url("https://docs.google.com/document/d/2Other/edit", source=QueueSource.WEBHOOK)
    assert other.content_id != first.content_id
    assert len(qm.load_state()) == 2


def test_github_owner_and_repo_case_variants_are_one_item(tmp_path):
    """GitHub owner/repo names are case-insensitive: d4vinci/Scrapling and D4Vinci/Scrapling
    are one repo (live state, 2026-11-28). Paths below the repo stay case-sensitive."""
    settings = Settings(project_root=tmp_path)
    qm = QueueManager(settings)
    first = qm.add_url("https://github.com/d4vinci/Scrapling", source=QueueSource.WEBHOOK)
    again = qm.add_url("https://github.com/D4Vinci/scrapling/", source=QueueSource.COMMENT_GATE)
    assert again.content_id == first.content_id
    file_a = qm.add_url("https://github.com/x/y/blob/main/README.md", source=QueueSource.WEBHOOK)
    file_b = qm.add_url("https://github.com/x/y/blob/main/readme.md", source=QueueSource.WEBHOOK)
    assert file_a.content_id != file_b.content_id
    assert len(qm.load_state()) == 3


def test_youtube_url_variants_of_one_video_are_one_item(tmp_path):
    """m.youtube.com/watch?ra=m&v=ID and youtube.com/watch?v=ID became two notes (2026-12-03)."""
    settings = Settings(project_root=tmp_path)
    qm = QueueManager(settings)
    first = qm.add_url("https://m.youtube.com/watch?ra=m&v=dQw4w9WgXcQ", source=QueueSource.WEBHOOK)
    for variant in (
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://www.youtube.com/watch?app=desktop&v=dQw4w9WgXcQ&t=42s&list=PLx",
        "https://youtu.be/dQw4w9WgXcQ?t=42",
        "https://youtube.com/shorts/dQw4w9WgXcQ",
        "https://www.youtube.com/live/dQw4w9WgXcQ?feature=share",
        "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ",
        "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
    ):
        assert qm.add_url(variant, source=QueueSource.COMMENT_GATE).content_id == first.content_id
    # Ids are case-sensitive, and non-video pages keep their own identity.
    for other in (
        "https://youtube.com/watch?v=DQw4w9WgXcQ",
        "https://youtube.com/playlist?list=PLx",
        "https://youtube.com/playlist?list=PLy",
        "https://youtube.com/embed/videoseries?list=PLx",
        "https://youtube.com/embed/videoseries?list=PLy",
    ):
        assert qm.add_url(other, source=QueueSource.WEBHOOK).content_id != first.content_id
    assert len(qm.load_state()) == 6


def test_drive_folder_view_variants_are_one_item(tmp_path):
    settings = Settings(project_root=tmp_path)
    qm = QueueManager(settings)
    first = qm.add_url(
        "https://drive.google.com/drive/folders/1z3s_abc", source=QueueSource.WEBHOOK
    )
    for variant in (
        "https://drive.google.com/drive/mobile/folders/1z3s_abc?usp=sharing",
        "https://drive.google.com/drive/u/0/folders/1z3s_abc",
        "https://drive.google.com/folderview?id=1z3s_abc&usp=sharing",
    ):
        assert qm.add_url(variant, source=QueueSource.COMMENT_GATE).content_id == first.content_id
    other = qm.add_url(
        "https://drive.google.com/drive/folders/2Other_x", source=QueueSource.WEBHOOK
    )
    assert other.content_id != first.content_id
    assert len(qm.load_state()) == 2


def test_drive_file_view_variants_are_one_item_but_not_a_folder_with_that_id(tmp_path):
    settings = Settings(project_root=tmp_path)
    qm = QueueManager(settings)
    first = qm.add_url(
        "https://drive.google.com/file/d/1abc_x/view?usp=sharing", source=QueueSource.WEBHOOK
    )
    for variant in (
        "https://drive.google.com/open?id=1abc_x",
        "https://drive.google.com/uc?export=download&id=1abc_x",
        "https://drive.google.com/file/d/1abc_x/edit",
    ):
        assert qm.add_url(variant, source=QueueSource.COMMENT_GATE).content_id == first.content_id
    folder = qm.add_url("https://drive.google.com/drive/folders/1abc_x", source=QueueSource.WEBHOOK)
    assert folder.content_id != first.content_id


def test_link_inside_shared_text_is_extracted(tmp_path):
    settings = Settings(project_root=tmp_path)
    qm = QueueManager(settings)
    record = qm.add_url(
        "Check this out: https://github.com/x/y. So good!", source=QueueSource.WEBHOOK
    )
    assert record.url == "https://github.com/x/y"
    assert record.status != ItemStatus.BLOCKED
    plain = qm.add_url("Image", source=QueueSource.WEBHOOK)
    assert plain.status == ItemStatus.BLOCKED


def test_image_share_is_staged_as_downloaded_and_dedups_on_bytes(tmp_path):
    from reel_pipeline.models import ItemStage

    qm = QueueManager(Settings(project_root=tmp_path))
    record = qm.add_share(
        QueueSource.WEBHOOK, text="flyer caption", image=b"\x89PNGfake", image_suffix=".png"
    )

    assert record.status == ItemStatus.PENDING
    assert record.last_completed_stage == ItemStage.DOWNLOADED
    assert record.url == f"share:image/{record.content_id}"
    tmp = qm.settings.tmp_dir / record.content_id
    assert (tmp / "share.png").read_bytes() == b"\x89PNGfake"
    assert (tmp / "caption.txt").read_text(encoding="utf-8") == "flyer caption"
    again = qm.add_share(
        QueueSource.WEBHOOK, text="flyer caption", image=b"\x89PNGfake", image_suffix=".png"
    )
    assert again.content_id == record.content_id


def test_text_share_is_staged_as_transcribed(tmp_path):
    from reel_pipeline.models import ItemStage, TranscriptResult

    qm = QueueManager(Settings(project_root=tmp_path))
    record = qm.add_share(QueueSource.WEBHOOK, text="  Farmers market Saturday 9am at the park  ")

    assert record.last_completed_stage == ItemStage.TRANSCRIBED
    saved = TranscriptResult.model_validate_json(
        (qm.settings.tmp_dir / record.content_id / "transcript.json").read_text(encoding="utf-8")
    )
    assert saved.text == "Farmers market Saturday 9am at the park"


def _urls(manager: QueueManager) -> list[str]:
    return [record.url for record in manager.load_state().values()]


def _manager(tmp_path) -> QueueManager:
    return QueueManager(
        Settings(project_root=tmp_path, download=DownloadConfig(allowed_domains=["youtube.com"]))
    )


@pytest.mark.parametrize(
    ("pasted", "expected"),
    [
        ("example.com/some/page", "https://example.com/some/page"),
        ("www.example.com", "https://www.example.com"),
        ("<https://example.com/a>", "https://example.com/a"),
        ("[A title](https://example.com/a)", "https://example.com/a"),
        ("[Wiki](https://example.com/Foo_(bar))", "https://example.com/Foo_(bar)"),
        ("see https://example.com/Foo_(bar).", "https://example.com/Foo_(bar)"),
        ("(see https://example.com/a).", "https://example.com/a"),
        ("Check this https://example.com/a out", "https://example.com/a"),
        ("https://example.com/a", "https://example.com/a"),
    ],
)
def test_pasted_forms_register_the_link(tmp_path, pasted, expected):
    record = _manager(tmp_path).add_url(pasted, QueueSource.WEBHOOK)

    assert record.url == expected
    assert record.status is ItemStatus.PENDING


def test_a_sentence_with_no_link_is_not_read_as_a_domain(tmp_path):
    record = _manager(tmp_path).add_url("remember to call the vet.", QueueSource.WEBHOOK)

    assert record.status is ItemStatus.BLOCKED


def test_redirect_wrappers_register_their_target(tmp_path):
    record = _manager(tmp_path).add_url(
        "https://l.instagram.com/?u=https%3A%2F%2Fexample.com%2Fa&e=x", QueueSource.WEBHOOK
    )

    assert record.url == "https://example.com/a"


def test_a_wrapped_blocked_target_is_still_blocked(tmp_path):
    manager = QueueManager(
        Settings(
            project_root=tmp_path,
            download=DownloadConfig(
                allowed_domains=["youtube.com"], blocked_domains=["bad.example"]
            ),
        )
    )

    record = manager.add_url(
        "https://l.facebook.com/l.php?u=https%3A%2F%2Fbad.example%2Fa", QueueSource.WEBHOOK
    )

    assert record.status is ItemStatus.BLOCKED


def test_a_wrapped_private_target_is_still_refused(tmp_path):
    record = _manager(tmp_path).add_url(
        "https://l.facebook.com/l.php?u=http%3A%2F%2F127.0.0.1%3A8000%2Fadmin", QueueSource.WEBHOOK
    )

    assert record.status is ItemStatus.BLOCKED


def test_add_url_registers_every_link_and_returns_the_first(tmp_path):
    manager = _manager(tmp_path)

    record = manager.add_url(
        "two good ones: https://example.com/a and https://example.com/b, plus [c](https://example.com/c)",
        QueueSource.WEBHOOK,
    )

    assert record.url == "https://example.com/a"
    assert _urls(manager) == [
        "https://example.com/a",
        "https://example.com/b",
        "https://example.com/c",
    ]


def test_bare_links_in_a_mixed_paste_are_kept_in_order(tmp_path):
    manager = _manager(tmp_path)

    manager.add_url(
        "first https://example.com/a then example.org/b, and www.example.net too",
        QueueSource.WEBHOOK,
    )

    assert _urls(manager) == [
        "https://example.com/a",
        "https://example.org/b",
        "https://www.example.net",
    ]


@pytest.mark.parametrize(
    "words",
    [
        "built with Node.js/TypeScript and e.g. Vue.js",
        "write to me@example.com/inbox please",
        "open docs/runbook.md and src/app/main.py today",
        "version 1.5/2 of it, etc.",
    ],
)
def test_words_that_only_look_like_domains_are_not_links(tmp_path, words):
    manager = _manager(tmp_path)

    manager.add_url(f"{words} https://example.com/a", QueueSource.WEBHOOK)

    assert _urls(manager) == ["https://example.com/a"]


def test_add_url_counts_a_repeated_link_once(tmp_path):
    manager = _manager(tmp_path)

    manager.add_url("https://example.com/a https://example.com/a", QueueSource.WEBHOOK)

    assert _urls(manager) == ["https://example.com/a"]


def test_queue_file_line_with_several_links_registers_them_all(tmp_path):
    manager = _manager(tmp_path)
    manager.queue_file.write_text(
        "https://example.com/a https://example.com/b\nexample.com/c\n", encoding="utf-8"
    )

    new = manager.sync_queue_file_into_state()

    assert [record.url for record in new] == [
        "https://example.com/a",
        "https://example.com/b",
        "https://example.com/c",
    ]
    assert manager.queue_file.read_text(encoding="utf-8") == ""


def test_a_url_carrying_another_url_stays_one_link(tmp_path):
    manager = _manager(tmp_path)

    manager.add_url("https://example.com/share?to=https://other.example/x", QueueSource.WEBHOOK)

    assert _urls(manager) == ["https://example.com/share?to=https://other.example/x"]


def test_two_tabs_of_one_sheet_are_two_items(tmp_path):
    settings = Settings(project_root=tmp_path)
    qm = QueueManager(settings)
    sheet = "https://docs.google.com/spreadsheets/d/1Sheet/edit"
    first = qm.add_url(f"{sheet}?gid=77", source=QueueSource.WEBHOOK)
    assert qm.add_url(f"{sheet}?gid=77&usp=sharing", source=QueueSource.WEBHOOK).content_id == (
        first.content_id
    )
    assert qm.add_url(f"{sheet}#gid=77", source=QueueSource.WEBHOOK).content_id == first.content_id
    second_tab = qm.add_url(f"{sheet}#gid=88", source=QueueSource.WEBHOOK)
    assert second_tab.content_id != first.content_id
    assert len(qm.load_state()) == 2


def test_a_sheets_first_tab_is_the_sheet_itself(tmp_path):
    settings = Settings(project_root=tmp_path)
    qm = QueueManager(settings)
    sheet = "https://docs.google.com/spreadsheets/d/1Sheet/edit"
    first = qm.add_url(sheet, source=QueueSource.WEBHOOK)
    for variant in (f"{sheet}?gid=0", f"{sheet}#gid=0", f"{sheet}?usp=sharing"):
        assert qm.add_url(variant, source=QueueSource.WEBHOOK).content_id == first.content_id
    assert len(qm.load_state()) == 1


def test_empty_paste_is_refused_without_a_state_record(tmp_path):
    """An empty webhook paste was stored as a BLOCKED record under content_id "" on
    2026-11-03 and sat in the backlog. It is refused, but nothing is persisted."""
    settings = Settings(project_root=tmp_path)
    qm = QueueManager(settings)

    for paste in ("", "   "):
        record = qm.add_url(paste, source=QueueSource.WEBHOOK)
        assert record.status == ItemStatus.BLOCKED

    assert qm.load_state() == {}


def test_a_pasted_numbered_list_without_line_breaks_keeps_each_link_whole(tmp_path):
    manager = QueueManager(Settings(project_root=tmp_path))

    manager.add_url(
        "Apply: 1. https://a.example/jobs/72. https://b.example/call3. c.example/x",
        QueueSource.WEBHOOK,
    )

    urls = {r.url for r in manager.load_state().values()}
    assert urls == {"https://a.example/jobs/7", "https://b.example/call", "https://c.example/x"}


def test_a_link_ending_in_the_next_number_and_a_full_stop_stays_whole():
    from reel_pipeline.queue_manager import split_glued_list

    text = "1. https://a.example/v2. Read the guide.\n2. https://b.example/next"
    assert "https://a.example/v2." in split_glued_list(text).split()

    text = "1. https://a.example/jobs/72. Current openings 2. https://b.example"

    assert split_glued_list(text).split() == [
        "https://a.example/jobs/72.",
        "Current",
        "openings",
        "https://b.example",
    ]


def test_a_sentence_with_a_numbered_step_does_not_cut_its_link():
    from reel_pipeline.queue_manager import split_glued_list

    text = "Step 1. Go to https://a.example/v2. Then sign up."
    assert split_glued_list(text) == text
    for whole in (
        "Old: https://a.example/v1. https://docs.example says:\n1. Back up.\n2. Upgrade.",
        "Guide: https://a.example/v1. Also:\n1. https://c.example\n2. https://b.example",
        "See https://a.example/v1. Read the guide.\n2. https://b.example/next",
        "1. https://a.example/v2. https://docs.example explains it.\n2. https://b.example/next",
    ):
        assert "https://a.example/v" not in split_glued_list(whole).split()
    for intact in (
        "Step 1. Download https://a.example/v2. Node.js is required.",
        "Attachments:\n1. budget.xlsx\n2. slides.pptx",
    ):
        assert split_glued_list(intact) == intact
    across = "1. https://a.example/42\n2. https://a.example/123.\n\nhttps://b.example says how."
    assert "https://a.example/123." in split_glued_list(across).split()
    assert "https://" not in split_glued_list("Attached: 1. budget.xlsx 2. slides.pptx")
    assert "https://Node.js" not in split_glued_list("1. Node.js 2. https://b.example/x")
