"""Queue ingestion, deduplication, and restart-safe state persistence.

state.json is the single source of truth for "have we handled this content_id
before, and how far did we get." Both ingestion paths converge on it:

- `sync_queue_file_into_state()` drains data/inbox/queue.txt line by line into
  state.json (new PENDING records) and data/inbox/needs-attention.txt (invalid
  or blocked URLs), then empties consumed lines out of queue.txt.
- `add_url()` is called directly by the webhook server for the same effect,
  without going through queue.txt.

Processing is restart-safe: `get_actionable_items()` returns every record not
yet in a terminal status (DONE/BLOCKED), including ones left mid-flight by a
crashed previous run, regardless of which path added them.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime
from textwrap import indent
from typing import TypeVar

from filelock import FileLock
from filelock import Timeout as FileLockTimeout

from reel_pipeline.config import Settings
from reel_pipeline.models import ItemStage, ItemStatus, QueueSource, StateRecord, TranscriptResult
from reel_pipeline.validators import (
    classify_url_kind,
    sanitize_url,
    unwrap_redirect,
    validate_url,
)

_T = TypeVar("_T")


class StateLockTimeout(RuntimeError):
    """Raised when a state.json mutation can't acquire its lock within the
    timeout - another process is holding it far longer than a single
    read-modify-write should ever take, which likely means it's stuck.
    """


class QueueManager:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.queue_file = settings.queue_file
        self.state_file = settings.state_file
        self.needs_attention_file = settings.needs_attention_file
        for path in (self.queue_file, self.state_file, self.needs_attention_file):
            path.parent.mkdir(parents=True, exist_ok=True)
        if not self.queue_file.exists():
            self.queue_file.write_text("", encoding="utf-8")
        if not self.needs_attention_file.exists():
            self.needs_attention_file.write_text("", encoding="utf-8")
        self._cached_state: dict[str, StateRecord] | None = None
        self._cached_stamp: tuple[int, int] | None = None
        self._record_json: dict[str, str] = {}

    # -- state.json persistence -------------------------------------------------

    def _disk_stamp(self) -> tuple[int, int] | None:
        try:
            stat = self.state_file.stat()
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size)

    def load_state(self) -> dict[str, StateRecord]:
        """Parsed state.json, reusing the last parse when the file on disk hasn't
        changed since we wrote it.

        Every mutation used to reparse the whole file (O(items) pydantic
        validation per stage transition, ~6 per item per run_once() pass). The
        cache is invalidated by (mtime_ns, size), so another process's write -
        a webhook add_url(), a concurrent CLI run - is always picked up; we
        only skip the reparse when the bytes are provably the ones we wrote.

        The returned dict is the live cache, not a copy: mutating a StateRecord
        in it must be followed by update_record()/mutate_state(), which is what
        tells save_state() to re-serialize that record.
        """
        stamp = self._disk_stamp()
        if self._cached_state is not None and stamp == self._cached_stamp:
            return self._cached_state
        if stamp is None:
            state: dict[str, StateRecord] = {}
        else:
            raw = json.loads(self.state_file.read_text(encoding="utf-8") or "{}")
            state = {cid: StateRecord(**record) for cid, record in raw.get("items", {}).items()}
        self._record_json.clear()
        self._cached_state = state
        self._cached_stamp = stamp
        return state

    def save_state(self, state: dict[str, StateRecord]) -> None:
        """Atomically rewrite state.json, re-serializing only records that
        actually changed since the last write.

        Byte-identical to the previous `json.dumps(payload, indent=2,
        sort_keys=True)` output - each record is rendered at indent=2 and
        re-indented by one level - so the on-disk format is unchanged; only the
        cost is. The file itself is still rewritten whole (it is a single JSON
        document), but that's a memcpy of cached text rather than an
        O(items) pydantic dump on every stage transition.
        """
        cached = self._cached_state
        parts: list[str] = []
        for cid, record in sorted(state.items()):
            if cached is None or cached.get(cid) is not record:
                # A record object we've never serialized, or one swapped in
                # under an existing content_id - can't trust the cached text.
                self._record_json.pop(cid, None)
            text = self._record_json.get(cid)
            if text is None:
                text = json.dumps(record.model_dump(mode="json"), indent=2, sort_keys=True)
                self._record_json[cid] = text
            parts.append(f"    {json.dumps(cid)}: {indent(text, '    ').lstrip()}")
        body = ",\n".join(parts)
        payload = '{\n  "items": {' + (f"\n{body}\n  " if body else "") + "}\n}"
        tmp_path = self.state_file.with_suffix(".json.tmp")
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, self.state_file)
        self._cached_state = state
        self._cached_stamp = self._disk_stamp()
        for stale in set(self._record_json) - set(state):
            del self._record_json[stale]

    def _locked_mutate(self, mutate_fn: Callable[[dict[str, StateRecord]], _T]) -> _T:
        """Acquire the cross-process state.json lock briefly, load current state,
        call mutate_fn(state) to modify it in place, save, and return mutate_fn's
        result. Every state.json mutation (update_record, add_url,
        sync_queue_file_into_state) goes through this, so two processes'
        mutations serialize on the smallest possible critical section instead of
        one holding the lock for an entire run_once() pass - see worker.py's
        run_once() docstring for the corruption this prevents, and the design
        doc's "Locking model" section for why this is scoped this tightly.
        """
        lock_path = self.state_file.with_suffix(".lock")
        try:
            with FileLock(str(lock_path), timeout=5):
                state = self.load_state()
                result = mutate_fn(state)
                self.save_state(state)
                return result
        except FileLockTimeout as exc:
            raise StateLockTimeout(
                f"Could not acquire the state.json lock ({lock_path}) within 5s - "
                "another process appears to be stuck mid-mutation."
            ) from exc

    def mutate_state(self, mutate_fn: Callable[[dict[str, StateRecord]], _T]) -> _T:
        """Public entry point for callers (e.g. vault_organizer) that need to
        read-modify-write multiple records under the same state.json lock
        worker.py's own mutations use, rather than one record at a time via
        update_record().
        """

        def mutate(state: dict[str, StateRecord]) -> _T:
            result = mutate_fn(state)
            # mutate_fn can touch any record in place, and we can't tell which -
            # drop every cached serialization rather than risk writing stale
            # text. Rare path (vault_organizer), so the full re-dump is fine.
            self._record_json.clear()
            return result

        return self._locked_mutate(mutate)

    def update_record(self, record: StateRecord) -> None:
        def mutate(state: dict[str, StateRecord]) -> None:
            record.updated_at = datetime.now(UTC)
            state[record.content_id] = record
            self._record_json.pop(record.content_id, None)

        self._locked_mutate(mutate)

    # -- needs-attention.txt ------------------------------------------------------

    def append_needs_attention(self, url: str, reason: str) -> None:
        timestamp = datetime.now(UTC).isoformat()
        with self.needs_attention_file.open("a", encoding="utf-8") as fh:
            fh.write(f"{timestamp}\t{url}\t{reason}\n")

    def prune_needs_attention(self, retention_days: int) -> int:
        """Drop lines older than retention_days. Returns the number of lines removed.

        A retention_days <= 0 disables pruning entirely (treated as "keep forever").
        Malformed lines (missing/unparseable leading timestamp) are always kept,
        since we can't judge their age.
        """
        if retention_days <= 0:
            return 0
        lines = self.needs_attention_file.read_text(encoding="utf-8").splitlines()
        cutoff = datetime.now(UTC).timestamp() - retention_days * 86400
        kept: list[str] = []
        removed = 0
        for line in lines:
            timestamp_str = line.split("\t", 1)[0] if line else ""
            try:
                age = datetime.fromisoformat(timestamp_str).timestamp()
            except ValueError:
                kept.append(line)
                continue
            if age >= cutoff:
                kept.append(line)
            else:
                removed += 1
        if removed:
            remaining = "\n".join(kept) + ("\n" if kept else "")
            self.needs_attention_file.write_text(remaining, encoding="utf-8")
        return removed

    # -- ingestion ----------------------------------------------------------------

    def add_url(self, url: str, source: QueueSource) -> StateRecord:
        """Validate and register a single URL directly into state.json (webhook path)."""

        def mutate(state: dict[str, StateRecord]) -> StateRecord:
            # A paste can hold several links. Each gets registered; the caller hears
            # about the first.
            first, *extras = _embedded_urls(url)
            record = self._register_or_count(first, source, state)
            for extra in extras:
                self._register_or_count(extra, source, state)
            return record

        return self._locked_mutate(mutate)

    def add_share(
        self, source: QueueSource, *, text: str = "", image: bytes = b"", image_suffix: str = ""
    ) -> StateRecord:
        """Register a shared screenshot/photo or a block of text (no URL to fetch).

        Lands as an already-"downloaded" item: the image goes where the worker's
        resume path looks for media (data/tmp/<id>/), shared text as the cached
        transcript, so process_item() picks up at vision description or enrichment
        with no share-specific branch. Same bytes/text shared twice = same item.
        """
        content_id = hashlib.sha256(image + text.strip().encode("utf-8")).hexdigest()[:16]
        kind = "image" if image else "text"
        url = f"share:{kind}/{content_id}"

        def mutate(state: dict[str, StateRecord]) -> StateRecord:
            existing = state.get(content_id)
            if existing is not None:
                return existing
            tmp = self.settings.tmp_dir / content_id
            tmp.mkdir(parents=True, exist_ok=True)
            now = datetime.now(UTC)
            if image:
                (tmp / f"share{image_suffix}").write_bytes(image)
                if text.strip():
                    (tmp / "caption.txt").write_text(text.strip(), encoding="utf-8")
                stage = ItemStage.DOWNLOADED
            else:
                transcript = TranscriptResult(
                    content_id=content_id, text=text.strip(), content_kind="text", backend="share"
                )
                (tmp / "transcript.json").write_text(transcript.model_dump_json(), encoding="utf-8")
                stage = ItemStage.TRANSCRIBED
            record = StateRecord(
                content_id=content_id,
                url=url,
                normalized_url=url,
                source=source,
                status=ItemStatus.PENDING,
                content_kind="media" if image else "text",
                added_at=now,
                updated_at=now,
                last_completed_stage=stage,
            )
            state[content_id] = record
            return record

        return self._locked_mutate(mutate)

    def _register_or_count(
        self, url: str, source: QueueSource, state: dict[str, StateRecord]
    ) -> StateRecord:
        """Register a link. One the owner sent before is not captured again, only counted
        (a link the comment queue finds in a DM is not something they sent)."""
        before = len(state)
        record = self._register(url, source, state)
        if len(state) == before and record.content_id and source != QueueSource.COMMENT_GATE:
            record.resent += 1
            self._record_json.pop(record.content_id, None)
        return record

    def _register(
        self, url: str, source: QueueSource, state: dict[str, StateRecord]
    ) -> StateRecord:
        url = unwrap_redirect(url)
        result = validate_url(url, self.settings)
        now = datetime.now(UTC)

        # validate_url() only knows about download.allowed_domains - a URL it
        # rejects for "not in the configured allow-list" may still be a valid
        # text-capture URL, so re-check via classify_url_kind() before treating
        # it as genuinely blocked.
        if not result.ok and not result.blocked:
            kind = classify_url_kind(url, self.settings)
            if kind == "text":
                content_id = result.content_id
                existing = _find_existing(state, content_id, result.normalized_url)
                if existing is not None:
                    return existing
                record = StateRecord(
                    content_id=content_id,
                    url=url,
                    normalized_url=result.normalized_url,
                    source=source,
                    status=ItemStatus.PENDING,
                    content_kind="text",
                    added_at=now,
                    updated_at=now,
                )
                state[content_id] = record
                return record

        if not result.ok:
            if not url.strip():
                # Refused, but not persisted: an empty paste has no id to key on and
                # was stored under "" as a backlog item that could never resolve.
                return StateRecord(
                    content_id="",
                    url=url,
                    normalized_url="",
                    source=source,
                    status=ItemStatus.BLOCKED,
                    added_at=now,
                    updated_at=now,
                    error=result.reason,
                )
            content_id = result.content_id or url
            existing = state.get(content_id)
            if existing is None:
                record = StateRecord(
                    content_id=content_id,
                    url=url,
                    normalized_url=result.normalized_url,
                    source=source,
                    status=ItemStatus.BLOCKED,
                    added_at=now,
                    updated_at=now,
                    error=result.reason,
                )
                state[content_id] = record
                self.append_needs_attention(url, result.reason or "validation failed")
                return record
            return existing

        existing = _find_existing(state, result.content_id, result.normalized_url)
        if existing is not None:
            return existing

        # Every download.allowed_domains host is unambiguously "media" except
        # drive.google.com, which hosts both video files and arbitrary shared
        # documents - classify_url_kind() runs a cheap yt-dlp probe for that
        # one host to tell them apart; every other host returns "media"
        # immediately with no network call, same as hardcoding it here would.
        content_kind = classify_url_kind(url, self.settings) or "media"
        record = StateRecord(
            content_id=result.content_id,
            url=url,
            normalized_url=result.normalized_url,
            source=source,
            status=ItemStatus.PENDING,
            content_kind=content_kind,
            added_at=now,
            updated_at=now,
        )
        state[result.content_id] = record
        return record

    def sync_queue_file_into_state(self) -> list[StateRecord]:
        """Drain queue.txt into state.json, returning newly-registered records."""
        lines = self.queue_file.read_text(encoding="utf-8").splitlines()
        newly_registered: list[StateRecord] = []
        kept_lines: list[str] = []

        def mutate(state: dict[str, StateRecord]) -> None:
            for line in lines:
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    kept_lines.append(line)
                    continue
                for url in _embedded_urls(stripped):
                    before = set(state.keys())
                    record = self._register_or_count(url, QueueSource.QUEUE_FILE, state)
                    if record.content_id not in before:
                        newly_registered.append(record)
                # Line is consumed either way: state.json (or needs-attention.txt
                # for blocked/invalid URLs) is now the durable record of this URL.

        self._locked_mutate(mutate)
        remaining = "\n".join(kept_lines) + ("\n" if kept_lines else "")
        self.queue_file.write_text(remaining, encoding="utf-8")
        return newly_registered

    def reset_for_retry(
        self, content_id: str | None = None, all_failed_permanent: bool = False
    ) -> list[str]:
        """Reset FAILED_PERMANENT record(s) back to PENDING with a clean retry
        slate (attempt_count/next_retry_at/error cleared) so the next
        run_once() picks them up via get_actionable_items(). Deliberately only
        touches records currently in FAILED_PERMANENT status - this is a
        give-up recovery mechanism, not a generic force-reprocess, so a
        content_id that's DONE, still FAILED (mid-backoff), etc. is left
        untouched. `last_completed_stage` is preserved so a retry still skips
        already-completed stages per the checkpoint/resume logic in worker.py.
        """

        def mutate(state: dict[str, StateRecord]) -> list[str]:
            if all_failed_permanent:
                targets = [
                    record
                    for record in state.values()
                    if record.status is ItemStatus.FAILED_PERMANENT
                ]
            elif content_id is not None:
                record = state.get(content_id)
                targets = (
                    [record]
                    if record is not None and record.status is ItemStatus.FAILED_PERMANENT
                    else []
                )
            else:
                targets = []
            now = datetime.now(UTC)
            for target in targets:
                target.status = ItemStatus.PENDING
                target.attempt_count = 0
                target.next_retry_at = None
                target.error = None
                target.updated_at = now
                self._record_json.pop(target.content_id, None)
            return [target.content_id for target in targets]

        return self._locked_mutate(mutate)

    def get_actionable_items(self) -> list[StateRecord]:
        """All records not yet in a terminal status - includes crash-interrupted
        items, and FAILED items whose retry backoff has elapsed. Excludes
        DONE/BLOCKED/FAILED_PERMANENT (all terminal) and FAILED items still
        waiting out their next_retry_at.
        """
        state = self.load_state()
        now = datetime.now(UTC)
        return [
            record
            for record in state.values()
            if record.status
            not in (ItemStatus.DONE, ItemStatus.BLOCKED, ItemStatus.FAILED_PERMANENT)
            and (record.next_retry_at is None or record.next_retry_at <= now)
        ]


# A bare domain inside other words needs a path or "www.", so "Node.js" and "e.g." stay words.
_URL_IN_TEXT = re.compile(
    r"https?://[^\s<>]+"
    r"|(?<![\w@./:-])www\.(?:[a-z0-9-]+\.)+[a-z]{2,}(?:[/?][^\s<>]*)?"
    r"|(?<![\w@./:-])(?:[a-z0-9-]+\.)+[a-z]{2,}/[^\s<>]*",
    re.IGNORECASE,
)
# [label](target), allowing one level of parentheses inside the target.
_MARKDOWN_LINK = re.compile(r"\[[^\]]*\]\((https?://(?:[^\s()]|\([^\s()]*\))+)\)", re.IGNORECASE)
_BARE_DOMAIN = re.compile(r"(?:[a-z0-9-]+\.)+[a-z]{2,}(?:[/?]\S*)?", re.IGNORECASE)
_TRAILING_PUNCTUATION = ".,;:!?]}>\"'"


# Reads as a filename or language in a sentence far more often than as a site.
_FILE_LIKE_ENDINGS = frozenset(
    {"js", "jsx", "ts", "tsx", "py", "md", "txt", "json", "yaml", "yml", "html", "css", "sh", "exe"}
)
# A web address, with or without https://, but not a file or tool name such as `Node.js`.
_ADDRESS = (
    r"https?://|(?:[a-zA-Z0-9-]+\.)+"
    rf"(?!(?i:{'|'.join(sorted(_FILE_LIKE_ENDINGS))})(?:[/\s]|$))[a-zA-Z]{{2,}}(?:[/\s]|$)"
)
_BARE_URL = re.compile(r"(?:[a-z0-9-]+\.)+[a-z]{2,}(?:/\S*)?", re.IGNORECASE)


def split_glued_list(text: str) -> str:
    """Puts each item of a numbered list back on its own line.

    Instagram can drop the line breaks, which leaves the next item's number on the end of a link
    ("https://a.example/jobs/72. https://b.example"). Five December links were saved with that
    extra digit and failed as "page not found". Numbers are followed in order from 1, so a
    link's own last digits stay, and a number on the end of a link counts only before another
    address, and only when that number stands nowhere on its own. An item that is only an
    address without "https://" gets one.
    """
    items, pos, number, stuck = [], 0, 1, False
    while marker := (
        re.compile(rf"(?<!\S){number}\.\s+(?=\S)").search(text, pos)
        or re.compile(rf"{number}\.[^\S\n]+(?={_ADDRESS})").search(text, pos)
    ):
        items.append(text[pos : marker.start()])
        stuck = stuck or bool(text[: marker.start()][-1:].strip())
        pos, number = marker.end(), number + 1
    items.append(text[pos:])
    if number < 3 or not stuck:
        return text  # no list, one item, or a list that needs no repair
    items = [item.strip() for item in items]
    return "\n".join(f"https://{i}" if _is_bare_address(i) else i for i in items)


def _is_bare_address(text: str) -> bool:
    """`c.example/x`, but not a file or tool name such as `Node.js`."""
    ending = text.split("/")[0].rsplit(".", 1)[-1].lower()
    return bool(_BARE_URL.fullmatch(text)) and ending not in _FILE_LIKE_ENDINGS


def _embedded_urls(text: str) -> list[str]:
    """Each distinct link in shared text, in order. Handles a bare `domain.tld/path`,
    `<https://...>` and markdown links. With no link at all, the text as-is, so it gets
    refused and recorded the way anything else invalid does.
    """
    stripped = split_glued_list(text.strip())
    if not re.search(r"\s", stripped):
        if stripped.lower().startswith(("http://", "https://")):
            return [stripped]
        if _BARE_DOMAIN.fullmatch(stripped):
            return [f"https://{stripped}"]
    without_markdown = _MARKDOWN_LINK.sub(lambda link: f" {link[1]} ", stripped)
    found: list[str] = []
    for match in _URL_IN_TEXT.findall(without_markdown):
        url = _trim_url(match)
        if url.lower().startswith(("http://", "https://")):
            found.append(url)
        elif re.split(r"[/?]", url)[0].rsplit(".", 1)[-1].lower() not in _FILE_LIKE_ENDINGS:
            found.append(f"https://{url}")
    return list(dict.fromkeys(found)) or [text]


def _trim_url(url: str) -> str:
    """Drops sentence punctuation stuck to a link. A closing parenthesis stays when it
    has a partner inside the URL, as in `.../wiki/Foo_(bar)`."""
    while url:
        if url[-1] in _TRAILING_PUNCTUATION:
            url = url[:-1]
        elif url[-1] == ")" and url.count(")") > url.count("("):
            url = url[:-1]
        else:
            break
    return url


def _find_existing(
    state: dict[str, StateRecord], content_id: str, normalized_url: str
) -> StateRecord | None:
    """Same content_id, or the same URL once share tokens are dropped. A DM bot's
    `?mcp_token=` link and the plain link are one page but two content_ids (the
    token stays in the id on purpose, see sanitize_url) - three such pairs became
    duplicate notes on 2026-09-29."""
    existing = state.get(content_id)
    if existing is not None:
        return existing
    # Linear scan per new URL, fine at ~1k records; index if state grows 100x.
    target = _dedup_key(normalized_url)
    return next(
        (r for r in state.values() if r.normalized_url and _dedup_key(r.normalized_url) == target),
        None,
    )


# One Google doc arrives as /edit?usp=sharing (DM bots), /mobilebasic (phone share
# sheet) and /u/0/... - four docs became duplicate notes by 2026-10-10.
_GOOGLE_DOC = re.compile(
    r"^(https://docs\.google\.com/(?:document|spreadsheets|presentation|forms)/)(?:u/\d+/)?d/([^/?#]+)"
)


# Same for Drive: /drive/folders/<id> and /drive/mobile/folders/<id> are one folder
# - two folders became duplicate notes on 2026-11-01. A file has the same problem.
_DRIVE_FOLDER = re.compile(
    r"^https://drive\.google\.com/(?:drive/(?:mobile/|u/\d+/)*folders/|folderview\?(?:[^#]*&)?id=)([\w-]+)"
)
_DRIVE_FILE = re.compile(
    r"^https://drive\.google\.com/(?:(?:u/\d+/)?file/(?:u/\d+/)?d/|(?:open|uc)\?(?:[^#]*&)?id=)([\w-]+)"
)

# GitHub owner and repo names are case-insensitive: d4vinci/Scrapling and D4Vinci/Scrapling
# are one repo, and the second spelling would have made a new note (2026-11-28). Only the
# owner/repo part is folded; file paths below it are case-sensitive.
_GITHUB_REPO = re.compile(r"^https://github\.com/[^/?#]+/[^/?#]+")


# One YouTube video arrives as watch?v= (any subdomain, extra params in any order),
# youtu.be, shorts, live and embed links - m.youtube.com and youtube.com copies became
# two notes by 2026-12-03. Ids are case-sensitive. /embed/videoseries and
# /embed/live_stream are the two 11-character path words that are not ids.
_YOUTUBE_VIDEO = re.compile(
    r"^https?://(?:(?:m|music)\.)?"
    r"(?:youtu\.be/|youtube(?:-nocookie)?\.com/(?:(?:shorts|live|embed|v)/|watch\?(?:[^#]*&)?v=))"
    r"(?!videoseries|live_stream)([\w-]{11})(?![\w-])"
)


def _dedup_key(normalized_url: str) -> str:
    url = sanitize_url(normalized_url)
    match = _YOUTUBE_VIDEO.match(url)
    if match:
        return f"https://youtube.com/watch?v={match.group(1)}"
    url = _GITHUB_REPO.sub(lambda m: m[0].lower(), url)
    match = _GOOGLE_DOC.match(url)
    if match:
        key = f"{match.group(1)}d/{match.group(2)}"
        # Each tab of a sheet is different content; normalize_url has dropped tab 0.
        tab = re.search(r"[?&]gid=(\d+)", url) if "/spreadsheets/" in key else None
        return f"{key}?gid={tab[1]}" if tab else key
    match = _DRIVE_FOLDER.match(url)
    if match:
        return f"https://drive.google.com/drive/folders/{match.group(1)}"
    match = _DRIVE_FILE.match(url)
    return f"https://drive.google.com/file/d/{match.group(1)}" if match else url
