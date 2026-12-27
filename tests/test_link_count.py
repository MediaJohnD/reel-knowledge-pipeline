from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from reel_pipeline.config import Settings
from reel_pipeline.link_count import FOLDER, NOTE, RECEIVED, RESULT, account_for_links, why
from reel_pipeline.models import ItemStatus, QueueSource, StateRecord
from reel_pipeline.queue_manager import QueueManager

NOW = datetime(2026, 1, 10, tzinfo=UTC)


@pytest.fixture
def settings(tmp_path):
    s = Settings(project_root=tmp_path)
    s.ensure_directories()
    (s.vault_dir / "Hubs").mkdir(parents=True)
    return s


def add(
    settings,
    cid,
    url,
    status,
    error=None,
    note=None,
    note_id=None,
    day=8,
    source=QueueSource.WEBHOOK,
):
    path = settings.vault_dir / f"{note}.md" if note else None
    if path and note_id:
        path.write_text(f"---\ntitle: {note}\ncontent_id: {note_id}\n---\nx\n", encoding="utf-8")
    when = datetime(2026, 1, day, tzinfo=UTC)
    QueueManager(settings).update_record(
        StateRecord(
            content_id=cid,
            url=url,
            normalized_url=url,
            source=source,
            status=status,
            added_at=when,
            updated_at=when,
            error=error,
            note_path=str(path) if path else None,
        )
    )


def total(settings):
    return json.loads(settings.resolve(RESULT).read_text(encoding="utf-8"))["total"]


def stubs(settings):
    return sorted((settings.vault_dir / FOLDER).glob("*.md"))


def test_every_link_has_exactly_one_outcome(settings):
    done, bad = ItemStatus.DONE, ItemStatus.FAILED_PERMANENT
    add(settings, "a1", "https://a.test/one", done, note="one", note_id="a1")
    add(settings, "a2", "https://a.test/two", done, note="one")  # merged into the first
    add(settings, "a3", "https://a.test/gone", done, note="deleted")  # its note was removed
    add(settings, "a4", "https://a.test/ai-ring", bad, error="returned HTTP 403")
    add(settings, "a5", "https://a.test/later", ItemStatus.FAILED, error="HTTP 500")
    add(settings, "a6", "Image", ItemStatus.BLOCKED, error="not a valid URL")
    add(settings, "a7", "https://example.com/x", done)
    account_for_links(settings, NOW)
    t = total(settings)
    assert t == {
        "received": 5, "filed": 2, "own_note": 1, "covered": 1,
        "not_read": 1, "waiting": 1, "lost": 1,
    }  # fmt: skip
    assert len(stubs(settings)) == 2
    text = (settings.vault_dir / NOTE).read_text(encoding="utf-8")
    assert "the site blocks automated reading" in text and "no longer in the vault" in text


def test_purged_record_is_still_accounted_for(settings):
    add(settings, "a1", "https://a.test/one", ItemStatus.FAILED, error="x")
    account_for_links(settings, NOW)
    QueueManager(settings).mutate_state(lambda state: state.clear())
    account_for_links(settings, NOW)
    assert total(settings)["received"] == 1 and total(settings)["not_read"] == 1


def test_private_tokens_stay_out_of_the_vault(settings):
    url = "https://a.test/p?mcp_token=SECRET1"
    add(settings, "a1", url, ItemStatus.FAILED_PERMANENT, error=f"page {url} returned HTTP 404")
    account_for_links(settings, NOW)
    written = "".join(p.read_text(encoding="utf-8") for p in settings.vault_dir.rglob("*.md"))
    assert "SECRET1" not in written and "the page is gone" in written
    assert "SECRET1" not in settings.resolve(RECEIVED).read_text(encoding="utf-8")


def test_second_run_changes_nothing(settings):
    add(settings, "a1", "https://a.test/one", ItemStatus.FAILED_PERMANENT, error="HTTP 403")
    account_for_links(settings, NOW)
    before = stubs(settings)[0].read_bytes()
    assert len(account_for_links(settings, NOW)) == 1  # only the totals line
    assert [p.read_bytes() for p in stubs(settings)] == [before]


def test_real_note_replaces_the_placeholder(settings):
    add(settings, "a1", "https://a.test/one", ItemStatus.FAILED_PERMANENT, error="HTTP 403")
    account_for_links(settings, NOW)
    stem = stubs(settings)[0].stem
    hub = settings.vault_dir / "Hubs" / "x-hub.md"
    hub.write_text(
        f"## T\n\n- [[{stem}]]\n- [[keep]]\n- **S** (2 saves)\n  - [[{stem}]]\n", encoding="utf-8"
    )
    add(settings, "a1", "https://a.test/one", ItemStatus.DONE, note="real", note_id="a1")
    account_for_links(settings, NOW)
    assert not stubs(settings) and total(settings)["filed"] == 1
    expected = "## T\n\n- [[keep]]\n- **S** (2 saves)\n  - [[real]]\n"
    assert hub.read_text(encoding="utf-8") == expected


