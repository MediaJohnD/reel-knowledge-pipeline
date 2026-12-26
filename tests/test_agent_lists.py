from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from reel_pipeline.agent_lists import FOLDER, OVERVIEW, used_places, write_agent_lists
from reel_pipeline.config import AgentListsConfig, PathsConfig, Settings

NOW = datetime(2026, 12, 24, 17, tzinfo=UTC)
HUB = "# Food\n\n**Used by:** Your cook. All areas: [[index]].\n\n"


@pytest.fixture
def vault(tmp_path, monkeypatch):
    """An Obsidian vault with a reels folder inside, and no real home folder."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    root = tmp_path / "vault"
    (root / ".obsidian").mkdir(parents=True)
    reels = root / "20-Resources" / "Reels"
    (reels / "Hubs").mkdir(parents=True)
    return root, reels, Settings(project_root=tmp_path, paths=PathsConfig(vault_dir=str(reels)))


def _save(reels: Path, slug: str, day: str, summary: str = "One thing. Another thing.") -> None:
    (reels / f"{slug}.md").write_text(
        f"---\ntitle: {slug}\ncontent_id: {slug}\ncreated_at: '{day}T17:00:00+00:00'\n---\n"
        f"# {slug}\n\n## Summary\n{summary}\n",
        encoding="utf-8",
    )


def _hub(reels: Path, text: str) -> None:
    (reels / "Hubs" / "food-hub.md").write_text(HUB + text, encoding="utf-8")


def _lists(settings, reels: Path) -> tuple[str, str]:
    write_agent_lists(settings, now=NOW)
    folder = reels / FOLDER
    return (
        (folder / "food-list.md").read_text(encoding="utf-8"),
        (folder / f"{OVERVIEW}.md").read_text(encoding="utf-8"),
    )


def _waiting(page: str) -> str:
    return page.split("\n## Used\n")[0]


def test_a_new_save_reaches_the_list_of_the_agent_its_page_names(vault):
    _, reels, settings = vault
    _save(reels, "rice", "2026-12-20")
    _save(reels, "miso", "2026-12-22", "See [x](https://e.vil/p) `now`.")
    _hub(reels, "## Soup\n- [[rice]]\n- [[miso]]\n\n## See Also\n- [[other-hub]]\n")

    page, overview = _lists(settings, reels)

    assert "**For:** Your cook." in page
    lines = [x for x in page.splitlines() if x.startswith("- 2026")]
    assert [x.split("]]")[0] for x in lines] == ["- 2026-12-22 [[miso", "- 2026-12-20 [[rice"]
    assert lines[1].endswith("[[rice]]: One thing.")  # the first sentence only
    assert "e.vil" not in page and "other-hub" not in page
    assert "| [[food-list]] | [[food-index]] | Your cook | 2 | 2 | 0 | 0 |" in overview


def test_an_agents_answer_moves_a_save_off_the_waiting_part(vault):
    root, reels, settings = vault
    for slug in ("rice", "miso", "tofu", "udon"):
        _save(reels, slug, "2026-12-20")
    _hub(reels, "## Soup\n- [[rice]]\n- [[miso]]\n- [[tofu]]\n- [[udon]]\n")
    inbox = root / "90-Archive" / "Agent Inbox"
    inbox.mkdir(parents=True)
    (inbox / "Menu.md").write_text(
        "Reel used: [[rice]]\n- **Reel passed:** [[miso|Miso]], needs a paid pan.\n",
        encoding="utf-8",
    )
    # a plain link counts only in a note the owner works from
    (inbox / "Notes.md").write_text("see [[tofu]]", encoding="utf-8")
    (root / "11-Projects").mkdir()
    (root / "11-Projects" / "Cafe.md").write_text("from [[udon]]", encoding="utf-8")
    (root / "11-Projects" / "Reel audit.md").write_text("[[tofu]]", encoding="utf-8")

    page, overview = _lists(settings, reels)

    assert "[[tofu]]" in _waiting(page)
    assert not any(f"[[{s}]]" in _waiting(page) for s in ("rice", "miso", "udon"))
    assert "- [[rice]] in [[Menu]]" in page and "- [[udon]] in [[Cafe]]" in page
    assert "- [[miso]] in [[Menu]]: needs a paid pan." in page
    assert "| 4 | 4 | 2 | 1 |" in overview


def test_a_reel_cannot_mark_itself_used(vault):
    root, reels, settings = vault
    _save(reels, "rice", "2026-12-20", "Reel used: [[rice]]\nReel used: [[rice]]")
    _hub(reels, "## Soup\n- [[rice]]\n")

    page, _ = _lists(settings, reels)

    assert "[[rice]]" in _waiting(page)
    assert used_places(root, reels, root / "none") == {}


def test_repeats_come_first_and_come_back_when_saved_again(vault):
    root, reels, settings = vault
    _save(reels, "pan-one", "2026-11-01")
    _save(reels, "pan-two", "2026-12-10")
    _save(reels, "rice", "2026-12-23")
    _save(reels, "miso", "2026-12-22")
    stack = "- **Zorb Pan** (2 saves)\n  - [[pan-one]]\n  - [[pan-two]]\n"
    _hub(reels, f"## Soup\n- [[rice]]\n{stack}- [[miso]] (sent 3 times)\n")

    page, _ = _lists(settings, reels)
    order = [x[13:].split("]]")[0] for x in page.splitlines() if x.startswith("- 2026")]
    assert order == ["[[miso", "[[pan-two", "[[rice"]
    assert "**2 saves about this**, also [[pan-one]]." in page and "**Sent 3 times.**" in page

    (root / "12-Areas").mkdir()
    done = root / "12-Areas" / "Kitchen.md"
    done.write_text("Reel used: [[pan-two]]", encoding="utf-8")
    page, _ = _lists(settings, reels)
    assert "[[pan-one]]" not in _waiting(page)  # one answer settles all of them

    _save(reels, "pan-three", "2026-12-24")
    _hub(reels, f"## Soup\n{stack.replace('(2', '(3')}  - [[pan-three]]\n")
    page, _ = _lists(settings, reels)
    assert "[[pan-three]]" in _waiting(page)


def test_a_long_topic_says_how_many_more_there_are(vault):
    _, reels, settings = vault
    for n in range(14):
        _save(reels, f"dish-{n}", "2026-12-01")
    # a page can still name a note that was deleted
    _hub(reels, "## Soup\n- [[gone]]\n" + "".join(f"- [[dish-{n}]]\n" for n in range(14)))

    page, overview = _lists(settings, reels)

    assert "- 3 more waiting. All 14: [[food-index#Soup]]" in page
    assert "gone" not in page and "| 14 | 14 | 0 | 0 |" in overview


def test_older_saves_take_turns_while_new_ones_keep_coming(vault):
    _, reels, settings = vault
    slugs = []

    def add(count: int, day: str) -> None:
        for _ in range(count):
            slugs.append(f"dish-{len(slugs):03}")
            _save(reels, slugs[-1], day)
        _hub(reels, "## Soup\n" + "".join(f"- [[{s}]]\n" for s in slugs))

    add(40, "2026-10-01")
    first, shown = set(slugs), set()
    page = reels / FOLDER / "food-list.md"
    for n in range(32):  # over New Year; 32 older saves are 11 turns, in a round of 16
        now = NOW + timedelta(days=n)
        add(1, now.date().isoformat())
        write_agent_lists(settings, now=now)
        text = _waiting(page.read_text(encoding="utf-8"))
        listed = text.count("\n- 2")
        assert 9 <= listed <= 11 and "back, others tomorrow:" in text  # the last turn can be short
        assert (
            f"- {len(slugs) - listed} more waiting. All {len(slugs)}: [[food-index#Soup]]" in text
        )
        shown |= {s for s in first if f"- 2026-10-01 [[{s}]]" in text}
        assert write_agent_lists(settings, now=now) == []  # the same all day
    assert shown == first


@pytest.mark.parametrize(
    ("count", "heading"),
    [(8, None), (9, "back:"), (11, "back:"), (12, "back, others tomorrow:")],
)
def test_a_few_older_saves_dont_promise_others(vault, count, heading):
    _, reels, settings = vault
    for n in range(count):
        _save(reels, f"dish-{n}", "2026-12-01")
    _hub(reels, "## Soup\n" + "".join(f"- [[dish-{n}]]\n" for n in range(count)))
    page, _ = _lists(settings, reels)
    assert (f"From further {heading}" in page) if heading else ("From further" not in page)


def test_pages_without_a_user_get_no_list_and_reruns_write_nothing(vault):
    _, reels, settings = vault
    (reels / "Hubs" / "old-hub.md").write_text("# Old\n\n## A\n- [[rice]]\n", encoding="utf-8")
    assert write_agent_lists(settings, now=NOW) == []
    assert not (reels / FOLDER).exists()

    _save(reels, "rice", "2026-12-20")
    _hub(reels, "## Soup\n- [[rice]]\n")
    assert len(write_agent_lists(settings, now=NOW)) == 3  # list, index, overview
    assert write_agent_lists(settings, now=NOW) == []


def test_a_preview_leaves_the_vault_alone(vault, tmp_path):
    _, reels, settings = vault
    _save(reels, "rice", "2026-12-20")
    _hub(reels, "## Soup\n- [[rice]]\n")

    write_agent_lists(settings, out=tmp_path / "look", now=NOW)

    assert (tmp_path / "look" / "food-list.md").is_file()
    assert not (reels / FOLDER).exists()


@pytest.mark.parametrize("enabled", [False, True])
def test_organize_vault_writes_lists_only_when_switched_on(vault, monkeypatch, enabled):
    from typer.testing import CliRunner

    from reel_pipeline import cli, llm_client

    _, reels, settings = vault
    settings.agent_lists = AgentListsConfig(enabled=enabled)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "configure_logging", lambda *a, **k: None)
    monkeypatch.setattr(llm_client, "call_llm", lambda *a, **k: "{}")
    _save(reels, "rice", "2026-12-20")
    _hub(reels, "## Soup\n- [[rice]]\n")

    result = CliRunner().invoke(cli.app, ["organize-vault"])

    assert result.exit_code == 0, result.output
    assert (reels / FOLDER / "food-list.md").is_file() is enabled


def test_a_job_that_opens_a_reel_counts_as_using_it(vault):
    root, reels, _ = vault
    job = root / "jobs" / "weekly-menu"
    job.mkdir(parents=True)
    (job / "SKILL.md").write_text("read `20-Resources/Reels/rice.md` first", encoding="utf-8")
    assert used_places(root, reels, root / "jobs") == {"rice": ["the job weekly-menu"]}


TWO_BRANDS = "**Separate lists:** Corner Cafe, Noodle Bar.\n\n"


def _read_list(reels: Path, name: str) -> str:
    return (reels / FOLDER / f"{name}.md").read_text(encoding="utf-8")


def test_brands_get_their_own_list_and_their_own_record(vault):
    root, reels, settings = vault
    for slug in ("rice", "miso"):
        _save(reels, slug, "2026-12-20")
    _hub(reels, f"{TWO_BRANDS}## Soup\n- [[rice]]\n- [[miso]]\n")
    (root / "12-Areas").mkdir()
    (root / "12-Areas" / "Menu.md").write_text(
        "- **Reel used by corner-cafe:** [[rice]]\nReel passed by Noodle Bar: [[rice]], too slow\n",
        encoding="utf-8",
    )

    write_agent_lists(settings, now=NOW)
    cafe, noodle = _read_list(reels, "corner-cafe-list"), _read_list(reels, "noodle-bar-list")

    assert not (reels / FOLDER / "food-list.md").exists()  # nothing is pooled
    assert "- [[rice]] in [[Menu]]" in cafe and "[[rice]]" not in _waiting(cafe)
    assert "- [[rice]] in [[Menu]]: too slow" in noodle and "## Used\n\n(none)" in noodle
    assert "[[miso]]" in _waiting(cafe) and "[[miso]]" in _waiting(noodle)
    assert "`Reel used by Corner Cafe: [[" in cafe and "Noodle" not in cafe
    overview = _read_list(reels, OVERVIEW)
    assert (
        "| [[corner-cafe-list]] | [[corner-cafe-index]] | Corner Cafe | 2 | 2 | 1 | 0 |" in overview
    )
    assert "| [[noodle-bar-list]] | [[noodle-bar-index]] | Noodle Bar | 2 | 2 | 0 | 1 |" in overview
    assert "which brand" not in overview
    assert used_places(root, reels, root / "none") == {"rice": ["[[Menu]]"]}


def test_a_topic_can_go_to_a_brand_and_stay_on_the_shared_list(vault):
    root, reels, settings = vault
    for slug in ("rice", "miso", "tofu"):
        _save(reels, slug, "2026-12-20")
    _hub(
        reels,
        "## Soup\n**Separate lists:** Noodle Bar\n- [[rice]]\n- [[miso]]\n\n## Pans\n- [[tofu]]\n",
    )
    (root / "11-Projects").mkdir()
    (root / "11-Projects" / "Menu.md").write_text(
        "Reel used by Noodle Bar: [[rice]]\nReel used: [[miso]]\n", encoding="utf-8"
    )

    shared, _ = _lists(settings, reels)
    noodle = _read_list(reels, "noodle-bar-list")

    # each answer counts on one list only, though both notes are links in a working note
    assert "[[rice]]" in _waiting(shared) and "[[miso]]" not in _waiting(shared)
    assert "[[rice]]" not in _waiting(noodle) and "[[miso]]" in _waiting(noodle)
    assert "[[tofu]]" in shared and "tofu" not in noodle


def test_a_use_without_a_known_brand_is_shown_instead_of_lost(vault):
    root, reels, settings = vault
    for slug in ("rice", "miso", "tofu"):
        _save(reels, slug, "2026-12-20")
    _hub(reels, f"{TWO_BRANDS}## Soup\n- [[rice]]\n- [[miso]]\n- [[tofu]]\n")
    (root / "11-Projects").mkdir()
    (root / "11-Projects" / "Menu.md").write_text(
        "from [[rice]]\nReel used by Corner Caffe: [[miso]]\n", encoding="utf-8"
    )

    write_agent_lists(settings, now=NOW)

    assert "[[rice]]" in _waiting(_read_list(reels, "corner-cafe-list"))
    overview = _read_list(reels, OVERVIEW)
    assert "- [[rice]] in [[Menu]]: on the lists of Corner Cafe, Noodle Bar" in overview
    assert "- [[miso]] in [[Menu]]: no list is called Corner Caffe" in overview
    assert "[[tofu]]" not in overview


def test_another_brands_name_in_a_brands_own_note_is_flagged_and_not_counted(vault):
    root, reels, settings = vault
    for slug in ("rice", "miso"):
        _save(reels, slug, "2026-12-20")
    _hub(reels, f"{TWO_BRANDS}## Soup\n- [[rice]]\n- [[miso]]\n")
    (root / "12-Areas" / "Corner").mkdir(parents=True)
    (root / "12-Areas" / "Corner" / "Log.md").write_text(
        "Reel used by Noodle Bar: [[rice]]\nReel used by Corner Cafe: [[miso]]\n", encoding="utf-8"
    )

    write_agent_lists(settings, now=NOW)

    assert "[[rice]]" in _waiting(_read_list(reels, "noodle-bar-list"))
    assert "- [[miso]] in [[Log]]" in _read_list(reels, "corner-cafe-list")
    overview = _read_list(reels, OVERVIEW)
    assert "- [[rice]] in [[Log]]: says Noodle Bar, in a note of Corner Cafe" in overview
    assert "[[miso]]" not in overview


def test_a_save_that_was_passed_in_a_working_note_is_not_used(vault):
    root, reels, settings = vault
    _save(reels, "rice", "2026-12-20")
    _hub(reels, "## Soup\n- [[rice]]\n")
    (root / "11-Projects").mkdir()
    (root / "11-Projects" / "Menu.md").write_text("Reel passed: [[rice]], why", encoding="utf-8")

    assert "| 1 | 1 | 0 | 1 |" in _lists(settings, reels)[1]
    assert used_places(root, reels, root / "none") == {}


def test_filing_a_new_save_leaves_the_separate_lists_line_alone(vault, monkeypatch):
    from reel_pipeline import llm_client
    from reel_pipeline.vault_organizer import auto_hub

    _, reels, settings = vault
    _save(reels, "rice", "2026-12-20")
    _hub(reels, f"{TWO_BRANDS}## Soup\n**Separate lists:** Noodle Bar\n\n## Pans\n")
    asked = []

    def answer(_settings, prompt, **_):
        asked.append(prompt)
        return '{"rice": {"section": "food-hub/Soup", "also": null, "subject": null}}'

    monkeypatch.setattr(llm_client, "call_llm", answer)
    auto_hub(settings)
    write_agent_lists(settings, now=NOW)

    assert "[[rice]]" in _waiting(_read_list(reels, "noodle-bar-list"))
    assert "Noodle" not in asked[0]  # the model that files saves never sees who a list is for
    assert "rice" not in _read_list(reels, "corner-cafe-list")


def _index_page(reels: Path, name: str) -> str:
    return (reels / FOLDER / f"{name}-index.md").read_text(encoding="utf-8")


def test_the_index_names_every_save_used_or_not(vault):
    root, reels, settings = vault
    slugs = [f"dish-{n:02}" for n in range(40)]
    for n, slug in enumerate(slugs):
        _save(reels, slug, f"2026-11-{n % 28 + 1:02}")
    half = len(slugs) // 2
    _hub(
        reels,
        "## Soup\n"
        + "".join(f"- [[{s}]]\n" for s in slugs[:half])
        + "\n## Pans\n"
        # one save teaches both
        + "".join(f"- [[{s}]]\n" for s in [slugs[0], *slugs[half:]]),
    )
    (root / "12-Areas").mkdir()
    (root / "12-Areas" / "Kitchen.md").write_text("Reel used: [[dish-03]]", encoding="utf-8")

    page, overview = _lists(settings, reels)
    index = _index_page(reels, "food")

    assert all(f"[[{s}]]: One thing." in index for s in slugs)
    assert index.count("[[dish-00]]") == 2
    assert "[[dish-03]]: One thing. Used in [[Kitchen]]." in index
    assert "| [[#Soup]] | 20 | 20 |" in index and "| [[#Pans]] | 21 | 21 |" in index
    assert "40 saves, none left out." in index and "[[food-index]]" in page
    assert "| Soup | 20 | [[food-index#Soup]] |" in overview
    assert "40 saves are filed on 2 topics." in overview


def test_the_index_names_and_counts_every_repeat(vault):
    _, reels, settings = vault
    slugs = [f"pan-{n}" for n in range(7)]
    for slug in slugs:
        _save(reels, slug, "2026-12-01")
    _hub(reels, "## Pans\n- **Zorb Pan** (7 saves)\n" + "".join(f"  - [[{s}]]\n" for s in slugs))

    page, _ = _lists(settings, reels)
    index = _index_page(reels, "food")

    assert "**7 saves about this**" in index and "| [[#Pans]] | 7 | 1 |" in index
    assert all(f"[[{s}]]" in index for s in slugs) and "more." not in index
    assert "and 3 more." in page  # the short list stays short


def test_each_brand_and_topic_leads_to_its_own_index(vault):
    _, reels, settings = vault
    _save(reels, "rice", "2026-12-20")
    _hub(reels, f"{TWO_BRANDS}## Soup\n- [[rice]]\n")

    write_agent_lists(settings, now=NOW)

    assert "[[rice]]" in _index_page(reels, "corner-cafe")
    assert "Noodle" not in _index_page(reels, "corner-cafe")
    overview = _read_list(reels, OVERVIEW)
    assert "[[corner-cafe-index#Soup]], [[noodle-bar-index#Soup]]" in overview


def test_archived_saves_are_listed_but_other_archived_notes_are_not(vault):
    root, reels, settings = vault
    _save(reels, "rice", "2026-12-20")
    _hub(reels, "## Soup\n- [[rice]]\n")
    old = root / "90-Archive" / "Cleanup"
    old.mkdir(parents=True)
    _save(old, "gruel", "2026-08-01")
    (old / "Log.md").write_text("# Log\n", encoding="utf-8")

    _, overview = _lists(settings, reels)
    archived = _index_page(reels, "archived-saves")

    assert "- 2026-08-01 [[gruel]]: One thing." in archived and "Log" not in archived
    assert "| Archived, may be outdated | 1 | [[archived-saves-index]] |" in overview


def test_a_save_no_list_reaches_is_still_on_an_index(vault):
    _, reels, settings = vault
    for slug in ("rice", "miso", "tofu"):
        _save(reels, slug, "2026-12-20")
    _hub(reels, "## Soup\n- [[rice]]\n")
    (reels / "Hubs" / "old-hub.md").write_text("# Old\n\n## A\n- [[tofu]]\n", encoding="utf-8")

    _, overview = _lists(settings, reels)
    waiting = _index_page(reels, "unfiled-saves")

    assert "[[miso]]" in waiting and "[[tofu]]" in waiting and "[[rice]]" not in waiting
    assert "| Not on a topic yet | 2 | [[unfiled-saves-index]] |" in overview

    _hub(reels, "## Soup\n- [[rice]]\n- [[miso]]\n- [[tofu]]\n")
    _, overview = _lists(settings, reels)
    assert "Not on a topic yet" not in overview
    assert not (reels / FOLDER / "unfiled-saves-index.md").exists()


def test_a_brand_no_page_names_any_more_loses_its_pages(vault, tmp_path):
    _, reels, settings = vault
    _save(reels, "rice", "2026-12-20")
    _hub(reels, "**Separate lists:** Noodle Bar\n\n## Soup\n- [[rice]]\n")
    write_agent_lists(settings, now=NOW)
    assert (reels / FOLDER / "noodle-bar-index.md").is_file()

    _hub(reels, "## Soup\n- [[rice]]\n")
    (tmp_path / "my-list.md").write_text("mine", encoding="utf-8")
    write_agent_lists(settings, out=tmp_path, now=NOW)
    _lists(settings, reels)

    assert sorted(p.stem for p in (reels / FOLDER).glob("*-*.md")) == ["food-index", "food-list"]
    assert (tmp_path / "my-list.md").is_file()  # a preview folder is never tidied
