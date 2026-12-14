from __future__ import annotations

from datetime import UTC, datetime

import yaml

from reel_pipeline.config import Settings
from reel_pipeline.models import ContentItem, EnrichmentResult, TranscriptResult
from reel_pipeline.obsidian_writer import note_filename, note_path, slugify, write_note


def make_item(content_id="abc123", title="How To Build A Thing") -> ContentItem:
    return ContentItem(
        content_id=content_id,
        source_url="https://www.youtube.com/watch?v=abc123",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        transcript=TranscriptResult(
            content_id=content_id, text="full transcript text here", backend="fake"
        ),
        enrichment=EnrichmentResult(
            title=title,
            summary="A short summary.",
            tags=["howto", "building"],
            tools_mentioned=["Widget"],
            key_takeaways=["Do the thing", "Then do the other thing"],
            high_signal=True,
            skill_candidate_reason="Teaches a repeatable build process.",
        ),
    )


def test_read_frontmatter_tolerates_unquoted_colon_in_report_title(tmp_path):
    from reel_pipeline.obsidian_writer import read_frontmatter

    note = tmp_path / "weekly-report.md"
    original = "---\ntitle: Weekly reel report: what to use this week\n---\nReport body\n"
    note.write_text(original, encoding="utf-8")

    assert read_frontmatter(note) is None
    assert note.read_text(encoding="utf-8") == original


def test_note_frontmatter_strips_auth_tokens_from_source_url(tmp_path):
    """The vault is git-committed and pushed nightly, so a share/auth token in
    source_url leaves the machine - a real ManyChat JWT did."""
    settings = Settings(project_root=tmp_path)
    item = make_item()
    item.source_url = "https://app.manychat.com/flowPlayerPage?share_hash=abc&mcp_token=eyJ.a.b"

    raw = write_note(settings, item).read_text(encoding="utf-8")

    assert "mcp_token" not in raw
    frontmatter = yaml.safe_load(raw.split("---\n")[1])
    assert frontmatter["source_url"] == "https://app.manychat.com/flowPlayerPage?share_hash=abc"


def test_slugify_produces_url_safe_lowercase():
    assert slugify("How To Build A Thing!") == "how-to-build-a-thing"


def test_filename_is_the_title_slug_with_no_content_id_prefix(tmp_path):
    name1 = note_filename(tmp_path, "abc123", "How To Build A Thing")
    name2 = note_filename(tmp_path, "abc123", "How To Build A Thing")
    assert name1 == name2 == "how-to-build-a-thing.md"


def test_filename_disambiguates_slug_collision_between_different_content_ids(tmp_path):
    write_note(Settings(project_root=tmp_path), make_item(content_id="aaa111", title="Same Title"))

    name = note_filename(tmp_path / "data" / "notes", "bbb222", "Same Title")

    assert name == "same-title-2.md"


def test_filename_reuses_own_file_on_reprocessing_same_content_id(tmp_path):
    settings = Settings(project_root=tmp_path)
    write_note(settings, make_item(content_id="abc123", title="Same Title"))

    name = note_filename(settings.vault_dir, "abc123", "Same Title")

    assert name == "same-title.md"


def test_write_note_creates_file_with_required_frontmatter_fields(tmp_path):
    settings = Settings(project_root=tmp_path)
    item = make_item()

    path = write_note(settings, item)

    assert path.exists()
    assert path == note_path(settings, item.content_id, item.enrichment.title)

    raw = path.read_text(encoding="utf-8")
    assert raw.startswith("---\n")
    frontmatter_block = raw.split("---\n")[1]
    frontmatter = yaml.safe_load(frontmatter_block)

    assert frontmatter["title"] == item.enrichment.title
    assert frontmatter["source_url"] == "https://youtube.com/watch?v=abc123"
    assert frontmatter["content_id"] == item.content_id
    assert frontmatter["created_at"] == item.created_at.isoformat()
    assert frontmatter["tags"] == item.enrichment.tags
    assert frontmatter["tools_mentioned"] == item.enrichment.tools_mentioned

    assert item.enrichment.summary in raw
    assert "Do the thing" in raw
    assert "full transcript text here" in raw


def test_write_note_is_idempotent_and_overwrites_same_path(tmp_path):
    settings = Settings(project_root=tmp_path)
    item = make_item()

    first_path = write_note(settings, item)
    second_path = write_note(settings, item)

    assert first_path == second_path
    matching_files = list(settings.vault_dir.glob(f"{slugify(item.enrichment.title)}*.md"))
    assert len(matching_files) == 1


def test_note_is_written_in_plain_english(tmp_path):
    settings = Settings(project_root=tmp_path)
    item = make_item(title="3D‑Printed Desk 🚀")
    item.transcript.text = "Great ✅ 中文 tool"
    raw = write_note(settings, item).read_text(encoding="utf-8")
    assert "3D-Printed Desk" in raw
    assert "Great tool" in raw
    assert "‑" not in raw and "🚀" not in raw and "中" not in raw
