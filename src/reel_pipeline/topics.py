"""Sorts every save into the owner's topic groups and writes one note that shows them.

The hubs in `Hubs/` stay as they are; this is a second view that no save can fall out of.
Groups come from `config/topics.txt` (gitignored). What was decided for each save is kept in
`data/review/topics.json` by content_id, so a renamed note keeps its place. The note
`Reels by Topic.md` is rebuilt from that on every run, and no other note is touched.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from reel_pipeline.config import Settings
from reel_pipeline.models import ItemStatus, StateRecord
from reel_pipeline.obsidian_writer import read_frontmatter
from reel_pipeline.queue_manager import QueueManager
from reel_pipeline.text_clean import english_clean

NOTE_NAME = "Reels by Topic.md"
_BATCH = 30
# Fewer saves than this under a new group name wait in "Not sorted yet" with the suggestion.
_NEW_GROUP_MIN = 3
_MAX_KNOWN_SUBJECTS = 200


def load_groups(settings: Settings) -> list[tuple[str, str]]:
    """(name, hint) per group, in the owner's order."""
    path = settings.resolve("config/topics.txt")
    if not path.is_file():
        return []
    groups = []
    for line in path.read_text(encoding="utf-8").splitlines():
        name, _, hint = line.partition("|")
        if name.strip() and not line.lstrip().startswith("#"):
            groups.append((name.strip(), hint.strip()))
    return groups


def _saves(settings: Settings) -> dict[str, dict[str, str]]:
    """Every pipeline note in the vault, by content_id."""
    found: dict[str, dict[str, str]] = {}
    for path in sorted(Path(settings.vault_dir).rglob("*.md")):
        front = read_frontmatter(path)
        if not front or not front.get("content_id"):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        summary = re.search(r"## Summary\n+(.+)", text)
        found[str(front["content_id"])] = {
            "slug": path.stem,
            "title": " ".join(str(front.get("title") or path.stem).split()),
            "tags": ",".join(map(str, front.get("tags") or [])),
            "summary": summary.group(1)[:300] if summary else "",
            "date": str(front.get("created_at") or "")[:10],
        }
    return found


def _key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def _ask(
    settings: Settings,
    groups: list[tuple[str, str]],
    subjects: list[str],
    batch: list[dict[str, str]],
) -> list[dict[str, Any] | None]:
    from reel_pipeline.enricher import _extract_json
    from reel_pipeline.llm_client import call_llm

    lines = [
        f"{n} | {s['title']} | {s['tags']} | {s['summary']}" for n, s in enumerate(batch, start=1)
    ]
    prompt = settings.resolve("config/prompts/sort_topics.md").read_text(encoding="utf-8")
    prompt = (
        prompt.replace(
            "{{groups}}", "\n".join(f"- {n}" + (f" ({h})" if h else "") for n, h in groups)
        )
        .replace("{{subjects}}", "; ".join(subjects) or "(none yet)")
        .replace("{{saves}}", "\n".join(lines))
    )
    raw = call_llm(
        settings, prompt, model=settings.enrichment.model, max_tokens=8000, json_mode=True
    )
    # Some models answer with a plain list in the same order as the saves.
    picks = json.loads(raw) if raw.lstrip().startswith("[") else None
    if isinstance(picks, list) and len(picks) == len(batch):
        reply = {str(n): pick for n, pick in enumerate(picks, start=1)}
    else:
        reply = _extract_json(raw)
    names = {_key(name): name for name, _ in groups}
    out: list[dict[str, Any] | None] = []
    for n in range(1, len(batch) + 1):
        pick = reply.get(str(n))
        if not isinstance(pick, dict) or not _key(str(pick.get("group") or "")):
            out.append(None)  # asked again next run; shown as not sorted until then
            continue
        group = " ".join(str(pick["group"]).split())
        if _key(group) not in names:  # the hint in brackets sometimes comes back with the name
            group = group.partition(" (")[0][:60]
        subject = " ".join(str(pick.get("subject") or "").split())[:60]
        out.append(
            {
                "group": names.get(_key(group), group),
                "subject": subject,
                "ad": pick.get("ad") is True,
            }
        )
    return out


def _store_path(settings: Settings) -> Path:
    return settings.resolve("data/review/topics.json")


def _load(path: Path) -> dict[str, dict[str, Any]]:
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _why_no_note(record: StateRecord) -> str:
    if record.status == ItemStatus.BLOCKED:
        return "not a usable link"
    if record.status == ItemStatus.FAILED_PERMANENT:
        return "could not be read"
    return "still in the queue"


def _is_about(save: dict[str, Any]) -> bool:
    """Whether the save's own text has every word of its subject. The model sometimes copies
    a known subject that is only close, and that would count two different saves as repeats."""
    text = _key(f"{save['title']} {save['tags']} {save['summary']}")
    words = re.findall(r"[a-z0-9]+", save["subject"].lower())
    return bool(words) and all(word.rstrip("s") in text for word in words)


