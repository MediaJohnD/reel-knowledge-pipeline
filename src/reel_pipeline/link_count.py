"""Every link the owner ever sent, and where it ended up.

A link that failed used to leave no note, so it was on no topic page and nobody saw it again. The
nightly `organize-vault` run calls `account_for_links`, which:

- remembers every link in `data/review/links_received.json`. `state.json` forgets a record that is
  purged; this list doesn't, so a purged link still has to be accounted for.
- writes a short "not read yet" note for each link that can't be read. It has the address, the day
  it was sent and the reason, and is filed on a topic page like any other save. When the link is
  captured after all, that note goes away and the real one takes its place.
- writes the totals and the names of what is failing to one vault note, `Link Count.md`.

No model call and no network request. Error text is never copied into the vault: it can hold a
link's private token, so each failure is reduced to a fixed phrase.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote, urlsplit

import yaml

from reel_pipeline.comment_gate import atomic_write
from reel_pipeline.config import Settings
from reel_pipeline.models import ItemStatus, QueueSource, StateRecord
from reel_pipeline.obsidian_writer import read_frontmatter, slugify
from reel_pipeline.queue_manager import QueueManager, _dedup_key
from reel_pipeline.text_clean import english_clean
from reel_pipeline.text_fetcher import _looks_private
from reel_pipeline.validators import sanitize_url

FOLDER = "Not Read Yet"
NOTE = "Link Count.md"
RECEIVED = "data/review/links_received.json"
RESULT = "data/review/link_count.json"
ARCHIVE = "90-Archive"

FILED, COVERED, NOTED, WAITING = "filed", "covered", "not read yet", "waiting"
LOST = "lost"  # read once, and its note is gone; it gets a placeholder too
NOT_A_LINK, TEST = "not a link", "test"
# Links used to check the pipeline, never saves: reserved names and yt-dlp's own test video.
_TEST = re.compile(
    r"^https?://(?:[\w.-]+\.)?example\.(?:com|org|net)(?:[/?#:]|$)|[=/]jNQXAC9IVRw\b"
)
_ACTIVE = {
    ItemStatus.PENDING,
    ItemStatus.DOWNLOADING,
    ItemStatus.TRANSCRIBING,
    ItemStatus.ENRICHING,
    ItemStatus.WRITING_NOTE,
    ItemStatus.FAILED,  # still has retries left
}
_REASONS = (
    (
        r"facebook\.com/(?:marketplace|login/\?next=%2fmarketplace)",
        "a Facebook Marketplace listing, which needs a sign-in",
    ),
    (
        r"HTTP 40[13]\b|HTTP 429|HTTP Error 40[13]|blocks automat",
        "the site blocks automated reading",
    ),
    (r"HTTP 4(?:04|10)\b|HTTP Error 4(?:04|10)", "the page is gone"),
    (r"sign-in page|login|log in|cookies|account", "the site asks for a sign-in"),
    (r"could not resolve|getaddrinfo", "the web address does not exist"),
    (r"no video found|unavailable|removed|deleted", "the post is gone or private"),
    (r"no usable text", "the page had no text to read"),
)


@dataclass
class Link:
    content_id: str
    url: str
    sent: str
    outcome: str
    reason: str = ""
    note: str = ""
    dm: bool = False  # a creator sent it by DM, not the owner


def why(error: str | None) -> str:
    """A failure as a fixed phrase, never the error's own words."""
    for pattern, phrase in _REASONS:
        if re.search(pattern, error or "", re.I):
            return phrase
    return "the download failed" if error else "no record of why"


def _safe(url: str) -> str:
    """The address as it may be stored. The vault is pushed nightly, so a link that carries a
    login or a private-looking parameter keeps only its site and path."""
    if url.startswith("share:"):
        return url
    if not _looks_private(url) and not re.search(r"[?&]code=", url):
        return sanitize_url(url)
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.hostname or ''}{parts.path}"


def _received(settings: Settings, state: dict[str, StateRecord]) -> dict[str, dict[str, str]]:
    """The lasting list of links, with today's added."""
    path = settings.resolve(RECEIVED)
    # A damaged list must stop the count, not be replaced by a shorter one.
    known = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    before = json.dumps(known)
    for record in state.values():
        known.setdefault(
            record.content_id,
            {
                "url": _safe(record.normalized_url),
                "sent": record.added_at.isoformat(),
                "from": record.source.value,
            },
        )
    if json.dumps(known) != before:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, json.dumps(known, ensure_ascii=False, indent=1))
    return known


