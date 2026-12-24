"""Writes Obsidian-compatible markdown notes from a fully-enriched ContentItem.

Filenames are the title slug alone (`<title-slug>.md`), not prefixed with
content_id - a hex content_id in every filename showed up as low-signal noise
in Obsidian's file explorer and graph view (see the 2026-07-19 vault title
cleanup). Idempotency on re-processing does NOT depend on the filename: it's
handled by worker.py's `_cleanup_stale_note`, which tracks each item's
previous note_path in state.json and deletes it when a re-run produces a
different path. The content_id is only consulted here to disambiguate a
genuine slug collision between two *different* pieces of content that happen
to produce the same title slug - re-processing the *same* content_id is
expected to reuse its own existing file rather than being treated as a
collision.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import yaml

from reel_pipeline.config import Settings
from reel_pipeline.logging_setup import get_logger
from reel_pipeline.models import ContentItem, VisualAnalysis
from reel_pipeline.text_clean import english_clean
from reel_pipeline.validators import sanitize_url
from reel_pipeline.visual_analysis import editing_summary, fmt_time

logger = get_logger(__name__)

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def slugify(text: str, max_length: int = 60) -> str:
    slug = _SLUG_RE.sub("-", text.lower()).strip("-")
    return slug[:max_length].rstrip("-") or "untitled"


def read_frontmatter(path: Path) -> dict | None:
    """Parses a note's YAML frontmatter, or None if the file doesn't exist or
    has no parseable frontmatter block.
    """
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---\n", 4)
    if end == -1:
        return None
    try:
        frontmatter = yaml.safe_load(text[4:end])
    except yaml.YAMLError:
        # Handwritten reports may contain invalid YAML (e.g. an unquoted
        # colon in a title). Treat these as unparseable, as promised above,
        # rather than aborting the nightly scan of otherwise valid notes.
        return None
    return frontmatter if isinstance(frontmatter, dict) else None


def _existing_content_id(path: Path) -> str | None:
    """Reads just the content_id out of a note's frontmatter, or None if the
    file doesn't exist or has no parseable frontmatter.
    """
    frontmatter = read_frontmatter(path)
    return frontmatter.get("content_id") if frontmatter else None


def note_filename(vault_dir: Path, content_id: str, title: str) -> str:
    """Picks `<slug>.md`, or `<slug>-2.md`, `<slug>-3.md`, ... on collision.

    A "collision" is an existing file with the same slug but a *different*
    content_id in its frontmatter. If the existing file belongs to this same
    content_id (the normal re-processing case), its filename is reused as-is.
    """
    slug = slugify(title)
    candidate = f"{slug}.md"
    suffix = 2
    while True:
        existing = _existing_content_id(vault_dir / candidate)
        if existing is None or existing == content_id:
            return candidate
        candidate = f"{slug}-{suffix}.md"
        suffix += 1


def note_path(settings: Settings, content_id: str, title: str) -> Path:
    return settings.vault_dir / note_filename(settings.vault_dir, content_id, title)


def _render_frontmatter(item: ContentItem) -> str:
    frontmatter = {
        "title": item.enrichment.title,
        # Sanitized here rather than at the ContentItem call site so every caller of
        # write_note is covered: the vault is git-committed and pushed nightly, so a
        # share/auth token in a source_url leaves the machine.
        "source_url": sanitize_url(item.source_url),
        "content_id": item.content_id,
        "created_at": item.created_at.isoformat(),
        "tags": item.enrichment.tags,
        "tools_mentioned": item.enrichment.tools_mentioned,
        "high_signal": item.enrichment.high_signal,
    }
    visual = item.transcript.visual
    if visual is not None:
        # Flat numbers so Dataview can sort reels by pace.
        frontmatter["cuts_per_minute"] = visual.cuts_per_minute
        frontmatter["median_shot_seconds"] = visual.median_shot_seconds
    dumped = yaml.safe_dump(frontmatter, sort_keys=False, allow_unicode=True)
    return f"---\n{dumped}---\n"


def render_visuals(visual: VisualAnalysis, sheet_embed: str | None) -> list[str]:
    lines = ["## Visuals", ""]
    if sheet_embed:
        lines.append(f"![[{sheet_embed}]]")
        if visual.sheet_frame_times:
            times = ", ".join(fmt_time(t) for t in visual.sheet_frame_times)
            lines.append(f"Frames, left to right and top to bottom: {times}")
        lines.append("")
    lines.append("### Editing and pacing")
    lines.append(editing_summary(visual))
    shortest, longest = visual.shortest_shot_seconds, visual.longest_shot_seconds
    lines.append(f"- Shots: {visual.shot_count}, from {shortest:g}s to {longest:g}s")
    if visual.cut_times:
        lines.append("- Cuts at: " + ", ".join(fmt_time(t) for t in visual.cut_times[:40]))
    if visual.loudness_range_lu is not None:
        lines.append(f"- Loudness range: {visual.loudness_range_lu:g} LU")
    if visual.palette:
        lines.append("- Palette: " + " ".join(f"`{c}`" for c in visual.palette))
    lines.append("")
    lines.append("### On-screen text")
    if visual.on_screen_text:
        lines.extend(f"- {fmt_time(i.time_seconds)} {i.text}" for i in visual.on_screen_text)
        if visual.frames_with_text_share is not None:
            share = round(visual.frames_with_text_share * 100)
            lines.append(f"- Text on screen in {share}% of sampled frames")
    elif visual.ocr_backend:
        lines.append("- (none found)")
    else:
        lines.append("- (not read)")
    for note in visual.notes:
        lines.append(f"- Note: {note}")
    lines.append("")
    return lines


def _copy_contact_sheet(settings: Settings, item: ContentItem) -> str | None:
    """Copies the contact sheet into the vault and returns its vault-relative
    path for an embed, or None when there is none. A re-run overwrites it."""
    visual = item.transcript.visual
    if visual is None:
        return None
    rel = Path(settings.visual.attachments_subdir) / f"{item.content_id}.jpg"
    dest = settings.vault_dir / rel
    source = Path(visual.contact_sheet_path) if visual.contact_sheet_path else None
    if source is not None and source.is_file():
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, dest)
        except OSError as exc:  # a locked picture must not cost the whole note
            logger.warning("contact sheet for %s not copied: %s", item.content_id, exc)
    return rel.as_posix() if dest.is_file() else None


def _render_body(item: ContentItem, sheet_embed: str | None = None) -> str:
    enrichment = item.enrichment
    lines: list[str] = [f"# {enrichment.title}", ""]

    lines.append("## Summary")
    lines.append(enrichment.summary)
    lines.append("")

    lines.append("## Key Takeaways")
    if enrichment.key_takeaways:
        lines.extend(f"- {takeaway}" for takeaway in enrichment.key_takeaways)
    else:
        lines.append("- (none extracted)")
    lines.append("")

    lines.append("## Tools Mentioned")
    if enrichment.tools_mentioned:
        lines.extend(f"- {tool}" for tool in enrichment.tools_mentioned)
    else:
        lines.append("- (none mentioned)")
    lines.append("")

    if enrichment.high_signal and enrichment.skill_candidate_reason:
        lines.append("## Skill Candidate")
        lines.append(enrichment.skill_candidate_reason)
        lines.append("")

    if item.transcript.visual is not None:
        lines.extend(render_visuals(item.transcript.visual, sheet_embed))

    lines.append("## Transcript")
    lines.append("")
    lines.append(item.transcript.text)
    lines.append("")

    return "\n".join(lines)


def write_note(settings: Settings, item: ContentItem) -> Path:
    settings.vault_dir.mkdir(parents=True, exist_ok=True)
    path = note_path(settings, item.content_id, item.enrichment.title)
    # English-only vault rule (John, 2026-11-24): strip mojibake, emoji, foreign-script noise.
    sheet_embed = _copy_contact_sheet(settings, item)
    content = english_clean(_render_frontmatter(item) + "\n" + _render_body(item, sheet_embed))
    path.write_text(content, encoding="utf-8")
    return path
