from __future__ import annotations

import threading
import time
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from reel_pipeline import webhook_server
from reel_pipeline.config import Settings
from reel_pipeline.models import ItemStatus, QueueSource, StateRecord
from reel_pipeline.queue_manager import QueueManager
from reel_pipeline.webhook_server import create_app


def make_settings(tmp_path) -> Settings:
    return Settings(project_root=tmp_path, webhook_secret="test-secret-123")


def test_healthz_returns_ok_with_empty_queue_stats(tmp_path):
    client = TestClient(create_app(make_settings(tmp_path)))

    response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "code_version": "unknown",  # tmp_path has no .git
        "queue_depth": 0,
        "failed_count": 0,
        "last_success_at": None,
    }


def test_healthz_reports_the_git_head_the_process_started_with(tmp_path):
    """A long-lived server keeps serving the code it imported at startup, so
    /healthz must pin the SHA from app creation - not re-read it per request,
    which would hide exactly the staleness this field exists to expose."""
    git_dir = tmp_path / ".git"
    (git_dir / "refs" / "heads").mkdir(parents=True)
    (git_dir / "HEAD").write_text("ref: refs/heads/master\n", encoding="utf-8")
    (git_dir / "refs" / "heads" / "master").write_text(
        "4b28ef6" + "a" * 33 + "\n", encoding="utf-8"
    )

    client = TestClient(create_app(make_settings(tmp_path)))
    assert client.get("/healthz").json()["code_version"] == "4b28ef6aaaaa"

    (git_dir / "refs" / "heads" / "master").write_text(
        "deadbeef" + "c" * 32 + "\n", encoding="utf-8"
    )
    assert client.get("/healthz").json()["code_version"] == "4b28ef6aaaaa"


def test_healthz_reads_a_packed_ref_when_the_loose_ref_is_gone(tmp_path):
    """git gc moves refs into .git/packed-refs and deletes the loose file."""
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "HEAD").write_text("ref: refs/heads/master\n", encoding="utf-8")
    (git_dir / "packed-refs").write_text(
        "# pack-refs with: peeled fully-peeled sorted\n"
        + "1" * 40
        + " refs/heads/other\n"
        + "abcdef1"
        + "b" * 33
        + " refs/heads/master\n"
        + "^"
        + "2" * 40
        + "\n",
        encoding="utf-8",
    )

    client = TestClient(create_app(make_settings(tmp_path)))

    assert client.get("/healthz").json()["code_version"] == "abcdef1bbbbb"


def test_healthz_reports_unknown_when_the_ref_is_nowhere(tmp_path):
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "HEAD").write_text("ref: refs/heads/master\n", encoding="utf-8")
    (git_dir / "packed-refs").write_text("1" * 40 + " refs/heads/other\n", encoding="utf-8")

    client = TestClient(create_app(make_settings(tmp_path)))

    assert client.get("/healthz").json()["code_version"] == "unknown"


def test_healthz_reports_queue_depth_failed_count_and_last_success(tmp_path):
    settings = make_settings(tmp_path)
    qm = QueueManager(settings)
    now = datetime.now(UTC)
    qm.save_state(
        {
            "done1": StateRecord(
                content_id="done1",
                url="https://youtube.com/1",
                normalized_url="https://youtube.com/1",
                source=QueueSource.QUEUE_FILE,
                status=ItemStatus.DONE,
                added_at=now,
                updated_at=now,
            ),
            "failed1": StateRecord(
                content_id="failed1",
                url="https://youtube.com/2",
                normalized_url="https://youtube.com/2",
                source=QueueSource.QUEUE_FILE,
                status=ItemStatus.FAILED,
                added_at=now,
                updated_at=now,
            ),
            "pending1": StateRecord(
                content_id="pending1",
                url="https://youtube.com/3",
                normalized_url="https://youtube.com/3",
                source=QueueSource.QUEUE_FILE,
                status=ItemStatus.PENDING,
                added_at=now,
                updated_at=now,
            ),
        }
    )
    client = TestClient(create_app(settings))

    response = client.get("/healthz")

    body = response.json()
    assert body["queue_depth"] == 2  # failed1 + pending1, not done1
    assert body["failed_count"] == 1
    assert body["last_success_at"] == now.isoformat()