def _notes_by_id(settings: Settings) -> tuple[dict[str, Path], dict[str, Path]]:
    """Real notes and placeholders by content_id, archived or moved ones too."""
    reels = Path(settings.vault_dir)
    vault = next((p for p in reels.parents if (p / ARCHIVE).is_dir()), None)
    found: dict[str, Path] = {}
    placeholders: dict[str, Path] = {}
    for root in [reels, *([vault / ARCHIVE] if vault else [])]:
        for path in root.rglob("*.md"):
            front = read_frontmatter(path) or {}
            cid = front.get("content_id")
            if isinstance(cid, str):
                (placeholders if front.get("not_read_yet") else found).setdefault(cid, path)
    return found, placeholders


def _classify(
    settings: Settings, state: dict[str, StateRecord], notes: dict[str, Path]
) -> list[Link]:
    by_id = {r.content_id: r for r in state.values()}
    received = _received(settings, state)
    owners = {str(p.resolve()).lower() for p in notes.values()}
    stems = {p.stem.lower(): p.stem for p in notes.values()}
    by_key = {
        _dedup_key(r.normalized_url): r for r in state.values() if r.status == ItemStatus.DONE
    }
    out = []
    for cid, entry in received.items():
        record = by_id.get(cid)
        link = Link(cid, entry["url"], entry["sent"], NOTED)
        link.dm = entry.get("from") == QueueSource.COMMENT_GATE
        out.append(link)
        twin = by_key.get(_dedup_key(link.url))
        if not re.match(r"https?://[^/\s]+\.[^/\s]+|share:", link.url):
            link.outcome = NOT_A_LINK
        elif _TEST.search(link.url):
            link.outcome = TEST
        elif cid in notes:
            link.outcome, link.note = FILED, notes[cid].stem
        elif covered := stems.get(str(entry.get("covered_by", "")).lower()):
            link.outcome, link.note = COVERED, covered  # matched by hand, see docs/runbook.md
        elif record and record.status == ItemStatus.DONE:
            # a merged duplicate: the path must belong to a real save, not just exist
            if record.note_path and str(Path(record.note_path).resolve()).lower() in owners:
                link.outcome, link.note = COVERED, Path(record.note_path).stem
            else:
                link.outcome = LOST
                link.reason = "it was read once, but its note is no longer in the vault"
        elif twin and twin.content_id in notes:
            link.outcome, link.note = COVERED, notes[twin.content_id].stem
        elif record and record.status in _ACTIVE:
            link.outcome, link.reason = WAITING, why(record.error) if record.error else ""
        else:
            link.reason = why(record.error if record else entry.get("error"))
    return out


def _title(link: Link) -> str:
    """The words in the address, for a reader and for the topic filing."""
    if link.url.startswith("share:"):
        return "Not read yet: a shared screenshot or text"
    parts = urlsplit(link.url)
    words = re.sub(r"[^A-Za-z0-9]+", " ", unquote(parts.path)).strip()
    return f"Not read yet: {(parts.hostname or '').removeprefix('www.')} {words}"[:110].strip()


def _digest(body: str) -> str:
    return hashlib.sha256(" ".join(english_clean(body).split()).encode()).hexdigest()[:16]


def _untouched(path: Path) -> bool:
    """Whether a placeholder still says only what this module wrote."""
    _, _, body = path.read_text(encoding="utf-8").removeprefix("---\n").partition("\n---\n")
    return _digest(body) == (read_frontmatter(path) or {}).get("written")


def _write_notes(settings: Settings, links: list[Link], have: dict[str, Path]) -> list[str]:
    folder = Path(settings.vault_dir) / FOLDER
    changes = []
    for link in links:
        old = have.get(link.content_id)
        if link.outcome in (NOTED, LOST):
            if old:
                link.note = old.stem
                continue
            title = _title(link)
            path = folder / f"{slugify(title)}-{link.content_id[:8]}.md"
            body = (
                f"\n# {title}\n\n## Summary\n\n"
                f"Not read yet: {link.reason}. Only the address is known.\n\n"
                f"- Link: <{link.url}>\n- Sent: {link.sent[:10]}\n- Why it is not read: "
                f"{link.reason}\n\nTo get it read, send the pipeline a screenshot of the page.\n"
            )
            front = yaml.safe_dump(
                {
                    "title": title,
                    "source_url": link.url,
                    "content_id": link.content_id,
                    "created_at": link.sent,
                    "tags": ["not-read-yet"],
                    "not_read_yet": True,
                    "written": _digest(body),
                },
                sort_keys=False,
                allow_unicode=True,
            )
            folder.mkdir(parents=True, exist_ok=True)
            try:
                atomic_write(path, f"---\n{front}---\n{body}")
            except OSError as exc:  # one bad write must not hide the others; it counts as lost
                changes.append(f"could not note {link.content_id[:8]}: {exc}")
                continue
            link.note = path.stem
            changes.append(f"noted, not read: {path.name}")
        elif old and link.outcome in (FILED, COVERED) and _untouched(old):
            _replace_on_topic_pages(settings, old.stem, link.note)
            old.unlink()
            changes.append(f"read after all: {old.name} -> {link.note}")
    return changes


