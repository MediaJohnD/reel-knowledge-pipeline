"""Typer CLI entry point.

Usage:
    uv run python -m reel_pipeline.cli run-once
    uv run python -m reel_pipeline.cli serve-webhook
"""

from __future__ import annotations

import asyncio
import errno
import io
import socket
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime

import typer

from reel_pipeline.config import get_settings
from reel_pipeline.logging_setup import configure_logging, get_logger, resolve_log_level

app = typer.Typer(help="Reel Knowledge Pipeline CLI", no_args_is_help=True)
logger = get_logger(__name__)


@app.callback()
def _make_console_safe() -> None:
    # A redirected stdout on Windows is cp1252 and raises on characters like the
    # '✅' in a DM button label. The scheduled queue run died that way, right
    # before delivery, on six mornings in 2026-10. Keep the encoding, since the
    # PowerShell pipe reading it expects that, and print those characters escaped.
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="backslashreplace")


def _wait_for_bindable(
    host: str,
    port: int,
    timeout: float,
    poll_interval: float = 2.0,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Block until (host, port) is bindable, or re-raise the bind error at `timeout`.

    uvicorn treats an address that doesn't exist *yet* as fatal: it logs
    "could not bind on any address" and exits (code 3) about two seconds in.
    This machine binds `REEL_WEBHOOK_HOST` to a Tailscale IP, and at logon the
    Tailscale service may not have assigned it yet - so the server lost a race
    with its own network stack and died. Seen 2026-09-10, and again 2026-09-20.

    Recovery used to live entirely outside the process, in Task Scheduler's
    restart-on-failure. That is not a safe thing to depend on here: it stopped
    after two attempts on 2026-09-20 and left the server down for hours while
    the address became bindable in between, and it cannot be audited on this
    machine because the TaskScheduler/Operational log is disabled. Waiting
    in-process turns a not-yet-assigned address into a slow start instead of a
    failed one, and needs nothing external to be configured correctly.

    Only EADDRNOTAVAIL is waited on - that specifically means "this address does
    not exist on this host". Every other error, EADDRINUSE above all, returns
    immediately so uvicorn still reports a genuinely occupied port the way it
    always has. Set `timeout` to 0 to disable waiting entirely.

    A probe bind is inherently advisory: the port could be taken in the moment
    between this check and uvicorn's own bind. That is fine - uvicorn then fails
    exactly as it does today.
    """
    deadline = time.monotonic() + timeout
    while True:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.bind((host, port))
            return
        except OSError as exc:
            if exc.errno != errno.EADDRNOTAVAIL:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logger.error(
                    "bind address never became available",
                    extra={"context": {"host": host, "port": port, "waited_seconds": timeout}},
                )
                raise
            logger.warning(
                "bind address not available yet, waiting",
                extra={
                    "context": {
                        "host": host,
                        "port": port,
                        "seconds_remaining": round(remaining, 1),
                    }
                },
            )
            sleep(min(poll_interval, remaining))


@app.command("run-once")
def run_once() -> None:
    """Drain the current queue/webhook backlog once: download, transcribe, enrich, write notes."""
    from reel_pipeline.worker import build_worker

    settings = get_settings()
    settings.ensure_directories()
    configure_logging(settings.logs_dir, level=resolve_log_level(settings.log_level))

    summary = build_worker(settings).run_once()
    typer.echo(f"processed={summary.processed} done={summary.done} failed={summary.failed}")
    typer.echo(f"source_failures_ignored={summary.source_failures_ignored}")
    for path in summary.note_paths:
        typer.echo(f"  note: {path}")
    for path in summary.skill_paths:
        typer.echo(f"  skill: {path}")
    for error in summary.errors:
        typer.echo(f"  error: {error}")
    if summary.provider_outage:
        typer.echo(f"  stopped early - LLM provider account failure: {summary.provider_outage}")
        typer.echo("  remaining items were left PENDING and will retry once it is fixed.")

    if summary.provider_outage or summary.failed > summary.source_failures_ignored:
        raise typer.Exit(code=1)


@app.command("retry")
def retry(
    content_id: str | None = typer.Argument(
        default=None, help="content_id of a FAILED_PERMANENT record to reset."
    ),
    all_failed_permanent: bool = typer.Option(
        False,
        "--all-failed-permanent",
        help="Reset every FAILED_PERMANENT record instead of a single content_id.",
    ),
) -> None:
    """Reset FAILED_PERMANENT record(s) back to PENDING so the next run-once retries them.

    Only records currently in FAILED_PERMANENT status are touched - a
    content_id that's DONE, still FAILED (mid-backoff), etc. is left as-is.
    """
    from reel_pipeline.queue_manager import QueueManager

    if content_id is None and not all_failed_permanent:
        typer.echo("Provide a content_id or use --all-failed-permanent", err=True)
        raise typer.Exit(code=1)
    if content_id is not None and all_failed_permanent:
        typer.echo("Provide either a content_id or --all-failed-permanent, not both", err=True)
        raise typer.Exit(code=1)

    settings = get_settings()
    settings.ensure_directories()
    reset_ids = QueueManager(settings).reset_for_retry(
        content_id=content_id, all_failed_permanent=all_failed_permanent
    )
    if not reset_ids:
        typer.echo("No matching FAILED_PERMANENT records found.")
        raise typer.Exit(code=1)
    for reset_id in reset_ids:
        typer.echo(f"reset: {reset_id}")


@app.command("organize-vault")
def organize_vault_cmd() -> None:
    """Normalize each note's filename to its frontmatter title slug, in place -
    never moves a note between folders (vault foldering is manual/topic-based,
    not something this pipeline decides). Safe to run repeatedly - already-
    correct notes are skipped.
    """
    from reel_pipeline.agent_lists import write_agent_lists
    from reel_pipeline.link_count import account_for_links
    from reel_pipeline.vault_organizer import auto_hub, find_duplicate_notes, organize_vault

    settings = get_settings()
    settings.ensure_directories()
    configure_logging(settings.logs_dir, level=resolve_log_level(settings.log_level))

    changes = organize_vault(settings)
    if not changes:
        typer.echo("vault already organized, no changes")
    else:
        for change in changes:
            typer.echo(f"  {change}")
        typer.echo(f"{len(changes)} note(s) touched")

    try:  # before the filing, so a link that can't be read gets its topic in the same run
        for change in account_for_links(settings):
            typer.echo(f"  {change}")
    except Exception as exc:  # noqa: BLE001 - the notes still have to be filed
        typer.echo(f"link count failed: {exc}")

    try:  # hubbing is best-effort: a dead LLM waterfall must not fail the nightly run
        for change in auto_hub(settings):
            typer.echo(f"  {change}")
    except Exception as exc:  # noqa: BLE001
        typer.echo(f"auto-hub skipped: {exc}")

    if settings.agent_lists.enabled:
        try:  # best-effort too
            for change in write_agent_lists(settings):
                typer.echo(f"  {change}")
        except Exception as exc:  # noqa: BLE001
            typer.echo(f"agent lists skipped: {exc}")

    duplicates = find_duplicate_notes(settings)
    if duplicates:
        typer.echo(f"{len(duplicates)} duplicate note(s) found:")
        for finding in duplicates:
            typer.echo(f"  DUPLICATE: {finding}")
    else:
        typer.echo("no duplicate notes found")


@app.command("agent-lists")
def agent_lists_cmd(
    out: str = typer.Option(..., help="Folder to write the lists to. The vault is only read."),
) -> None:
    """Preview the agents' reading lists in a folder of your choice, from the vault as it is."""
    from pathlib import Path

    from reel_pipeline.agent_lists import write_agent_lists

    for change in write_agent_lists(get_settings(), out=Path(out)) or ["no change"]:
        typer.echo(f"  {change}")


@app.command("visual-preview")
def visual_preview(
    target: str = typer.Argument(
        help="A video file, a reel URL, or an existing note (.md) whose source_url to use."
    ),
    out_dir: str = typer.Option(
        "data/tmp/visual-preview", help="Where the frames and contact sheet go."
    ),
) -> None:
    """Show the Visuals section a reel would get, without touching the queue,
    state.json or the vault. For checking the analysis on reels already saved."""
    import hashlib
    from pathlib import Path

    from reel_pipeline.downloader import get_downloader
    from reel_pipeline.obsidian_writer import read_frontmatter, render_visuals
    from reel_pipeline.validators import validate_url
    from reel_pipeline.visual_analysis import analyze_video

    settings = get_settings()
    settings.ensure_directories()
    source = target
    known_text: str | None = None
    if target.lower().endswith(".md"):
        # The saved transcript and caption check OCR readings, as in the worker.
        known_text = Path(target).read_text(encoding="utf-8", errors="replace")
        frontmatter = read_frontmatter(Path(target)) or {}
        source = str(frontmatter.get("source_url") or "")
        if not source:
            typer.echo(f"no source_url in {target}", err=True)
            raise typer.Exit(code=1)
    key = hashlib.sha256(source.encode("utf-8")).hexdigest()[:12]
    work = settings.resolve(out_dir) / key
    if Path(source).is_file():
        video = Path(source)
    else:
        if not validate_url(source, settings).ok:
            typer.echo(f"not an allowed URL: {source}", err=True)
            raise typer.Exit(code=1)
        downloader = get_downloader(settings)
        fetch_video = getattr(downloader, "download_video", None)
        if fetch_video is None:
            typer.echo("this downloader can't fetch video", err=True)
            raise typer.Exit(code=1)
        video = fetch_video(source, f"visual-preview-{key}")
    spoken: int | None = None
    if known_text and "## Transcript" in known_text:
        said = known_text.split("## Transcript", 1)[1].split("\n## ", 1)[0]
        said = said.split("[Post caption]", 1)[0]
        spoken = len(said.split()) or None
    analysis = analyze_video(video, work, settings.visual, spoken, known_text=known_text)
    typer.echo(f"source: {source}")
    typer.echo(f"contact sheet: {analysis.contact_sheet_path}")
    typer.echo("\n".join(render_visuals(analysis, analysis.contact_sheet_path)))


@app.command("serve-webhook")
def serve_webhook() -> None:
    """Start the webhook ingestion server (blocking)."""
    import uvicorn

    from reel_pipeline.webhook_server import create_app

    settings = get_settings()
    settings.ensure_directories()
    configure_logging(settings.logs_dir, level=resolve_log_level(settings.log_level))
    settings.require_webhook_secret()  # fail fast with a clear message if unset

    if sys.platform == "win32":
        # Avoid noisy ERROR-level ConnectionResetError spam from ProactorEventLoop's
        # known ProactorBasePipeTransport._call_connection_lost bug on abrupt client disconnects.
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    # Must precede uvicorn.run: uvicorn exits rather than waiting for a bind
    # address that hasn't been assigned yet. See _wait_for_bindable.
    _wait_for_bindable(
        settings.webhook.host,
        settings.webhook.port,
        timeout=settings.webhook.bind_retry_seconds,
    )

    fastapi_app = create_app(settings)
    uvicorn.run(fastapi_app, host=settings.webhook.host, port=settings.webhook.port)


comment_queue_app = typer.Typer(
    help="Comment-gated reels: follow, comment the keyword, read the DM (Instagram).",
    no_args_is_help=True,
)
app.add_typer(comment_queue_app, name="comment-queue")


def _ig_settings():  # noqa: ANN202 - Settings, imported lazily like the other commands
    settings = get_settings()
    settings.ensure_directories()
    configure_logging(settings.logs_dir, level=resolve_log_level(settings.log_level))
    if not settings.ig_browser_profile or not settings.ig_owner_handle:
        typer.echo(
            "Set REEL_IG_BROWSER_PROFILE and REEL_IG_OWNER_HANDLE in .env first "
            "(see .env.example).",
            err=True,
        )
        raise typer.Exit(code=1)
    return settings


@comment_queue_app.command("login")
def comment_queue_login() -> None:
    """Open the dedicated Chrome profile so you can log into Instagram by hand."""
    from reel_pipeline import comment_gate as cg

    settings = _ig_settings()
    assert settings.ig_browser_profile and settings.ig_owner_handle
    typer.echo("Log into Instagram in the Chrome window. When you see your feed, press Enter here.")
    try:
        handle = cg.login(settings.ig_browser_profile, lambda: input())
    except cg.BrowserSetupError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    want = settings.ig_owner_handle.lstrip("@").lower()
    if (handle or "").lower() != want:
        typer.echo(f"Logged in as {handle!r}, expected {want!r}.", err=True)
        raise typer.Exit(code=1)
    typer.echo(f"Logged in as @{handle}. The profile is ready.")


@comment_queue_app.command("run")
def comment_queue_run(
    apply: bool = typer.Option(False, "--apply", help="Really follow/comment. Default: dry-run."),
    max_items: int = typer.Option(
        1, "--max", min=0, help="Reels to follow/comment this run. 0 = only check DMs."
    ),
) -> None:
    """Work the comment queue within the rate limits. Exits 2 on a halt."""
    from filelock import FileLock, Timeout

    from reel_pipeline import comment_gate as cg

    settings = _ig_settings()
    assert settings.ig_browser_profile and settings.ig_owner_handle
    path = cg.queue_path(settings)
    try:
        lock = FileLock(str(path) + ".lock", timeout=0)
        lock.acquire()
    except Timeout as exc:
        typer.echo("another comment-queue run is in progress", err=True)
        raise typer.Exit(code=1) from exc
    try:
        q = cg.load_queue(path)
        try:
            with cg.IgBrowser(settings.ig_browser_profile) as browser:
                report = cg.Runner(
                    browser, q, settings.comment_gate, settings.ig_owner_handle, apply,
                    save=lambda: cg.save_queue(path, q),
                ).run(max_items)  # fmt: skip
        except cg.BrowserSetupError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        for line in report.lines:
            typer.echo(line)
        if apply:
            for line in cg.deliver(settings, q, datetime.now(UTC)):
                typer.echo(line)
        cg.save_queue(path, q)
        typer.echo(f"queue page: {cg.write_queue_page(settings, q)}")
        if not apply:
            typer.echo("dry-run: nothing was followed, commented or pressed. Add --apply to act.")
        if report.halted:
            raise typer.Exit(code=2)
    finally:
        lock.release()


@comment_queue_app.command("link")
def comment_queue_link(
    reel: str = typer.Argument(..., help="Queue item: content_id (or prefix) or reel shortcode."),
    urls: list[str] = typer.Argument(..., help="Link(s) copied from the DM in the app."),  # noqa: B008
) -> None:
    """Hand over a DM link by hand. Bot link cards don't render on instagram.com."""
    from filelock import FileLock

    from reel_pipeline import comment_gate as cg

    settings = get_settings()
    path = cg.queue_path(settings)
    with FileLock(str(path) + ".lock", timeout=0):
        q = cg.load_queue(path)
        hits = [
            (cid, r) for cid, r in q["items"].items()
            if cid.startswith(reel) or f"/{reel}" in r["reel_url"]
        ]  # fmt: skip
        if len(hits) != 1:
            typer.echo(f"{len(hits)} queue items match {reel!r}; need exactly 1", err=True)
            raise typer.Exit(code=1)
        cid, rec = hits[0]
        links = cg.extract_links(urls, [])
        if not links:
            typer.echo("no usable http(s) link given", err=True)
            raise typer.Exit(code=1)
        now = datetime.now(UTC)
        rec["links"], rec["dm_text"] = links, rec.get("dm_text") or ""
        cg._set(rec, cg.LINK_RECEIVED, now, f"{len(links)} link(s) given by hand")
        for line in cg.deliver(settings, q, now):
            typer.echo(line)
        cg.save_queue(path, q)
        typer.echo(f"queue page: {cg.write_queue_page(settings, q)}")


if __name__ == "__main__":
    app()