def test_damaged_list_is_not_overwritten(settings):
    add(settings, "a1", "https://a.test/one", ItemStatus.DONE)
    path = settings.resolve(RECEIVED)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{broken", encoding="utf-8")
    with pytest.raises(ValueError):
        account_for_links(settings, NOW)
    assert path.read_text(encoding="utf-8") == "{broken"


def test_week_counts_only_recent_links(settings):
    add(settings, "a1", "https://a.test/old", ItemStatus.DONE, note="o", note_id="a1", day=1)
    add(settings, "a2", "https://a.test/new", ItemStatus.DONE, note="n", note_id="a2", day=9)
    account_for_links(settings, NOW)
    result = json.loads(settings.resolve(RESULT).read_text(encoding="utf-8"))
    assert (result["total"]["received"], result["week"]["received"]) == (2, 1)


def test_reasons():
    assert "Marketplace" in why("Unsupported URL: https://www.facebook.com/marketplace/item/1/")
    assert why("odd") == "the download failed" and why(None) == "no record of why"


@pytest.mark.parametrize(
    "url",
    [
        "https://a.test/p?X-Amz-Signature=HUSH&client_secret=HUSH",
        "https://user:HUSH@a.test/p",
    ],
)
def test_private_links_keep_only_site_and_path(settings, url):
    add(settings, "a1", url, ItemStatus.FAILED_PERMANENT, error="x")
    account_for_links(settings, NOW)
    files = [*settings.vault_dir.rglob("*.md"), *settings.resolve("data/review").glob("*.json")]
    text = "".join(p.read_text(encoding="utf-8") for p in files)
    assert "HUSH" not in text and "a.test/p" in text


def test_someone_elses_note_does_not_count_as_filed(settings):
    add(settings, "a1", "https://a.test/one", ItemStatus.DONE, note="one", note_id="unrelated")
    (settings.vault_dir / "one.md").write_text("no frontmatter", encoding="utf-8")
    account_for_links(settings, NOW)
    assert total(settings)["lost"] == 1


def test_dm_links_are_counted_apart(settings):
    bad, dm = ItemStatus.FAILED_PERMANENT, QueueSource.COMMENT_GATE
    add(settings, "a1", "https://a.test/one", bad, error="HTTP 403", source=dm)
    account_for_links(settings, NOW)
    result = json.loads(settings.resolve(RESULT).read_text(encoding="utf-8"))
    assert result["total"]["received"] == 0 and result["dm"]["not_read"] == 1
    assert len(stubs(settings)) == 1


def test_placeholder_the_owner_wrote_in_is_kept(settings):
    add(settings, "a1", "https://a.test/one", ItemStatus.FAILED_PERMANENT, error="HTTP 403")
    account_for_links(settings, NOW)
    path = stubs(settings)[0]
    path.write_text(path.read_text(encoding="utf-8") + "my own words\n", encoding="utf-8")
    add(settings, "a1", "https://a.test/one", ItemStatus.DONE, note="real", note_id="a1")
    account_for_links(settings, NOW)
    assert "my own words" in path.read_text(encoding="utf-8")


def test_moved_placeholder_is_not_written_twice(settings):
    add(settings, "a1", "https://a.test/one", ItemStatus.FAILED_PERMANENT, error="HTTP 403")
    account_for_links(settings, NOW)
    path = stubs(settings)[0]
    path.rename(settings.vault_dir / path.name)
    account_for_links(settings, NOW)
    assert not stubs(settings)


def test_failed_screenshot_is_counted(settings):
    add(settings, "a1", "share:image/a1", ItemStatus.FAILED_PERMANENT, error="x")
    account_for_links(settings, NOW)
    assert total(settings)["not_read"] == 1


def test_link_matched_by_hand_is_covered(settings):
    add(settings, "a1", "https://a.test/one", ItemStatus.FAILED_PERMANENT, error="HTTP 403")
    add(settings, "a2", "https://b.test/two", ItemStatus.DONE, note="same-news", note_id="a2")
    account_for_links(settings, NOW)
    path = settings.resolve(RECEIVED)
    known = json.loads(path.read_text(encoding="utf-8"))
    known["a1"]["covered_by"] = "same-news"
    path.write_text(json.dumps(known), encoding="utf-8")
    account_for_links(settings, NOW)
    assert total(settings)["covered"] == 1 and not stubs(settings)


def test_placeholder_with_odd_characters_is_still_replaced(settings):
    url = "https://a.test/it\u2019s-\u4e2d"
    add(settings, "a1", url, ItemStatus.FAILED_PERMANENT, error="HTTP 403")
    account_for_links(settings, NOW)
    assert len(stubs(settings)) == 1
    add(settings, "a1", url, ItemStatus.DONE, note="real", note_id="a1")
    account_for_links(settings, NOW)
    assert not stubs(settings)