def _replace_on_topic_pages(settings: Settings, old: str, new: str) -> None:
    """The guess made from the address goes, so the real note is filed by what it says. Inside a
    counted group the link is swapped, which keeps the group's count right."""
    for hub in (Path(settings.vault_dir) / "Hubs").glob("*.md"):
        text = hub.read_text(encoding="utf-8")
        fresh = re.sub(rf"(?m)^- \[\[{re.escape(old)}(?:\|[^\]]*)?\]\].*\n?", "", text)
        fresh = re.sub(rf"\[\[{re.escape(old)}(?=[|\]])", lambda _: f"[[{new}", fresh)
        if fresh != text:
            atomic_write(hub, fresh)


def _totals(links: list[Link]) -> dict[str, int]:
    real = [x for x in links if x.outcome not in (NOT_A_LINK, TEST)]
    count = Counter(x.outcome for x in real)
    noted = sum(x.outcome == NOTED and bool(x.note) for x in real)
    return {
        "received": len(real),
        "filed": count[FILED] + count[COVERED],
        "own_note": count[FILED],
        "covered": count[COVERED],
        "not_read": noted,
        "waiting": count[WAITING],
        "lost": count[LOST] + count[NOTED] - noted,
    }


def _report(settings: Settings, links: list[Link], now: datetime) -> dict:
    mine = [x for x in links if not x.dm]
    total, dms = _totals(mine), _totals([x for x in links if x.dm])
    since = (now - timedelta(days=7)).isoformat()
    week = _totals([x for x in mine if x.sent >= since])
    failing = sorted(
        (x for x in links if x.outcome in (NOTED, WAITING, LOST)),
        key=lambda x: x.sent,
        reverse=True,
    )
    lines = [
        "# Link Count",
        "",
        "Every link sent to the reel pipeline and where it ended up. Rewritten each night.",
        "",
        f"Counted {now.astimezone():%Y-%m-%d %H:%M}.",
        "",
        "| | All time | Last 7 days |",
        "|---|---|---|",
    ]
    for name, key in (
        ("Received", "received"),
        ("Filed in a note", "filed"),
        ("- in its own note", "own_note"),
        ("- in another save's note", "covered"),
        ("Not read, but noted", "not_read"),
        ("Still being tried", "waiting"),
        ("Lost", "lost"),
    ):
        lines.append(f"| {name} | {total[key]} | {week[key]} |")
    other = Counter(x.outcome for x in mine if x.outcome in (NOT_A_LINK, TEST))
    lines += [
        "",
        f"Not counted: {other[NOT_A_LINK]} pasted texts that are not links, "
        f"{other[TEST]} test links.",
        "",
        f"Links creators sent back by DM, counted apart: {dms['received']} received, "
        f"{dms['filed']} filed, {dms['not_read']} not read but noted, {dms['waiting']} still "
        f"being tried, {dms['lost']} lost.",
        "",
        "## Not read or still being tried",
        "",
    ]
    for x in failing:
        name = f"[[{x.note}]]" if x.note else f"<{x.url}>"
        by = "from a creator's DM" if x.dm else "sent"
        lines.append(f"- {name}, {by} {x.sent[:10]}: {x.reason or 'waiting its turn'}")
    if not failing:
        lines.append("None.")
    atomic_write(Path(settings.vault_dir) / NOTE, "\n".join(lines) + "\n")
    result = {
        "counted_at": now.isoformat(),
        "total": total,
        "week": week,
        "dm": dms,
        "failing": [
            {"url": x.url, "sent": x.sent, "reason": x.reason, "outcome": x.outcome}
            for x in failing
        ],
    }
    atomic_write(settings.resolve(RESULT), json.dumps(result, ensure_ascii=False, indent=1))
    return result


def account_for_links(settings: Settings, now: datetime | None = None) -> list[str]:
    """Match every received link to its note, note the unreadable ones, and write the count."""
    now = now or datetime.now(UTC)
    notes, placeholders = _notes_by_id(settings)
    links = _classify(settings, QueueManager(settings).load_state(), notes)
    if not links:
        return []
    changes = _write_notes(settings, links, placeholders)
    t = _report(settings, links, now)["total"]
    return [
        *changes,
        f"links: {t['received']} received, {t['filed']} filed, {t['not_read']} not read but "
        f"noted, {t['waiting']} still being tried, {t['lost']} lost",
    ]
