"""Nightly vault housekeeping.

Normalizes each DONE record's note filename to its frontmatter-title slug,
in whatever folder it currently lives in. Does NOT move notes between
folders - an earlier version filed notes into `Resources/` vs. vault root
by content_kind (media vs. text-capture), but that fights this vault's real
organization: notes get manually sorted into Areas/Projects/Resources/etc.
by topic, independent of content_kind, and the content_kind-based move
undid that sorting the one time it ran against healed note_path bookkeeping
(see the 2026-08-12 revert). Filename-only normalization has no such
conflict - it's safe regardless of which folder a note lives in.
"""

from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path

from reel_pipeline.config import Settings
from reel_pipeline.models import ItemStatus, StateRecord
from reel_pipeline.obsidian_writer import note_filename, read_frontmatter
from reel_pipeline.queue_manager import QueueManager, _dedup_key
from reel_pipeline.validators import normalize_url


def organize_vault(settings: Settings) -> list[str]:
    """Moves/renames each DONE record's note to its canonical path.

    Returns one human-readable "old -> new" line per note actually moved.
    """
    manager = QueueManager(settings)
    changes: list[str] = []

    def mutate(state: dict[str, StateRecord]) -> None:
        by_content_id = {r.content_id: r for r in state.values()}
        for record in state.values():
            if record.status != ItemStatus.DONE or not record.note_path:
                continue
            current = Path(record.note_path)
            if not current.is_file():
                continue  # already gone / moved out-of-band; nothing to repair

            frontmatter = read_frontmatter(current)
            file_content_id = frontmatter.get("content_id") if frontmatter else None
            # Hand-edited YAML can make content_id a list/dict; that is just a
            # mismatch to report, not a lookup key.
            owner = by_content_id.get(file_content_id) if isinstance(file_content_id, str) else None
            if (
                file_content_id != record.content_id
                and owner is not None
                and owner is not record
                and owner.status == ItemStatus.DONE
                and owner.note_path == record.note_path
            ):
                # A merged duplicate: the same source captured twice, folded
                # into the owner's note. The record stays DONE so the URL is
                # never re-ingested; the owner's own pass renames the file and
                # carries this record's note_path along (below).
                continue
            if file_content_id is not None and file_content_id != record.content_id:
                # state.json's note_path for this record doesn't actually belong to
                # it - the file's own frontmatter says otherwise (stale note_path
                # from a past content_id collision/reprocessing). Renaming here
                # would misattribute someone else's note and, since the collision
                # check re-derives differently depending on which name currently
                # holds the file, can oscillate forever on repeat runs. Leave it
                # for manual review instead.
                changes.append(
                    f"skipped {current}: frontmatter content_id {file_content_id!r} "
                    f"!= state record {record.content_id!r} (stale note_path)"
                )
                continue

            title = frontmatter.get("title") if frontmatter else None
            if not title:
                title = current.stem

            target_dir = current.parent
            target_name = note_filename(target_dir, record.content_id, title)
            target_path = target_dir / target_name

            if target_path == current:
                continue

            current.rename(target_path)
            changes.append(f"moved {current} -> {target_path}")
            old_path = record.note_path  # captured first: record itself is in state too
            for other in state.values():
                if other.note_path == old_path:  # record itself + merged aliases
                    other.note_path = str(target_path)

    manager.mutate_state(mutate)
    return changes


def find_duplicate_notes(settings: Settings) -> list[str]:
    """Scans every note under vault_dir for two files sharing a content_id or
    source_url - the pipeline dedups on ingestion (see validators.normalize_url),
    so any pair found here means a note was created, edited, or moved outside
    that path. Read-only: a repeat is never archived or merged away, because how
    often something was saved is worth knowing. Both notes stay and share one
    counted line on their topic page.
    """
    by_content_id: dict[str, list[Path]] = defaultdict(list)
    by_source_url: dict[str, list[Path]] = defaultdict(list)

    for path in Path(settings.vault_dir).rglob("*.md"):
        frontmatter = read_frontmatter(path)
        if not frontmatter:
            continue
        content_id = frontmatter.get("content_id")
        if content_id:
            by_content_id[content_id].append(path)
        source_url = frontmatter.get("source_url")
        if source_url:
            # Same key ingestion dedups on, so a utm or capitalization variant of one
            # page is caught here too, not only byte-identical URLs.
            by_source_url[_dedup_key(normalize_url(str(source_url)))].append(path)

    findings: list[str] = []
    for content_id, paths in by_content_id.items():
        if len(paths) > 1:
            joined = ", ".join(str(p) for p in paths)
            findings.append(f"duplicate content_id {content_id!r}: {joined}")
    for source_url, paths in by_source_url.items():
        if len(paths) > 1:
            joined = ", ".join(str(p) for p in paths)
            findings.append(f"duplicate source_url {source_url!r}: {joined}")
    return findings