def _stack(saves: list[dict[str, Any]]) -> list[str]:
    """One line per subject, the most repeated first, then the newest."""
    stacks: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for save in saves:
        stacks[_key(save["subject"]) if _is_about(save) else save["slug"]].append(save)
    for stack in stacks.values():
        stack.sort(key=lambda s: s["date"], reverse=True)
    ordered = sorted(stacks.values(), key=lambda s: s[0]["date"], reverse=True)
    ordered.sort(key=len, reverse=True)
    lines = []
    for stack in ordered:
        links = [
            f"[[{s['slug']}]]"
            + (f" (sent {s['sent']} times)" if s["sent"] > 1 else "")
            + (" (ad, worth a look)" if s["ad"] else "")
            for s in stack
        ]
        if len(stack) == 1:
            lines.append(f"- {links[0]}")
        else:
            lines.append(f"- **{stack[0]['subject']}** ({len(stack)} saves): " + ", ".join(links))
    return lines


def render(
    groups: list[tuple[str, str]],
    saves: dict[str, dict[str, str]],
    store: dict[str, dict[str, Any]],
    records: dict[str, StateRecord],
    day: str,
) -> str:
    sorted_saves: list[dict[str, Any]] = []
    by_group: dict[str, list[dict[str, Any]]] = defaultdict(list)
    unsorted: list[str] = []
    new_names: dict[str, str] = {}
    known = {name for name, _ in groups}
    for cid, save in saves.items():
        pick = store.get(cid)
        if pick is None:
            unsorted.append(f"- [[{save['slug']}]]")
            continue
        name = pick["group"]
        if name not in known:
            name = new_names.setdefault(_key(name), name)
        sent = 1 + (records[cid].resent if cid in records else 0)
        sorted_saves.append({**save, **pick, "group": name, "sent": sent})
    # Saves about the same thing go where most of them are, so they stack on one line.
    where: dict[str, list[str]] = defaultdict(list)
    for save in filter(_is_about, sorted_saves):
        where[_key(save["subject"])].append(save["group"])
    rank = [name for name, _ in groups] + list(new_names.values())
    for save in sorted_saves:
        homes = where[_key(save["subject"])] if _is_about(save) else [save["group"]]
        by_group[min(homes, key=lambda g: (-homes.count(g), rank.index(g)))].append(save)
    for name in new_names.values():
        if len(by_group[name]) < _NEW_GROUP_MIN:
            unsorted += [f"- [[{s['slug']}]] (maybe: {name})" for s in by_group.pop(name)]

    order = [name for name, _ in groups if by_group.get(name)]
    order += sorted(n for n in new_names.values() if n in by_group)
    no_note = [
        r for r in records.values() if r.status != ItemStatus.DONE and r.content_id not in saves
    ]
    lines = [
        "---",
        f'summary: "Every save by topic, as of {day}. Rebuilt each night; edits here are lost."',
        "---",
        "# Reels by Topic",
        "",
        f"{len(saves)} saves in {len(order)} groups. Saves about the same thing share a line "
        "with a count. Nothing is left out.",
        "",
        *[f"- [[#{n}]]: {len(by_group[n])}" for n in order],
        *([f"- [[#Not sorted yet]]: {len(unsorted)}"] if unsorted else []),
        *([f"- [[#Links with no note]]: {len(no_note)}"] if no_note else []),
    ]
    for name in order:
        lines += ["", f"## {name}", *_stack(by_group[name])]
    if unsorted:
        lines += ["", "## Not sorted yet", *unsorted]
    if no_note:
        lines += ["", "## Links with no note"]
        for r in sorted(no_note, key=lambda r: r.added_at, reverse=True):
            u = urlparse(r.url)  # the query can hold a private token, so it stays out
            shown = f"{u.scheme}://{u.hostname}{u.path}" if u.hostname else r.url[:60]
            lines.append(f"- {r.added_at:%Y-%m-%d} {shown} ({_why_no_note(r)})")
    return english_clean("\n".join(lines) + "\n")


def sort_saves(settings: Settings, *, max_batches: int = 10, note: Path | None = None) -> str:
    """Sorts saves not sorted yet and rebuilds the note. Returns a line for the log.

    Stops at `max_batches`, or at the second failed batch, and carries on next run."""
    groups = load_groups(settings)
    if not groups:
        return "topic sorting is off (no config/topics.txt)"
    saves = _saves(settings)
    path = _store_path(settings)
    store = _load(path)
    pending = [cid for cid in saves if cid not in store]
    problems: list[str] = []
    for i in range(0, min(len(pending), max_batches * _BATCH), _BATCH):
        ids = pending[i : i + _BATCH]
        counts: dict[str, int] = defaultdict(int)
        for pick in store.values():
            counts[pick["subject"]] += 1
        subjects = sorted(filter(None, counts), key=lambda s: -counts[s])[:_MAX_KNOWN_SUBJECTS]
        # Groups suggested by earlier saves, so a second save can join one.
        named = {name for name, _ in groups}
        new = [(g, "") for g in sorted({p["group"] for p in store.values()} - named)]
        try:
            picks = _ask(settings, groups + new, subjects, [saves[c] for c in ids])
        except Exception as exc:  # noqa: BLE001 - what is sorted so far must still be shown
            problems.append(f"; a batch failed: {exc}"[:200])
            if len(problems) == 2:
                break
            continue
        store |= {cid: pick for cid, pick in zip(ids, picks, strict=True) if pick}
        _write(path, json.dumps(store, ensure_ascii=False, indent=1))
    records = QueueManager(settings).load_state()
    day = datetime.now().astimezone().date().isoformat()
    _write(note or Path(settings.vault_dir) / NOTE_NAME, render(groups, saves, store, records, day))
    left = sum(cid not in store for cid in saves)
    return f"topics: {len(saves)} saves, {len(saves) - left} sorted, {left} left{''.join(problems)}"
