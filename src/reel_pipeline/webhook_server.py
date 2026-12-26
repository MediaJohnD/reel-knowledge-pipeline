"""Webhook ingestion server.

Accepts POST /webhook {"url": "..."} requests authenticated with a shared
secret (REEL_WEBHOOK_SECRET), validates + dedups the URL via QueueManager,
and kicks off a background worker run so accepted items get processed
without blocking the HTTP response.

No browser automation, cookies, or account credentials are ever involved -
this is the "webhook ingestion" path called out in CLAUDE.md as the safe
alternative to scraping platforms like Instagram directly.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import re
import subprocess
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from reel_pipeline.config import Settings, get_settings
from reel_pipeline.logging_setup import (
    configure_logging,
    get_logger,
    log_context,
    resolve_log_level,
)
from reel_pipeline.models import ItemStatus, QueueSource
from reel_pipeline.queue_manager import QueueManager
from reel_pipeline.transcriber import release_local_models
from reel_pipeline.worker import build_worker

logger = get_logger(__name__)

# Minimal, dependency-free submission page - lets any browser on the tailnet send a
# link without needing the iOS Shortcut. The secret is never embedded in the page's
# HTML (a prior version did, meaning anyone who could merely load GET / - any device
# reaching this host/port, not just ones handed the secret - could read it straight
# out of the page source). Instead the page prompts for the secret once and keeps it
# in the browser's localStorage, so the value only ever exists client-side after the
# user (who already knows it) types it in - the server never re-serves it.
_FORM_PAGE = """<!doctype html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Send to Reel Pipeline</title>
<style>
  body { font-family: -apple-system, system-ui, sans-serif; background: #111; color: #eee;
         display: flex; align-items: center; justify-content: center; min-height: 100vh;
         margin: 0; padding: 1.5rem; box-sizing: border-box; }
  .card { width: 100%; max-width: 420px; }
  h1 { font-size: 1.1rem; font-weight: 600; margin-bottom: 1rem; }
  input[type=file] { margin-bottom: 0.75rem; }
  input[type=text] { width: 100%; padding: 0.9rem; font-size: 1rem; border-radius: 8px;
                      border: 1px solid #444; background: #222; color: #eee;
                      box-sizing: border-box; margin-bottom: 0.75rem; }
  button { width: 100%; padding: 0.9rem; font-size: 1rem; font-weight: 600; border-radius: 8px;
           border: none; background: #3b82f6; color: white; }
  button:active { background: #2563eb; }
  #status { margin-top: 1rem; font-size: 0.9rem; white-space: pre-wrap; word-break: break-word; }
  #secretRow { margin-top: 1.5rem; font-size: 0.8rem; opacity: 0.7; }
  #secretRow a { color: #93c5fd; cursor: pointer; }
</style>
</head>
<body>
<div class="card">
  <h1>Send a link, text or screenshot</h1>
  <input type="text" id="url" placeholder="Paste a link or text..." autofocus autocomplete="off"
         autocapitalize="off" autocorrect="off">
  <input type="file" id="image" accept="image/jpeg,image/png,image/webp">
  <button onclick="send()">Send</button>
  <div id="status"></div>
  <div id="secretRow"><a onclick="setSecret()">Set/change webhook secret</a></div>
</div>
<script>
const SECRET_KEY = 'reel_pipeline_webhook_secret';
// A Home Screen bookmark can carry ?key=... so the secret survives even if
// localStorage gets cleared (e.g. the icon is removed and re-added) - re-saved
// on every load. The URL is deliberately left as-is (not stripped): "Add to
// Home Screen" captures whatever the address bar shows at that moment, so
// removing the key here left freshly-saved icons with no key at all - found
// 2026-09-12, every new Home Screen save still prompted for the secret.
(function importKeyFromQuery() {
  const key = new URLSearchParams(location.search).get('key');
  if (key) localStorage.setItem(SECRET_KEY, key);
})();
function setSecret() {
  const value = prompt('Webhook secret (from your .env):', localStorage.getItem(SECRET_KEY) || '');
  if (value) localStorage.setItem(SECRET_KEY, value);
}
async function send() {
  const urlBox = document.getElementById('url');
  const status = document.getElementById('status');
  const url = urlBox.value.trim();
  const file = document.getElementById('image').files[0];
  if (!url && !file) { status.textContent = 'Paste a link or text, or pick an image.'; return; }
  const body = {url: url};
  if (file) {
    const dataUrl = await new Promise((ok, bad) => {
      const r = new FileReader(); r.onload = () => ok(r.result); r.onerror = bad;
      r.readAsDataURL(file);
    });
    body.image_base64 = dataUrl.split(',')[1];
    body.text = url;
  }
  let secret = localStorage.getItem(SECRET_KEY);
  if (!secret) { setSecret(); secret = localStorage.getItem(SECRET_KEY); }
  if (!secret) { status.textContent = 'A webhook secret is required.'; return; }
  status.textContent = 'Sending...';
  try {
    const resp = await fetch('/webhook', {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-Webhook-Secret': secret},
      body: JSON.stringify(body)
    });
    const data = await resp.json();
    if (resp.ok && data.accepted) {
      status.textContent = 'Accepted (' + data.status + ')';
      urlBox.value = ''; document.getElementById('image').value = '';
    } else if (resp.status === 401) {
      status.textContent = 'Rejected: invalid secret. Use "Set/change webhook secret" below.';
    } else {
      status.textContent = 'Rejected: ' + (data.reason || data.detail || 'unknown error');
    }
  } catch (e) {
    status.textContent = 'Request failed: ' + e;
  }
}
document.getElementById('url').addEventListener('keydown', function (e) {
  if (e.key === 'Enter') send();
});
</script>
</body>
</html>"""


class WebhookPayload(BaseModel):
    # `url` is whatever the share sheet handed over: a link, text with a link in
    # it, or plain text (a text share). An image comes base64'd in image_base64,
    # with any accompanying text in `text`.
    url: str = ""
    text: str | None = None
    image_base64: str | None = None


_HAS_URL = re.compile(r"https?://", re.IGNORECASE)
# Shorter than this and it's a share-sheet artifact ("Image", a stray word), not
# something worth a note - left to the URL path, which blocks it with a reason.
_MIN_SHARE_TEXT = 20
_MAX_SHARE_IMAGE_BYTES = 20 * 1024 * 1024
_IMAGE_MAGIC = ((b"\xff\xd8\xff", ".jpg"), (b"\x89PNG", ".png"))


def _image_suffix(data: bytes) -> str | None:
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return next((suffix for magic, suffix in _IMAGE_MAGIC if data.startswith(magic)), None)


class WebhookResponse(BaseModel):
    accepted: bool
    content_id: str
    status: str
    reason: str | None = None


# Single-flight guard: get_actionable_items() has no "currently being processed" concept,
# so two webhook POSTs arriving close together (a double-tap, or the same link submitted
# twice before the first pass finishes) used to each schedule their own background
# run_once(), and both would pick up and fully reprocess the same not-yet-DONE record -
# duplicate downloads, duplicate LLM calls, and (since enrichment titles aren't
# deterministic) two differently-named notes/skills for the same content_id. Confirmed
# happening in production logs before this fix. Only one run_once() loop runs at a time
# per process now; a request that arrives mid-run just marks the loop to run one more
# pass after finishing (draining), rather than spawning a concurrent duplicate.
_worker_lock = threading.Lock()
_rerun_requested = threading.Event()


def _run_worker_in_background(settings: Settings) -> None:
    if not _worker_lock.acquire(blocking=False):
        _rerun_requested.set()
        return
    try:
        while True:
            _rerun_requested.clear()
            try:
                summary = build_worker(settings).run_once()
                log_context(
                    logger,
                    20,
                    "background run_once complete",
                    processed=summary.processed,
                    done=summary.done,
                    failed=summary.failed,
                )
            except Exception as exc:  # noqa: BLE001 - background task must never crash the server
                # No break: a link POSTed during the failed pass still gets its rerun,
                # instead of waiting for the next webhook/nightly trigger.
                log_context(logger, 40, "background run_once failed", error=str(exc))
            if _rerun_requested.is_set():
                continue
            # Drained: free the model while the lock still keeps other passes out, then
            # look again, since a link POSTed during the release only sets the flag.
            try:
                release_local_models()
            except Exception as exc:  # noqa: BLE001 - freeing memory must never cost an ingest
                log_context(logger, 40, "local model release failed", error=str(exc))
            if not _rerun_requested.is_set():
                break
    finally:
        _worker_lock.release()
    _run_post_ingest_in_background(settings)


# After ingest, run the rest of the nightly chain (review, then vault organize) so a
# reel/YouTube/link sent during the day is researched and reviewed within minutes, not at
# 02:15. Same order as the nightly tasks. Single-flight like the worker: a request that
# lands mid-run sets a flag and the loop runs one more pass. Review needs the
# run_once lock free, so this only starts after the worker lock is released.
_post_lock = threading.Lock()
_post_rerun = threading.Event()
_POST_STEPS = (
    ("review", ["scripts/review_new_reels.py", "--apply", "--limit", "10"]),
    ("organize-vault", ["-m", "reel_pipeline.cli", "organize-vault"]),
)


def _run_post_ingest_in_background(settings: Settings) -> None:
    if not _post_lock.acquire(blocking=False):
        _post_rerun.set()
        return
    try:
        while True:
            _post_rerun.clear()
            for name, args in _POST_STEPS:
                try:
                    proc = subprocess.run(  # noqa: S603 - fixed argv, no user input
                        [sys.executable, *args],
                        cwd=settings.project_root,
                        capture_output=True,
                        text=True,
                        timeout=1800,
                        check=False,
                    )
                    log_context(
                        logger,
                        20 if proc.returncode == 0 else 40,
                        "post-ingest step done",
                        step=name,
                        rc=proc.returncode,
                        tail=(proc.stdout or proc.stderr)[-300:],
                    )
                except Exception as exc:  # noqa: BLE001 - background task must never crash the server
                    log_context(logger, 40, "post-ingest step failed", step=name, error=str(exc))
            if not _post_rerun.is_set():
                break
    finally:
        _post_lock.release()


def _code_version(project_root: Path) -> str:
    """Git HEAD as of process start, for /healthz.

    This server is long-lived (a logon-triggered scheduled task) and imports the
    pipeline modules once, so a fix committed while it runs stays inert until the
    task restarts. That happened with the source_url token stripping in 4b28ef6:
    correct in the repo, but two notes written hours later still carried a live
    ?stkn= because the process predated the commit. Comparing this against
    `git rev-parse HEAD` makes that gap visible instead of invisible.
    """
    git_dir = project_root / ".git"
    try:
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
        if head.startswith("ref: "):
            ref = head.removeprefix("ref: ")
            ref_file = git_dir / ref
            if ref_file.is_file():
                head = ref_file.read_text(encoding="utf-8").strip()
            else:
                # git gc moves refs into packed-refs: "<sha> <ref>" per line.
                packed = (git_dir / "packed-refs").read_text(encoding="utf-8").splitlines()
                head = next(ln.split()[0] for ln in packed if ln.endswith(f" {ref}"))
        return head[:12]
    except (OSError, StopIteration):
        return "unknown"


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    settings.ensure_directories()
    configure_logging(settings.logs_dir, level=resolve_log_level(settings.log_level))

    app = FastAPI(title="Reel Knowledge Pipeline Webhook")
    app.state.settings = settings
    code_version = _code_version(settings.project_root)
    log_context(logger, 20, "webhook server starting", code_version=code_version)

    @app.get("/healthz")
    def healthz() -> dict[str, object]:
        # Proves the pipeline is actually processing, not just that the FastAPI
        # process is alive - a stuck worker or growing failure backlog would
        # otherwise look identical to "healthy" from this endpoint alone.
        state = QueueManager(settings).load_state()
        records = state.values()
        # FAILED_PERMANENT items must count toward failed_count (they're a failure,
        # just one the pipeline has stopped retrying) and must NOT count toward
        # queue_depth - they're terminal, like DONE/BLOCKED, not still-in-progress.
        # Without this, exhausted-retry items would silently under-report as
        # "failed" while permanently inflating queue_depth, since they can never
        # become DONE/BLOCKED and thus never drain.
        failed_count = sum(
            1 for r in records if r.status in (ItemStatus.FAILED, ItemStatus.FAILED_PERMANENT)
        )
        queue_depth = sum(
            1
            for r in records
            if r.status not in (ItemStatus.DONE, ItemStatus.BLOCKED, ItemStatus.FAILED_PERMANENT)
        )
        done_times = [r.updated_at for r in records if r.status is ItemStatus.DONE]
        last_success_at = max(done_times).isoformat() if done_times else None
        return {
            "status": "ok",
            "code_version": code_version,
            "queue_depth": queue_depth,
            "failed_count": failed_count,
            "last_success_at": last_success_at,
        }

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        settings.require_webhook_secret()  # fail fast with a clear message if unset
        return _FORM_PAGE

    @app.post("/webhook", response_model=WebhookResponse)
    def webhook(
        payload: WebhookPayload,
        background_tasks: BackgroundTasks,
        x_webhook_secret: str | None = Header(default=None),
    ) -> WebhookResponse:
        expected_secret = settings.require_webhook_secret()
        provided_secret = x_webhook_secret or ""
        if not hmac.compare_digest(provided_secret, expected_secret):
            raise HTTPException(status_code=401, detail="invalid or missing X-Webhook-Secret")

        queue_manager = QueueManager(settings)
        share_text = (payload.text or payload.url).strip()
        if payload.image_base64:
            try:
                # Bound the encoded size first so an oversized upload never gets decoded.
                if len(payload.image_base64) > _MAX_SHARE_IMAGE_BYTES * 4 // 3 + 4:
                    raise ValueError("too large")
                image = base64.b64decode(payload.image_base64, validate=True)
            except (binascii.Error, ValueError):
                image = b""
            suffix = _image_suffix(image)
            if suffix is None or len(image) > _MAX_SHARE_IMAGE_BYTES:
                return WebhookResponse(
                    accepted=False,
                    content_id="",
                    status="blocked",
                    reason="image must be JPEG, PNG or WebP, under 20 MB (convert HEIC to JPEG)",
                )
            record = queue_manager.add_share(
                QueueSource.WEBHOOK, text=share_text, image=image, image_suffix=suffix
            )
        elif not _HAS_URL.search(share_text) and len(share_text) >= _MIN_SHARE_TEXT:
            record = queue_manager.add_share(QueueSource.WEBHOOK, text=share_text)
        else:
            record = queue_manager.add_url(share_text, source=QueueSource.WEBHOOK)
        log_context(
            logger,
            20,
            "webhook accepted url",
            content_id=record.content_id,
            status=record.status.value,
        )

        # done/blocked/failed_permanent are all terminal - get_actionable_items()
        # filters failed_permanent out just like done/blocked, so scheduling a
        # background run_once() for it would be a guaranteed no-op, and reporting
        # accepted=True would falsely tell the caller their re-submission (the
        # natural recovery action for a permanently-failed URL) did something.
        #
        # A FAILED record still waiting out its retry backoff (next_retry_at in
        # the future) is the same situation, just temporary: get_actionable_items()
        # filters it out too until the backoff elapses, so scheduling a
        # background run_once() now would be an equally guaranteed no-op. The
        # resubmission is still accepted=True (the item isn't dead, unlike
        # failed_permanent) but `reason` says so instead of silently doing nothing.
        still_in_backoff = (
            record.status is ItemStatus.FAILED
            and record.next_retry_at is not None
            and record.next_retry_at > datetime.now(UTC)
        )
        now_actionable = (
            record.status.value not in ("done", "blocked", "failed_permanent")
            and not still_in_backoff
        )
        if now_actionable:
            background_tasks.add_task(_run_worker_in_background, settings)

        reason = record.error
        if still_in_backoff and record.next_retry_at is not None:
            reason = (
                f"still waiting on retry backoff until {record.next_retry_at.isoformat()} "
                f"(last error: {record.error})"
            )

        return WebhookResponse(
            accepted=record.status.value not in ("blocked", "failed_permanent"),
            content_id=record.content_id,
            status=record.status.value,
            reason=reason,
        )

    return app