_HUB_PROMPT = """You file notes into an Obsidian vault's topic hubs.
Hubs and their sections:
{hubs}

File a note by what it teaches the reader to do, read from its summary and takeaways, not by the
tool, brand or industry in its title: how to write an opening line for an ad goes under hooks, not
under ads. The closing request of a post ("comment X", "follow me") is not what it teaches.

For each note below give:
- "section": the single best "hub/section" from the list above, exactly as written. Use null only
  if no hub fits. Every note was saved on purpose: an ad, a news item or a place still goes to
  the hub it fits best.
- "also": a second "hub/section", only when the note clearly teaches both. Otherwise null.
- "subject": the one product, place or thing the note is about, by the name the note uses.
  Null if it has none, or only a broad one such as "Claude" or "AI agents".
  If it is one of these, copy that name exactly: {known}
Reply with JSON only:
{{"<slug>": {{"section": "<hub>/<section>", "also": null, "subject": "<name>"}}}}

Notes (slug | title | tags | summary):
{notes}"""

# Notes no hub took yet. Rewritten on every run and asked about again, so nothing drops out.
_NOT_FILED = "not-filed-yet.md"


def _hub_files(hubs_dir: Path) -> list[Path]:
    return [hub for hub in sorted(hubs_dir.glob("*.md")) if hub.name != _NOT_FILED]


def _section_help(hubs_dir: Path) -> dict[tuple[str, str], str]:
    """{(hub, section): what belongs there}, from an "**About:** ..." line under a heading."""
    found = {}
    for hub in _hub_files(hubs_dir):
        section = ""
        for line in hub.read_text(encoding="utf-8").splitlines():
            if line.startswith("## "):
                section = line[3:].strip()
            elif section and line.startswith("**About:** "):
                found[hub.stem, section] = line.removeprefix("**About:** ").strip()
    return found


def _hub_sections(hubs_dir: Path) -> dict[str, list[str]]:
    """Sections a note can be filed under. A page with none (an index, or an old page kept so
    its links work) is left out."""
    found = {
        hub.stem: [
            line[3:].strip()
            for line in hub.read_text(encoding="utf-8").splitlines()
            if line.startswith("## ") and not line[3:].startswith(("See Also", "Related"))
        ]
        for hub in _hub_files(hubs_dir)
    }
    return {hub: sections for hub, sections in found.items() if sections}


def _filed_slugs(text: str) -> set[str]:
    """Notes a topic page lists as bullets. A link in its prose, or under "See Also" or
    "Related", only points at a note and does not file it."""
    found, section = set(), ""
    for line in text.splitlines():
        if line.startswith("## "):
            section = line[3:]
        elif not section.startswith(("See Also", "Related")):
            if match := re.match(r"\s*- \[\[([^\]|#]+)", line):
                found.add(Path(match[1]).name.lower())
    return found


def _key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def _is_about(subject: str, text: str) -> bool:
    """Whether the note's own text has every word of the subject. Models borrow a near-miss
    name, and that would count two different saves as repeats."""
    words = re.findall(r"[a-z0-9]+", subject.lower())
    whole = set(re.findall(r"[a-z0-9]+", text.lower()))
    # a short word must stand on its own ("Go" is not in "Google")
    return bool(words) and all(
        word in whole or (len(word) > 3 and word.rstrip("s") in _key(text)) for word in words
    )


def _add_to_section(hub: Path, section: str, slug: str, subject: str, twins: set[str]) -> None:
    """Adds one bullet. A save about the same thing as others there joins their line."""
    lines = hub.read_text(encoding="utf-8").split("\n")
    start = lines.index(f"## {section}")
    end = next((k for k in range(start + 1, len(lines)) if lines[k].startswith("## ")), len(lines))
    for k in range(start + 1, end) if subject else ():
        stack = re.match(r"- \*\*(.+)\*\* \((\d+) saves\)$", lines[k])
        if stack and _key(stack[1]) == _key(subject):
            lines[k] = f"- **{stack[1]}** ({int(stack[2]) + 1} saves)"
            lines.insert(k + 1, f"  - [[{slug}]]")
            break
        single = re.match(r"- \[\[([^\]|#]+)", lines[k])
        if single and single[1] in twins:
            lines[k : k + 1] = [f"- **{subject}** (2 saves)", f"  - [[{slug}]]", f"  {lines[k]}"]
            break
    else:
        while lines[end - 1].strip() == "":
            end -= 1
        lines.insert(end, f"- [[{slug}]]")
    hub.write_text("\n".join(lines), encoding="utf-8")


def _show_resends(hubs_dir: Path, state: dict[str, StateRecord]) -> None:
    """Writes "(sent N times)" beside a save whose link the owner sent again."""
    sent = {
        Path(r.note_path).stem: r.resent + 1 for r in state.values() if r.note_path and r.resent
    }
    for hub in _hub_files(hubs_dir) if sent else ():
        text = hub.read_text(encoding="utf-8")
        new = re.sub(
            r"(?m)^(\s*- \[\[([^\]|#]+)\]\])(?: \(sent \d+ times\))?",
            lambda m: f"{m[1]} (sent {sent[m[2]]} times)" if m[2] in sent else m[0],
            text,
        )
        if new != text:
            hub.write_text(new, encoding="utf-8")


