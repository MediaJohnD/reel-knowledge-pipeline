from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from reel_pipeline import topics
from reel_pipeline.config import Settings
from reel_pipeline.models import ItemStatus, QueueSource, StateRecord
from reel_pipeline.queue_manager import QueueManager


@pytest.fixture
def settings(tmp_path):
    settings = Settings(project_root=tmp_path)
    prompts = tmp_path / "config" / "prompts"
    prompts.mkdir(parents=True)
    (prompts / "sort_topics.md").write_text("{{groups}}\n{{subjects}}\n{{saves}}", encoding="utf-8")
    (tmp_path / "config" / "topics.txt").write_text(
        "# mine\nCooking | recipes\nGardening\n", encoding="utf-8"
    )
    settings.vault_dir.mkdir(parents=True, exist_ok=True)
    return settings


def _note(settings, slug, day=1):
    (settings.vault_dir / f"{slug}.md").write_text(
        f"---\ntitle: {slug}\ncontent_id: id-{slug}\n"
        f"created_at: '2026-01-{day:02}T00:00:00+00:00'\ntags:\n- t\n---\n\n"
        f"## Summary\n\nAbout {slug}.\n",
        encoding="utf-8",
    )


def _answers(monkeypatch, by_title):
    """A fake model that answers each numbered line of the prompt from its title."""
    prompts = []

    def call_llm(_settings, prompt, **_kw):
        prompts.append(prompt)
        rows = [line.split(" | ") for line in prompt.splitlines() if line[:1].isdigit()]
        return json.dumps({r[0]: by_title[r[1]] for r in rows if r[1] in by_title})

    monkeypatch.setattr("reel_pipeline.llm_client.call_llm", call_llm)
    return prompts


def _pick(group, subject, ad=False):
    return {"group": group, "subject": subject, "ad": ad}


def _run(settings, **kw):
    line = topics.sort_saves(settings, **kw)
    return line, (settings.vault_dir / topics.NOTE_NAME).read_text(encoding="utf-8")


def test_off_without_a_groups_file(settings):
    (settings.project_root / "config" / "topics.txt").unlink()
    _note(settings, "soup")

    assert "off" in topics.sort_saves(settings)
    assert not (settings.vault_dir / topics.NOTE_NAME).exists()


def test_every_save_is_shown_and_no_other_note_changes(settings, monkeypatch):
    for n, slug in enumerate(["soup-a", "soup-b", "pan-ad", "roses", "chess", "missed"], start=1):
        _note(settings, slug, n)
    before = {p.name: p.read_bytes() for p in settings.vault_dir.glob("*.md")}
    _answers(
        monkeypatch,
        {
            "soup-a": _pick("Cooking", "Soup"),
            "soup-b": _pick("cooking", "soup"),
            "pan-ad": _pick("Cooking (recipes)", "Steel Pan", ad=True),
            "roses": _pick("Gardening", "Roses"),
            "chess": _pick("Board games", "Chess"),
        },
    )

    line, note = _run(settings)

    assert line == "topics: 6 saves, 5 sorted, 1 left"
    assert "- **soup** (2 saves): [[soup-b]], [[soup-a]]" in note
    assert "- [[pan-ad]] (ad, worth a look)" in note
    assert "- [[chess]] (maybe: Board games)" in note
    assert "- [[missed]]" in note.split("## Not sorted yet")[1]
    assert "- [[#Cooking]]: 3" in note
    assert all(note.count(f"[[{slug[:-3]}]]") == 1 for slug in before)
    after = {p.name: p.read_bytes() for p in settings.vault_dir.glob("*.md")}
    after.pop(topics.NOTE_NAME)
    assert after == before


def test_a_borrowed_subject_does_not_stack_different_saves(settings, monkeypatch):
    _note(settings, "tomato-soup")
    _note(settings, "steel-pans")
    pick = _pick("Cooking", "Tomato soup")
    _answers(monkeypatch, {"tomato-soup": pick, "steel-pans": pick})

    _, note = _run(settings)

    assert "- [[tomato-soup]]" in note and "- [[steel-pans]]" in note
    assert "saves):" not in note


