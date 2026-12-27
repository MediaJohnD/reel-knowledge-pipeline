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
from reel_pipeline.models import ItemStatus, StateRecord
from reel_pipeline.obsidian_writer import read_frontmatter, slugify
from reel_pipeline.queue_manager import QueueManager, _dedup_key
from reel_pipeline.validators import sanitize_url

FOLDER = "Not Read Yet"
NOTE = "Link Count.md"
RECEIVED = "data/review/links_received.json"
RESULT = "data/review/link_count.json"
ARCHIVE = "90-Archive"

FILED, COVERED, NOTED, WAITING = "filed", "covered", "not read yet", "waiting"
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


def why(error: str | None) -> str:
    """A failure as a fixed phrase, never the error's own words."""
    for pattern, phrase in _REASONS:
        if re.search(pattern, error or "", re.I):
            return phrase
    return "the download failed" if error else "no record of why"


def _received(settings: Settings, state: dict[str, StateRecord]) -> dict[str, dict[str, str]]:
    """The lasting list of links, with today's added."""
    path = settings.resolve(RECEIVED)
    # A damaged list must stop the count, not be replaced by a shorter one.
    known = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    before = json.dumps(known)
    for record in state.values():
        known.setdefault(
            record.content_id,
            {"url": sanitize_url(record.normalized_url), "sent": record.added_at.isoformat()},
        )
    if json.dumps(known) != before:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, json.dumps(known, ensure_ascii=False, indent=1))
    return known


def _notes_by_id(settings: Settings) -> dict[str, Path]:
    """Real notes by content_id, archived ones too. A saved path goes stale when a note moves."""
    reels = Path(settings.vault_dir)
    vault = next((p for p in reels.parents if (p / ARCHIVE).is_dir()), None)
    found: dict[str, Path] = {}
    for root in [reels, *([vault / ARCHIVE] if vault else [])]:
        for path in root.rglob("*.md"):
            front = read_frontmatter(path) or {}
            cid = front.get("content_id")
            if isinstance(cid, str) and not front.get("not_read_yet"):
                found.setdefault(cid, path)
    return found


def _classify(settings: Settings, state: dict[str, StateRecord]) -> list[Link]:
    by_id = {r.content_id: r for r in state.values()}
    received = _received(settings, state)
    notes = _notes_by_id(settings)
    by_key = {
        _dedup_key(r.normalized_url): r for r in state.values() if r.status == ItemStatus.DONE
    }
    out = []
    for cid, entry in received.items():
        record = by_id.get(cid)
        link = Link(cid, entry["url"], entry["sent"], NOTED)
        out.append(link)
        twin = by_key.get(_dedup_key(link.url))
        if not re.match(r"https?://[^/\s]+\.[^/\s]+", link.url):
            link.outcome = NOT_A_LINK
        elif _TEST.search(link.url):
            link.outcome = TEST
        elif cid in notes:
            link.outcome, link.note = FILED, notes[cid].stem
        elif record and record.status == ItemStatus.DONE:
            if record.note_path and Path(record.note_path).is_file():
                link.outcome, link.note = COVERED, Path(record.note_path).stem
            else:
                link.reason = "it was read once, but its note is no longer in the vault"
        elif twin and (twin.content_id in notes or Path(twin.note_path or "?").is_file()):
            link.outcome, link.note = COVERED, Path(twin.note_path or "").stem
        elif record and record.status in _ACTIVE:
            link.outcome, link.reason = WAITING, why(record.error) if record.error else ""
        else:
            link.reason = why(record.error if record else entry.get("error"))
    return out


def _title(link: Link) -> str:
    """The words in the address, for a reader and for the topic filing."""
    parts = urlsplit(link.url)
    words = re.sub(r"[^A-Za-z0-9]+", " ", unquote(parts.path)).strip()
    return f"Not read yet: {(parts.hostname or '').removeprefix('www.')} {words}"[:110].strip()


def _write_notes(settings: Settings, links: list[Link]) -> list[str]:
    folder = Path(settings.vault_dir) / FOLDER
    have = {
        str((read_frontmatter(p) or {}).get("content_id")): p
        for p in (folder.glob("*.md") if folder.is_dir() else ())
    }
    changes = []
    for link in links:
        old = have.get(link.content_id)
        if link.outcome == NOTED:
            if old:
                link.note = old.stem
                continue
            title = _title(link)
            path = folder / f"{slugify(title)}-{link.content_id[:8]}.md"
            front = yaml.safe_dump(
                {
                    "title": title,
                    "source_url": link.url,
                    "content_id": link.content_id,
                    "created_at": link.sent,
                    "tags": ["not-read-yet"],
                    "not_read_yet": True,
                },
                sort_keys=False,
                allow_unicode=True,
            )
            folder.mkdir(parents=True, exist_ok=True)
            atomic_write(
                path,
                f"---\n{front}---\n\n# {title}\n\n## Summary\n\n"
                f"Not read yet: {link.reason}. Only the address is known.\n\n"
                f"- Link: <{link.url}>\n- Sent: {link.sent[:10]}\n- Why it is not read: "
                f"{link.reason}\n\nIf the content matters, send a screenshot or paste its text.\n",
            )
            link.note = path.stem
            changes.append(f"noted, not read: {path.name}")
        elif old and link.outcome in (FILED, COVERED):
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


def _is_noted(settings: Settings, link: Link) -> bool:
    return bool(link.note) and (Path(settings.vault_dir) / FOLDER / f"{link.note}.md").is_file()


def _totals(settings: Settings, links: list[Link]) -> dict[str, int]:
    real = [x for x in links if x.outcome not in (NOT_A_LINK, TEST)]
    count = Counter(x.outcome for x in real)
    noted = sum(x.outcome == NOTED and _is_noted(settings, x) for x in real)
    return {
        "received": len(real),
        "filed": count[FILED] + count[COVERED],
        "own_note": count[FILED],
        "covered": count[COVERED],
        "not_read": noted,
        "waiting": count[WAITING],
        "lost": count[NOTED] - noted,
    }


def _report(settings: Settings, links: list[Link], now: datetime) -> dict:
    total = _totals(settings, links)
    since = (now - timedelta(days=7)).isoformat()
    week = _totals(settings, [x for x in links if x.sent >= since])
    failing = sorted(
        (x for x in links if x.outcome in (NOTED, WAITING)), key=lambda x: x.sent, reverse=True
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
    other = Counter(x.outcome for x in links if x.outcome in (NOT_A_LINK, TEST))
    lines += [
        "",
        f"Not counted: {other[NOT_A_LINK]} pasted texts that are not links, "
        f"{other[TEST]} test links.",
        "",
        "## Not read or still being tried",
        "",
    ]
    for x in failing:
        name = f"[[{x.note}]]" if x.note else f"<{x.url}>"
        lines.append(f"- {name}, sent {x.sent[:10]}: {x.reason or 'waiting its turn'}")
    if not failing:
        lines.append("None.")
    atomic_write(Path(settings.vault_dir) / NOTE, "\n".join(lines) + "\n")
    result = {
        "counted_at": now.isoformat(),
        "total": total,
        "week": week,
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
    links = _classify(settings, QueueManager(settings).load_state())
    if not links:
        return []
    changes = _write_notes(settings, links)
    t = _report(settings, links, now)["total"]
    return [
        *changes,
        f"links: {t['received']} received, {t['filed']} filed, {t['not_read']} not read but "
        f"noted, {t['waiting']} still being tried, {t['lost']} lost",
    ]