def auto_hub(settings: Settings, *, batch: int = 40) -> list[str]:
    """Links every pipeline note no hub links to yet into the best-fitting
    `Hubs/<hub>.md` section, chosen by one free-waterfall LLM call per batch.
    Only adds wikilink bullets - never creates sections or moves notes. Saves about the
    same thing share a line with a count. Notes no hub took are listed in
    `Hubs/not-filed-yet.md` and asked about again on the next run.
    """
    import json

    from reel_pipeline.enricher import _extract_json
    from reel_pipeline.llm_client import call_llm

    vault = Path(settings.vault_dir)
    hubs_dir = vault / "Hubs"
    if not hubs_dir.is_dir():
        return []
    linked = {
        slug
        for hub in _hub_sections(hubs_dir)
        for slug in _filed_slugs((hubs_dir / f"{hub}.md").read_text(encoding="utf-8"))
    }
    pending: dict[str, str] = {}
    for path in sorted(vault.rglob("*.md")):
        if hubs_dir in path.parents or path.stem.lower() in linked:
            continue
        frontmatter = read_frontmatter(path)
        if not frontmatter or not frontmatter.get("content_id"):
            continue  # not a pipeline note (digests, reports, catalogs)
        text = path.read_text(encoding="utf-8", errors="ignore")
        summary = re.search(r"## Summary\n+(.+)", text)
        teaches = re.search(r"## Key Takeaways\n+((?:- .+\n?)+)", text)
        told = f"{summary[1] if summary else ''} {teaches[1] if teaches else ''}"
        tags = ",".join(map(str, frontmatter.get("tags") or []))
        pending[path.stem] = (
            f"{frontmatter.get('title', '')} | {tags} | {' '.join(told.split())[:900]}"
        )

    sections = _hub_sections(hubs_dir)
    about = _section_help(hubs_dir)
    menu = "\n".join(f"{hub}: {' / '.join(secs)}" for hub, secs in sections.items())
    if about:
        menu += "\nWhat belongs in a section:\n" + "\n".join(
            f"- {hub}/{section}: {text}" for (hub, section), text in about.items()
        )
    # What each filed save is about, so a later one about the same thing can join it.
    store = settings.resolve("data/review/hub_subjects.json")
    subjects: dict[str, str] = (
        json.loads(store.read_text(encoding="utf-8")) if store.is_file() else {}
    )
    stacks = {
        name
        for hub in _hub_files(hubs_dir)
        for name in re.findall(
            r"(?m)^- \*\*(.+)\*\* \(\d+ saves\)$", hub.read_text(encoding="utf-8")
        )
    }
    changes: list[str] = []
    left = list(pending)
    failed = 0
    for i in range(0, len(pending), batch):
        chunk = list(pending)[i : i + batch]
        try:
            picks = _extract_json(
                call_llm(
                    settings,
                    _HUB_PROMPT.format(
                        hubs=menu,
                        known="; ".join(sorted(stacks | set(subjects.values()))) or "(none yet)",
                        notes="\n".join(f"{slug} | {pending[slug]}" for slug in chunk),
                    ),
                    model=settings.enrichment.model,
                    max_tokens=6000,
                    json_mode=True,
                )
            )
        except Exception as exc:  # noqa: BLE001 - what was not asked must still be listed
            changes.append(f"a batch of {len(chunk)} failed: {exc}"[:200])
            failed += 1
            if failed == 2:
                break
            continue
        for slug in chunk:
            pick = picks.get(slug)
            if not isinstance(pick, dict):
                pick = {"section": pick}
            subject = " ".join(str(pick.get("subject") or "").split())[:60]
            if not _is_about(subject, pending[slug]):
                subject = ""
            twins = {s for s, known in subjects.items() if subject and _key(known) == _key(subject)}
            homes = []
            for name in (pick.get("section"), pick.get("also")):
                hub, _, section = str(name or "").partition("/")
                if section in sections.get(hub, []) and (hub, section) not in homes:
                    homes.append((hub, section))
            if not homes:
                changes.append(f"unhubbed {slug}: model picked {json.dumps(pick.get('section'))}")
                continue
            for hub, section in homes:
                _add_to_section(hubs_dir / f"{hub}.md", section, slug, subject, twins)
                changes.append(f"hubbed {slug} -> {hub}/{section}")
            if subject:
                subjects[slug] = subject
            left.remove(slug)
    if changes:
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_text(json.dumps(subjects, ensure_ascii=False, indent=1), encoding="utf-8")
    waiting = hubs_dir / _NOT_FILED
    if left:
        waiting.write_text(
            "# Not filed yet\n\nSaves no topic page took. Each run tries them again.\n\n"
            + "".join(f"- [[{slug}]]\n" for slug in left),
            encoding="utf-8",
        )
    else:
        waiting.unlink(missing_ok=True)
    _show_resends(hubs_dir, QueueManager(settings).load_state())
    return changes