def test_repeats_the_model_split_over_groups_stack_in_one(settings, monkeypatch):
    for slug in ["soup-a", "soup-b", "soup-c"]:
        _note(settings, slug)
    _answers(
        monkeypatch,
        {
            "soup-a": _pick("Cooking", "Soup"),
            "soup-b": _pick("Gardening", "Soup"),
            "soup-c": _pick("Gardening", "Soup"),
        },
    )

    _, note = _run(settings)

    assert "(3 saves)" in note.split("## Gardening")[1]
    assert "## Cooking" not in note


def test_a_new_group_appears_once_three_saves_share_it(settings, monkeypatch):
    names = ["chess", "go", "risk"]
    for slug in names:
        _note(settings, slug)
    _answers(monkeypatch, {s: _pick("Board games", s) for s in names})

    _, note = _run(settings)

    assert "## Board games" in note
    assert "Not sorted yet" not in note


def test_sorted_saves_are_not_asked_about_again(settings, monkeypatch):
    _note(settings, "soup")
    prompts = _answers(
        monkeypatch, {"soup": _pick("Cooking", "Soup"), "soup-2": _pick("Cooking", "Soup")}
    )
    _run(settings)
    _note(settings, "soup-2")

    _, note = _run(settings)

    assert len(prompts) == 2
    assert "| soup |" not in prompts[1]
    assert "Soup" in prompts[1]  # the known subject is offered, so repeats stack
    assert "(2 saves)" in note


def test_a_failed_model_call_keeps_progress_and_still_shows_every_save(settings, monkeypatch):
    monkeypatch.setattr(topics, "_BATCH", 1)
    _note(settings, "a-soup")
    _note(settings, "b-stew")
    calls = []

    def call_llm(*_a, **_kw):
        calls.append(1)
        if len(calls) > 1:
            raise RuntimeError("quota")
        return json.dumps({"1": _pick("Cooking", "Soup")})

    monkeypatch.setattr("reel_pipeline.llm_client.call_llm", call_llm)

    line, note = _run(settings)

    assert "1 sorted, 1 left; a batch failed: quota" in line
    assert "[[a-soup]]" in note and "[[b-stew]]" in note


def test_an_answer_as_a_plain_list_is_read_in_order(settings, monkeypatch):
    _note(settings, "a-soup")
    _note(settings, "b-roses")
    answer = json.dumps([_pick("Cooking", "Soup"), _pick("Gardening", "Roses")])
    monkeypatch.setattr("reel_pipeline.llm_client.call_llm", lambda *_a, **_kw: answer)

    line, _ = _run(settings)

    assert "2 sorted, 0 left" in line


def test_links_with_no_note_are_listed_without_their_query(settings, monkeypatch):
    _answers(monkeypatch, {})
    now = datetime(2026, 1, 2, tzinfo=UTC)
    manager = QueueManager(settings)
    for cid, status in [("x", ItemStatus.FAILED_PERMANENT), ("y", ItemStatus.PENDING)]:
        url = f"https://example.com/{cid}?token=secret"
        manager.update_record(
            StateRecord(
                content_id=cid,
                url=url,
                normalized_url=url,
                source=QueueSource.WEBHOOK,
                status=status,
                added_at=now,
                updated_at=now,
            )
        )

    _, note = _run(settings)

    assert "- 2026-01-02 https://example.com/x (could not be read)" in note
    assert "- 2026-01-02 https://example.com/y (still in the queue)" in note
    assert "secret" not in note


def test_a_link_sent_again_is_counted_and_shown(settings, monkeypatch):
    url = "https://www.youtube.com/watch?v=abcdefghijk"
    manager = QueueManager(settings)
    record = manager.add_url(url, QueueSource.WEBHOOK)
    manager.add_url(url, QueueSource.WEBHOOK)
    manager.queue_file.write_text(url + "\n", encoding="utf-8")
    manager.sync_queue_file_into_state()
    manager.add_url(url, QueueSource.COMMENT_GATE)  # found in a DM, not sent by the owner

    state = QueueManager(settings).load_state()
    assert state[record.content_id].resent == 2

    _note(settings, "soup")
    path = settings.vault_dir / "soup.md"
    path.write_text(
        path.read_text(encoding="utf-8").replace("id-soup", record.content_id), encoding="utf-8"
    )
    _answers(monkeypatch, {"soup": _pick("Cooking", "Soup")})

    _, note = _run(settings)

    assert "- [[soup]] (sent 3 times)" in note