def test_healthz_counts_failed_permanent_as_failed_and_excludes_it_from_queue_depth(tmp_path):
    """Regression test for Important #2: FAILED_PERMANENT items must be counted
    in failed_count (they are a failure, just one the pipeline stopped retrying)
    and must NOT inflate queue_depth (they're terminal, like DONE/BLOCKED, and
    will never drain since get_actionable_items() filters them out forever).
    """
    settings = make_settings(tmp_path)
    qm = QueueManager(settings)
    now = datetime.now(UTC)
    qm.save_state(
        {
            "permfail1": StateRecord(
                content_id="permfail1",
                url="https://youtube.com/4",
                normalized_url="https://youtube.com/4",
                source=QueueSource.QUEUE_FILE,
                status=ItemStatus.FAILED_PERMANENT,
                added_at=now,
                updated_at=now,
            ),
            "pending1": StateRecord(
                content_id="pending1",
                url="https://youtube.com/3",
                normalized_url="https://youtube.com/3",
                source=QueueSource.QUEUE_FILE,
                status=ItemStatus.PENDING,
                added_at=now,
                updated_at=now,
            ),
        }
    )
    client = TestClient(create_app(settings))

    response = client.get("/healthz")

    body = response.json()
    assert body["failed_count"] == 1  # permfail1
    assert body["queue_depth"] == 1  # pending1 only - permfail1 is terminal


def test_index_serves_form_page_without_embedding_secret(tmp_path):
    client = TestClient(create_app(make_settings(tmp_path)))

    response = client.get("/")

    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "Send a link, text or screenshot" in response.text
    assert "test-secret-123" not in response.text


def test_index_raises_clear_error_when_secret_unset(tmp_path):
    settings = Settings(project_root=tmp_path)
    client = TestClient(create_app(settings), raise_server_exceptions=False)

    response = client.get("/")

    assert response.status_code == 500


def test_webhook_rejects_missing_secret(tmp_path):
    settings = Settings(
        project_root=tmp_path,
        webhook_secret="test-secret-123",
    )
    client = TestClient(create_app(settings))

    response = client.post("/webhook", json={"url": "https://www.youtube.com/watch?v=abc"})

    assert response.status_code == 401


def test_concurrent_background_triggers_never_run_worker_concurrently(tmp_path, monkeypatch):
    # Reproduces (as a regression test) a real bug: two webhook POSTs for the same
    # item arriving close together used to each spawn their own run_once(), and both
    # would pick up and fully reprocess the same not-yet-DONE record - duplicate
    # downloads/LLM calls, and (since enrichment titles aren't deterministic) two
    # differently-named notes/skills for the same content_id.
    settings = make_settings(tmp_path)
    lock = threading.Lock()
    active = 0
    max_concurrent = 0
    run_count = 0

    class FakeSummary:
        processed = 0
        done = 0
        failed = 0

    class FakeWorker:
        def run_once(self):
            nonlocal active, max_concurrent, run_count
            with lock:
                active += 1
                max_concurrent = max(max_concurrent, active)
            time.sleep(0.05)
            with lock:
                active -= 1
                run_count += 1
            return FakeSummary()

    monkeypatch.setattr(webhook_server, "build_worker", lambda settings: FakeWorker())
    monkeypatch.setattr(webhook_server, "_run_post_ingest_in_background", lambda settings: None)

    t1 = threading.Thread(target=webhook_server._run_worker_in_background, args=(settings,))
    t1.start()
    time.sleep(0.01)  # ensure t1 has acquired the lock before t2 starts
    t2 = threading.Thread(target=webhook_server._run_worker_in_background, args=(settings,))
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert max_concurrent == 1  # never ran two run_once() calls at the same time
    assert run_count == 2  # but t2's trigger still caused a drain pass, not silently lost


def test_rerun_requested_during_failed_pass_still_runs(tmp_path, monkeypatch):
    """A link POSTed while a pass is failing must still get its drain pass."""
    settings = make_settings(tmp_path)
    calls = []

    class FakeSummary:
        processed = done = failed = 0

    class FakeWorker:
        def run_once(self):
            calls.append(1)
            if len(calls) == 1:
                webhook_server._rerun_requested.set()  # a POST arrives mid-pass
                raise RuntimeError("boom")
            return FakeSummary()

    monkeypatch.setattr(webhook_server, "build_worker", lambda settings: FakeWorker())
    monkeypatch.setattr(webhook_server, "_run_post_ingest_in_background", lambda settings: None)
    webhook_server._run_worker_in_background(settings)
    assert len(calls) == 2


