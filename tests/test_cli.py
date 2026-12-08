from __future__ import annotations

import errno
import os
import socket
import subprocess
import sys
import time
from datetime import UTC, datetime
from unittest import mock

import pytest
from typer.testing import CliRunner

from reel_pipeline.cli import _wait_for_bindable, app
from reel_pipeline.config import DownloadConfig, Settings
from reel_pipeline.models import ItemStatus, QueueSource, StateRecord
from reel_pipeline.queue_manager import QueueManager

runner = CliRunner()


def make_settings(tmp_path) -> Settings:
    return Settings(
        project_root=tmp_path,
        download=DownloadConfig(allowed_domains=["youtube.com"], blocked_domains=[]),
    )


def test_unencodable_output_does_not_crash_a_redirected_command():
    """The scheduled queue run logs to a cp1252 pipe. A '✅' in a DM button label
    crashed it before delivery on six mornings between 2026-10-20 and 2026-10-31.
    """
    probe = (
        "import typer\n"
        "from reel_pipeline.cli import app\n"
        "app.command('probe')(lambda: typer.echo('tap \\u2705 in the DM'))\n"
        "app(['probe'])\n"
    )
    env = {**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"}
    done = subprocess.run([sys.executable, "-c", probe], capture_output=True, env=env, timeout=60)
    assert done.returncode == 0, done.stderr.decode("cp1252", "replace")
    assert b"tap \\u2705 in the DM" in done.stdout


def _seed_failed_permanent(settings: Settings, content_id: str) -> None:
    qm = QueueManager(settings)
    now = datetime.now(UTC)
    state = qm.load_state()
    state[content_id] = StateRecord(
        content_id=content_id,
        url=f"https://youtube.com/{content_id}",
        normalized_url=f"https://youtube.com/{content_id}",
        source=QueueSource.QUEUE_FILE,
        status=ItemStatus.FAILED_PERMANENT,
        added_at=now,
        updated_at=now,
        attempt_count=5,
        error="boom",
    )
    qm.save_state(state)


def test_retry_by_content_id_resets_matching_record(tmp_path, monkeypatch):
    settings = make_settings(tmp_path)
    monkeypatch.setattr("reel_pipeline.cli.get_settings", lambda: settings)
    _seed_failed_permanent(settings, "abc123")

    result = runner.invoke(app, ["retry", "abc123"])

    assert result.exit_code == 0
    assert "reset: abc123" in result.stdout
    record = QueueManager(settings).load_state()["abc123"]
    assert record.status == ItemStatus.PENDING


def test_retry_all_failed_permanent_resets_every_matching_record(tmp_path, monkeypatch):
    settings = make_settings(tmp_path)
    monkeypatch.setattr("reel_pipeline.cli.get_settings", lambda: settings)
    _seed_failed_permanent(settings, "abc123")
    _seed_failed_permanent(settings, "def456")

    result = runner.invoke(app, ["retry", "--all-failed-permanent"])

    assert result.exit_code == 0
    state = QueueManager(settings).load_state()
    assert state["abc123"].status == ItemStatus.PENDING
    assert state["def456"].status == ItemStatus.PENDING


def test_retry_without_content_id_or_flag_errors(tmp_path, monkeypatch):
    settings = make_settings(tmp_path)
    monkeypatch.setattr("reel_pipeline.cli.get_settings", lambda: settings)

    result = runner.invoke(app, ["retry"])

    assert result.exit_code != 0


def test_retry_rejects_content_id_combined_with_all_failed_permanent(tmp_path, monkeypatch):
    """Regression test: passing both used to silently ignore content_id and
    reset every FAILED_PERMANENT record instead - a footgun, since the CLI
    gave no indication content_id was ignored.
    """
    settings = make_settings(tmp_path)
    monkeypatch.setattr("reel_pipeline.cli.get_settings", lambda: settings)
    _seed_failed_permanent(settings, "abc123")
    _seed_failed_permanent(settings, "def456")

    result = runner.invoke(app, ["retry", "abc123", "--all-failed-permanent"])

    assert result.exit_code != 0
    state = QueueManager(settings).load_state()
    assert state["abc123"].status == ItemStatus.FAILED_PERMANENT
    assert state["def456"].status == ItemStatus.FAILED_PERMANENT


def test_retry_reports_when_nothing_matches(tmp_path, monkeypatch):
    settings = make_settings(tmp_path)
    monkeypatch.setattr("reel_pipeline.cli.get_settings", lambda: settings)

    result = runner.invoke(app, ["retry", "nope"])

    assert result.exit_code != 0
    assert "No matching" in result.stdout


# --- _wait_for_bindable ------------------------------------------------------
# Regression cover for the 2026-09-20 outage: uvicorn treats a not-yet-assigned
# bind address as fatal and exits in ~2s, so a Tailscale-not-up-yet logon killed
# the webhook server outright. See the docstring on _wait_for_bindable.

# Unassigned on this host, and in the CGNAT range Tailscale uses - binding it
# raises EADDRNOTAVAIL, the exact error the real outage produced.
UNASSIGNED_HOST = "100.64.101.99"


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_wait_for_bindable_returns_immediately_when_address_is_free():
    slept: list[float] = []

    _wait_for_bindable(
        "127.0.0.1",
        _free_port(),
        timeout=30.0,
        poll_interval=1.0,
        sleep=slept.append,
    )

    assert slept == []  # never waited on an address that was ready


def test_wait_for_bindable_returns_once_the_address_appears():
    """The real recovery path: absent at first, assigned a moment later."""
    host = {"value": UNASSIGNED_HOST}
    port = _free_port()
    slept: list[float] = []

    def fake_bind(address: tuple[str, int]) -> None:
        if host["value"] == UNASSIGNED_HOST:
            raise OSError(errno.EADDRNOTAVAIL, "address not available")

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        if len(slept) == 3:
            host["value"] = "127.0.0.1"  # Tailscale finishes coming up

    with mock.patch.object(socket.socket, "bind", side_effect=fake_bind, autospec=False):
        _wait_for_bindable(host["value"], port, timeout=60.0, poll_interval=2.0, sleep=sleep)

    assert slept == [2.0, 2.0, 2.0]  # waited, then proceeded rather than dying


def test_wait_for_bindable_raises_after_timeout_when_address_never_appears():
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        # Must really advance the clock: the bound is enforced against
        # time.monotonic(), so a no-op sleep would spin instead of expiring.
        slept.append(seconds)
        time.sleep(seconds)

    started = time.monotonic()
    with pytest.raises(OSError) as excinfo:
        _wait_for_bindable(
            UNASSIGNED_HOST, _free_port(), timeout=0.3, poll_interval=0.1, sleep=sleep
        )
    elapsed = time.monotonic() - started

    assert excinfo.value.errno == errno.EADDRNOTAVAIL
    assert elapsed < 2.0  # gives up near the deadline instead of spinning forever
    assert max(slept) <= 0.1  # never waits longer than one poll interval


def test_wait_for_bindable_does_not_wait_when_port_is_already_in_use():
    """EADDRINUSE is a different bug; waiting on it would mask a real error."""
    slept: list[float] = []
    port = _free_port()

    with socket.socket() as holder:
        holder.bind(("127.0.0.1", port))
        holder.listen(1)

        _wait_for_bindable("127.0.0.1", port, timeout=30.0, poll_interval=1.0, sleep=slept.append)

    assert slept == []  # returned straight away so uvicorn reports it as before


def test_wait_for_bindable_disabled_by_zero_timeout():
    slept: list[float] = []

    with pytest.raises(OSError):
        _wait_for_bindable(
            UNASSIGNED_HOST, _free_port(), timeout=0.0, poll_interval=2.0, sleep=slept.append
        )

    assert slept == []


@pytest.mark.parametrize(
    "failure,attempts,expected",
    [
        ("401", 1, 1),
        ("403", 1, 1),
        ("404", 1, 1),
        ("410", 1, 1),
        ("408", 1, 1),
        ("429", 1, 1),
        ("500", 1, 1),
        ("403", 3, 1),
        ("timeout", 1, 1),
        ("unexpected", 1, 1),
        ("llm", 1, 1),
        ("gpu", 1, 1),
        ("gone", 3, 0),
        ("environment", 1, 1),
        ("mixed", 1, 1),
        ("account", 3, 1),
        ("llm-terminal", 3, 1),
        ("legal", 3, 0),
        ("empty", 3, 0),
        ("all-sources", 1, 1),
    ],
)
def test_run_once_source_failure_exit(tmp_path, monkeypatch, failure, attempts, expected):
    import httpx
    from test_worker_flow import FakeDownloader, build_pipeline

    from reel_pipeline.downloader import PostUnavailableError
    from reel_pipeline.llm_client import GpuLeaseHeldError, LlmCallError
    from reel_pipeline.text_fetcher import LegalPageError, TextFetchError
    from reel_pipeline.worker import EmptyTranscriptError

    settings = make_settings(tmp_path)
    settings.retry.max_attempts = attempts
    calls = []

    class FailingFetcher:
        def fetch(self, url, content_id):
            calls.append(url)
            kind = "unexpected" if failure == "mixed" and len(calls) == 2 else failure
            if kind == "all-sources":
                kind = "404"
            if kind == "account":
                raise LlmCallError("account unavailable", status_code=402)
            if kind == "llm-terminal":
                raise LlmCallError("invalid request", status_code=400)
            if kind == "legal":
                raise LegalPageError("legal page")
            if kind == "empty":
                raise EmptyTranscriptError("empty source")
            if kind in ("401", "403", "404", "410", "408", "429", "500", "mixed"):
                response = httpx.Response(
                    403 if kind == "mixed" else int(kind), request=httpx.Request("GET", url)
                )
                try:
                    response.raise_for_status()
                except httpx.HTTPStatusError as exc:
                    raise TextFetchError("API request failed") from exc
            if kind == "gone":
                raise PostUnavailableError("post removed")
            if kind == "llm":
                try:
                    raise LlmCallError("provider rejected request", status_code=403)
                except LlmCallError as exc:
                    raise TextFetchError("wrapped provider error") from exc
            if kind == "gpu":
                raise GpuLeaseHeldError("test")
            if kind == "timeout":
                raise httpx.ReadTimeout("source timed out")
            if kind == "environment":
                raise NotImplementedError("subprocess unavailable")
            raise RuntimeError("unexpected failure")

    pipeline = build_pipeline(settings, FakeDownloader(), text_fetcher=FailingFetcher())
    urls = ["https://example.com/article"]
    if failure in ("mixed", "all-sources"):
        urls.append("https://example.com/second")
    pipeline.queue_manager.queue_file.write_text("\n".join(urls), encoding="utf-8")
    monkeypatch.setattr("reel_pipeline.cli.get_settings", lambda: settings)
    monkeypatch.setattr("reel_pipeline.worker.build_worker", lambda _: pipeline)
    monkeypatch.setattr("reel_pipeline.cli.configure_logging", lambda *a, **kw: None)

    result = runner.invoke(app, ["run-once"])

    assert f"failed={len(urls)}" in result.stdout
    assert "  error:" in result.stdout
    records = pipeline.queue_manager.load_state().values()
    if expected == 0:
        assert all(r.status is ItemStatus.FAILED_PERMANENT for r in records)
        assert "permanent failure" in settings.needs_attention_file.read_text(encoding="utf-8")
    assert result.exit_code == expected, result.stdout


@pytest.mark.parametrize(
    "statuses", [(403,), (404,), (410,), (500,), (408,), (429,), (403, 404), (403, 500)]
)
@pytest.mark.parametrize("prior_attempts", [0, 1, 2, 3, 4])
def test_run_once_real_page_http_exit(tmp_path, monkeypatch, statuses, prior_attempts):
    import httpx
    from test_worker_flow import FakeDownloader, build_pipeline

    from reel_pipeline.text_fetcher import GenericHtmlFetcher

    settings = make_settings(tmp_path)
    settings.retry.max_attempts = 5
    urls = [f"https://example.com/page-{i}" for i in range(len(statuses))]
    requests = []

    def respond(request):
        requests.append(str(request.url))
        if request.url.host == "archive.org":
            return httpx.Response(200, json={"archived_snapshots": {}})
        return httpx.Response(statuses[urls.index(str(request.url))])

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        pipeline = build_pipeline(
            settings, FakeDownloader(), text_fetcher=GenericHtmlFetcher(settings, client)
        )
        for url in urls:
            record = pipeline.queue_manager.add_url(url, QueueSource.QUEUE_FILE)
            record.attempt_count = prior_attempts
            pipeline.queue_manager.update_record(record)
        monkeypatch.setattr("reel_pipeline.cli.get_settings", lambda: settings)
        monkeypatch.setattr("reel_pipeline.worker.build_worker", lambda _: pipeline)
        monkeypatch.setattr("reel_pipeline.cli.configure_logging", lambda *a, **kw: None)
        result = runner.invoke(app, ["run-once"])

    count = sum(400 <= status < 500 and status not in (408, 429) for status in statuses)
    assert result.exit_code == (0 if count == len(statuses) else 1), result.stdout
    assert f"failed={len(statuses)}" in result.stdout
    assert result.stdout.count("  error:") == len(statuses)
    assert f"source_failures_ignored={count}" in result.stdout
    expected_status = ItemStatus.FAILED if prior_attempts < 4 else ItemStatus.FAILED_PERMANENT
    for record in pipeline.queue_manager.load_state().values():
        assert record.status is expected_status
        assert record.attempt_count == prior_attempts + 1
        assert (record.next_retry_at is not None) == (prior_attempts < 4)
    attention = settings.needs_attention_file.read_text(encoding="utf-8")
    assert all(url in attention for url in urls)
    assert all(url in requests for url in urls)


@pytest.mark.parametrize("service", ["github", "notion"])
@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("dispatch", [False, True])
def test_run_once_real_api_http_remains_failure(tmp_path, monkeypatch, service, status, dispatch):
    import httpx
    from test_worker_flow import FakeDownloader, build_pipeline

    from reel_pipeline.text_fetcher import (
        DispatchingTextFetcher,
        GenericHtmlFetcher,
        GitHubFetcher,
        NotionFetcher,
    )

    settings = make_settings(tmp_path)
    settings.retry.max_attempts = 1
    url = (
        "https://github.com/owner/repo"
        if service == "github"
        else "https://workspace.notion.site/Page-0123456789abcdef0123456789abcdef"
    )
    transport = httpx.MockTransport(lambda request: httpx.Response(status))
    with httpx.Client(transport=transport) as client:
        fetcher = (GitHubFetcher if service == "github" else NotionFetcher)(settings, client)
        if dispatch:
            router = DispatchingTextFetcher(settings)
            setattr(router, f"_{service}", fetcher)
            router._generic_html = GenericHtmlFetcher(settings, client)
            fetcher = router
        pipeline = build_pipeline(settings, FakeDownloader(), text_fetcher=fetcher)
        pipeline.queue_manager.add_url(url, QueueSource.QUEUE_FILE)
        monkeypatch.setattr("reel_pipeline.cli.get_settings", lambda: settings)
        monkeypatch.setattr("reel_pipeline.worker.build_worker", lambda _: pipeline)
        monkeypatch.setattr("reel_pipeline.cli.configure_logging", lambda *a, **kw: None)
        result = runner.invoke(app, ["run-once"])

    assert result.exit_code == 1, result.stdout
    assert "source_failures_ignored=0" in result.stdout
    assert "  error:" in result.stdout
    assert "API request" in result.stdout
    (record,) = pipeline.queue_manager.load_state().values()
    assert record.status is ItemStatus.FAILED_PERMANENT