def test_post_ingest_runs_review_then_organize_and_survives_failure(tmp_path, monkeypatch):
    """After ingest the review stage then vault organize run (not only at 02:15); a
    failing step must not stop the next one or raise out of the background task."""
    settings = make_settings(tmp_path)
    calls = []

    class Proc:
        returncode = 0
        stdout = "ok"
        stderr = ""

    def fake_run(argv, **kw):
        calls.append(argv[1:])
        if "scripts/review_new_reels.py" in argv:
            raise OSError("boom")
        return Proc()

    monkeypatch.setattr(webhook_server.subprocess, "run", fake_run)
    webhook_server._run_post_ingest_in_background(settings)

    assert calls[0][0] == "scripts/review_new_reels.py" and "--apply" in calls[0]
    assert calls[1] == ["-m", "reel_pipeline.cli", "organize-vault"]


def test_webhook_rejects_resubmission_of_a_failed_permanent_url(tmp_path, monkeypatch):
    """Regression test for Important #3: re-submitting a URL that's already
    FAILED_PERMANENT must report accepted=False (not falsely claim success) and
    must NOT schedule a background run_once() (get_actionable_items() filters
    failed_permanent out, so it would be a guaranteed no-op).
    """
    settings = make_settings(tmp_path)
    url = "https://www.youtube.com/watch?v=permfailweb1"
    qm = QueueManager(settings)
    record = qm.add_url(url, source=QueueSource.QUEUE_FILE)
    record.status = ItemStatus.FAILED_PERMANENT
    record.error = "simulated permanent failure"
    qm.update_record(record)

    scheduled = []
    monkeypatch.setattr(
        webhook_server, "_run_worker_in_background", lambda settings: scheduled.append(True)
    )

    client = TestClient(create_app(settings))
    response = client.post(
        "/webhook",
        json={"url": url},
        headers={"X-Webhook-Secret": "test-secret-123"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["accepted"] is False
    assert body["status"] == "failed_permanent"
    assert scheduled == []  # no background run_once() scheduled for a dead end


def test_webhook_resubmission_of_a_failed_item_still_in_backoff_does_not_schedule_a_run(
    tmp_path, monkeypatch
):
    """A FAILED item whose next_retry_at hasn't elapsed yet is filtered out by
    get_actionable_items(), so scheduling a background run_once() for it is a
    guaranteed no-op. The resubmission is still accepted (the item isn't
    dead, unlike failed_permanent) but no wasted background task should run.
    """
    from datetime import timedelta

    settings = make_settings(tmp_path)
    url = "https://www.youtube.com/watch?v=backoffweb1"
    qm = QueueManager(settings)
    record = qm.add_url(url, source=QueueSource.QUEUE_FILE)
    record.status = ItemStatus.FAILED
    record.error = "transient failure"
    record.attempt_count = 1
    record.next_retry_at = datetime.now(UTC) + timedelta(minutes=30)
    qm.update_record(record)

    scheduled = []
    monkeypatch.setattr(
        webhook_server, "_run_worker_in_background", lambda settings: scheduled.append(True)
    )

    client = TestClient(create_app(settings))
    response = client.post(
        "/webhook",
        json={"url": url},
        headers={"X-Webhook-Secret": "test-secret-123"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["accepted"] is True
    assert body["status"] == "failed"
    assert "backoff" in (body["reason"] or "").lower()
    assert scheduled == []  # no-op background run avoided


def test_webhook_resubmission_of_a_failed_item_past_backoff_schedules_a_run(tmp_path, monkeypatch):
    """Once next_retry_at has elapsed, get_actionable_items() would pick the
    item up anyway - a resubmission arriving after that point should still
    schedule a background run_once() rather than making the caller wait for
    the next unrelated trigger.
    """
    from datetime import timedelta

    settings = make_settings(tmp_path)
    url = "https://www.youtube.com/watch?v=backoffweb2"
    qm = QueueManager(settings)
    record = qm.add_url(url, source=QueueSource.QUEUE_FILE)
    record.status = ItemStatus.FAILED
    record.error = "transient failure"
    record.attempt_count = 1
    record.next_retry_at = datetime.now(UTC) - timedelta(minutes=1)
    qm.update_record(record)

    scheduled = []
    monkeypatch.setattr(
        webhook_server, "_run_worker_in_background", lambda settings: scheduled.append(True)
    )

    client = TestClient(create_app(settings))
    response = client.post(
        "/webhook",
        json={"url": url},
        headers={"X-Webhook-Secret": "test-secret-123"},
    )

    assert response.status_code == 200
    assert response.json()["accepted"] is True
    assert scheduled == [True]


def _post(client, body):
    return client.post("/webhook", json=body, headers={"X-Webhook-Secret": "test-secret-123"})


def test_webhook_routes_image_text_and_link_shares(tmp_path, monkeypatch):
    import base64

    monkeypatch.setattr(webhook_server, "_run_worker_in_background", lambda settings: None)
    client = TestClient(create_app(make_settings(tmp_path)))

    png = base64.b64encode(b"\x89PNG\r\n\x1a\nrest").decode()
    image = _post(client, {"image_base64": png, "text": "event flyer"}).json()
    assert image["accepted"] is True
    text = _post(client, {"url": "Concert at the pier, Friday 8pm, tickets $20"}).json()
    assert text["accepted"] is True

    items = QueueManager(make_settings(tmp_path)).load_state()
    assert items[image["content_id"]].url.startswith("share:image/")
    assert items[text["content_id"]].url.startswith("share:text/")


def test_webhook_rejects_non_image_bytes_and_bare_share_word(tmp_path, monkeypatch):
    import base64

    monkeypatch.setattr(webhook_server, "_run_worker_in_background", lambda settings: None)
    client = TestClient(create_app(make_settings(tmp_path)))

    heic = _post(client, {"image_base64": base64.b64encode(b"\x00\x00\x00\x18ftypheic").decode()})
    assert heic.json()["accepted"] is False
    assert "HEIC" in heic.json()["reason"]
    assert _post(client, {"image_base64": "not base64!!"}).json()["accepted"] is False
    assert _post(client, {"url": "Image"}).json()["accepted"] is False


def test_webhook_link_sent_in_text_field_is_queued(tmp_path, monkeypatch):
    monkeypatch.setattr(webhook_server, "_run_worker_in_background", lambda settings: None)
    client = TestClient(create_app(make_settings(tmp_path)))

    body = _post(client, {"text": "watch https://www.youtube.com/watch?v=abc123"}).json()

    assert body["accepted"] is True
    record = QueueManager(make_settings(tmp_path)).load_state()[body["content_id"]]
    assert record.url == "https://www.youtube.com/watch?v=abc123"


def test_local_model_is_kept_for_the_batch_then_released(tmp_path, monkeypatch):
    """The Whisper model survives every pass of a drain, then its memory is given back."""
    from reel_pipeline.transcriber import _MODEL_CACHE

    settings = make_settings(tmp_path)
    seen = []

    class FakeSummary:
        processed = done = failed = 0

    class FakeWorker:
        def run_once(self):
            seen.append(len(_MODEL_CACHE))
            _MODEL_CACHE[("small", "cpu", "int8")] = object()
            if len(seen) == 1:
                webhook_server._rerun_requested.set()
            return FakeSummary()

    monkeypatch.setattr(webhook_server, "build_worker", lambda settings: FakeWorker())
    monkeypatch.setattr(webhook_server, "_run_post_ingest_in_background", lambda settings: None)
    webhook_server._run_worker_in_background(settings)

    assert seen == [0, 1]  # second pass reused the loaded model
    assert _MODEL_CACHE == {}


@pytest.mark.parametrize("fails", [False, True])
def test_link_arriving_during_model_release_still_runs(tmp_path, monkeypatch, fails):
    """A POST that lands mid-release gets its pass, even when the release itself fails."""
    settings = make_settings(tmp_path)
    passes, releases, post = [], [], []

    class FakeSummary:
        processed = done = failed = 0

    class FakeWorker:
        def run_once(self):
            passes.append(1)
            return FakeSummary()

    def release():
        releases.append(1)
        if len(releases) == 1:
            webhook_server._run_worker_in_background(settings)  # lock held: only sets the flag
        if fails:
            raise RuntimeError("boom")

    monkeypatch.setattr(webhook_server, "build_worker", lambda settings: FakeWorker())
    monkeypatch.setattr(webhook_server, "release_local_models", release)
    monkeypatch.setattr(
        webhook_server, "_run_post_ingest_in_background", lambda settings: post.append(1)
    )
    webhook_server._run_worker_in_background(settings)

    assert len(passes) == 2
    assert post == [1]
    assert not webhook_server._worker_lock.locked()
