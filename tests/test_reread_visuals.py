from __future__ import annotations

import importlib.util
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from reel_pipeline.config import Settings
from reel_pipeline.downloader import DownloadError, PostUnavailableError
from reel_pipeline.models import ItemStatus, OnScreenText, QueueSource, StateRecord, VisualAnalysis
from reel_pipeline.queue_manager import QueueManager

_spec = importlib.util.spec_from_file_location(
    "reread_visuals", Path(__file__).parents[1] / "scripts" / "reread_visuals.py"
)
assert _spec and _spec.loader
rv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rv)

NOTE = "---\r\ntitle: T\r\ncontent_id: {cid}\r\n---\r\n# T\r\n\r\n## Summary\r\nold words\r\n\r\n## Transcript\r\n\r\n{said}\r\n\r\n## Review (auto, 2026-01-01)\r\nkept\r\n"  # noqa: E501


GOOD = ["Plan your week in Foobar.io"]
JUNK = [
    "The screen does not show Foobar.io prices",
    "Subscribe to our wonderful newsletter with Foobar.io today",
    "hello there",
]


class Fetcher:
    def __init__(self, error=None):
        self.error, self.asked = error, []

    def download_video(self, url, content_id):
        self.asked.append(url)
        if self.error:
            raise self.error
        return Path("video.mp4")


@pytest.fixture
def settings(tmp_path, monkeypatch):
    s = Settings(project_root=tmp_path)
    s.ensure_directories()
    monkeypatch.setattr(rv, "busy", lambda: "")
    monkeypatch.setattr(rv, "probe_duration", lambda _: 30)
    visual = VisualAnalysis(
        duration_seconds=30,
        on_screen_text=[OnScreenText(time_seconds=2, text="Use Foobar.io to plan your week")],
        ocr_backend="windows",
    )
    monkeypatch.setattr(rv, "analyze_video", lambda *a, **k: visual)
    answer = json.dumps({"names": ["Foobar.io", "MadeUp"], "points": GOOD + JUNK})
    monkeypatch.setattr(rv.llm_client, "call_llm", lambda *a, **k: answer)
    return s


def add(settings, cid, url="https://www.instagram.com/reel/{}/", said="hello there"):
    path = settings.vault_dir / f"{cid}.md"
    path.write_bytes(NOTE.format(cid=cid, said=said).encode())
    when = datetime(2026, 1, 1, tzinfo=UTC)
    url = url.format(cid)
    QueueManager(settings).update_record(
        StateRecord(
            content_id=cid, url=url, normalized_url=url, source=QueueSource.WEBHOOK,
            status=ItemStatus.DONE, added_at=when, updated_at=when, note_path=str(path),
        )
    )  # fmt: skip
    return path


class Instagram(Fetcher):
    """yt-dlp gets nothing for the posts in `states`; the account's own lookup says why."""

    def __init__(self, states, known="there"):
        super().__init__()
        self.states, self.known, self.looked = states, known, []

    def download_video(self, url, content_id):
        if content_id in self.states:
            self.asked.append(url)
            raise DownloadError(f"yt-dlp failed to download video for {url!r}: {EMPTY}")
        return super().download_video(url, content_id)

    def post_state(self, url):
        self.looked.append(url)
        return self.states.get(url.rstrip("/").split("/")[-1], self.known)


EMPTY = (
    "ERROR: [Instagram] x: Instagram sent an empty media response. Check if this post is "
    "accessible in your browser without being logged-in. If it is not, then use --cookies"
)
DAY = [(9, 30), (14, 0), (18, 30)]


def clock_at(monkeypatch, hour, minute):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) if tz else datetime(2026, 12, 31, hour, minute, 1)

    monkeypatch.setattr(rv, "datetime", Clock)


def ledger_of(settings):
    return json.loads(settings.resolve(rv.LEDGER).read_text(encoding="utf-8"))


def seen_before(settings, cid="ok"):
    """A post this script has read, which shows whether lookups work."""
    add(settings, cid)
    go(settings, Fetcher())


def go(settings, fetcher, limit=100):
    return rv.run(settings, fetcher, limit, sleep=lambda _: None)


def test_adds_screen_text_and_keeps_the_rest(settings):
    path = add(settings, "a1")
    before = path.read_bytes().decode()
    assert go(settings, Fetcher())["reread"] == 1
    after = path.read_bytes().decode()
    start, end = before.split("## Transcript")
    assert after.startswith(start) and after.endswith("## Transcript" + end)
    assert "Named on screen: Foobar.io" in after and "MadeUp" not in after
    assert GOOD[0] in after and not any(f"- {j}" in after for j in JUNK)
    assert "\n" not in after.replace("\r\n", "")
    again = Fetcher()
    go(settings, again)
    assert again.asked == []


def test_gone_video_is_marked_and_nothing_removed(settings):
    path = add(settings, "a1")
    assert go(settings, Fetcher(PostUnavailableError("gone")))["gone"] == 1
    text = path.read_text(encoding="utf-8")
    assert rv.GONE in text and "hello there" in text and "old words" in text


def test_refusing_site_is_left_alone(settings):
    for i in range(5):
        add(settings, f"a{i}")
    add(settings, "y1", "https://www.youtube.com/watch?v={}")
    fetcher = Fetcher(DownloadError("login required"))
    go(settings, fetcher)
    assert sum("instagram" in u for u in fetcher.asked) == 2
    again = Fetcher()
    go(settings, again)
    assert not any("instagram" in u for u in again.asked)


def test_daily_cap(settings, monkeypatch):
    monkeypatch.setitem(rv.PACE, "instagram", (2, 0, 0))
    for i in range(4):
        add(settings, f"a{i}")
    assert go(settings, Fetcher())["reread"] == 2
    assert go(settings, Fetcher())["reread"] == 0


def test_waits_while_busy(settings, monkeypatch):
    add(settings, "a1")
    monkeypatch.setattr(rv, "busy", lambda: "a game is running")
    fetcher = Fetcher()
    go(settings, fetcher)
    assert fetcher.asked == []


def test_photo_posts_are_not_videos(settings):
    add(settings, "p1", "https://www.instagram.com/p/{}/", said="[Images 1-3 of 3] This carousel")
    add(settings, "p2", "https://www.instagram.com/p/{}/", said="so today I want to talk")
    state = QueueManager(settings).load_state()
    assert [r.content_id for r in rv.pending(state, {})] == ["p2"]


def test_a_refusing_site_costs_no_video_its_tries(settings):
    for i in range(4):
        add(settings, f"a{i}")
    asked = []
    for _ in range(6):
        fetcher = Fetcher(DownloadError("login required"))
        go(settings, fetcher)
        asked.append(set(fetcher.asked))
        ledger = settings.resolve(rv.LEDGER)
        book = json.loads(ledger.read_text(encoding="utf-8"))
        assert all(i["tries"] == 0 and i["status"] == "retry" for i in book["items"].values())
        book["halted"] = {}
        ledger.write_text(json.dumps(book), encoding="utf-8")
    assert not asked[0] & asked[1]  # the others get their turn


def test_removed_youtube_video_is_gone(settings):
    path = add(settings, "y1", "https://www.youtube.com/watch?v={}")
    assert go(settings, Fetcher(DownloadError("Video unavailable. Removed")))["gone"] == 1
    assert rv.GONE in path.read_text(encoding="utf-8")


def test_local_trouble_stops_the_run(settings, monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("model is down")

    monkeypatch.setattr(rv.llm_client, "call_llm", broken)
    paths = [add(settings, f"a{i}") for i in range(6)]
    assert go(settings, Fetcher())["retry"] == 3
    assert not any("## Visuals" in p.read_text(encoding="utf-8") for p in paths)


def test_note_that_vanishes_does_not_end_the_run(settings, monkeypatch):
    add(settings, "a1")
    add(settings, "a2")
    real, calls = rv.add_section, []

    def once(path, section):
        calls.append(path)
        if len(calls) == 1:
            raise FileNotFoundError(path)
        real(path, section)

    monkeypatch.setattr(rv, "add_section", once)
    assert go(settings, Fetcher(PostUnavailableError("gone"))) == {"retry": 1, "gone": 1}


def test_rate_limit_is_not_a_removed_video(settings):
    paths = [add(settings, f"y{i}", "https://www.youtube.com/watch?v={}") for i in range(4)]
    words = "Video unavailable. This content isn't available, try again later. rate-limited"
    fetcher = Fetcher(DownloadError(words))
    assert go(settings, fetcher) == {"retry": 1}
    assert len(fetcher.asked) == 1
    assert not any("## Visuals" in p.read_text(encoding="utf-8") for p in paths)


def test_giving_up_is_noted_only_when_the_site_was_not_refusing(settings):
    first, second = add(settings, "a1"), add(settings, "a2")
    ledger = settings.resolve(rv.LEDGER)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    book = {"items": {"a1": {"tries": 2}, "a2": {"tries": 0}}, "halted": {}, "days": {}}
    ledger.write_text(json.dumps(book), encoding="utf-8")
    go(settings, Fetcher(DownloadError("login required")))
    assert "## Visuals" not in first.read_text(encoding="utf-8")
    assert "## Visuals" not in second.read_text(encoding="utf-8")
    book["items"]["a2"]["status"] = "gone"
    ledger.write_text(json.dumps(book), encoding="utf-8")
    go(settings, Fetcher(DownloadError("broken stream")))
    assert rv.UNFETCHED in first.read_text(encoding="utf-8")


def test_one_run_is_one_round_of_the_day(settings, monkeypatch):
    monkeypatch.setitem(rv.PACE, "instagram", (5, 0, 0))
    monkeypatch.setitem(rv.ROUND, "instagram", 2)
    for i in range(7):
        add(settings, f"a{i}")
    rounds = [clock_at(monkeypatch, *t) or go(settings, Fetcher())["reread"] for t in DAY]
    assert rounds == [2, 2, 1]
    assert go(settings, Fetcher())["reread"] == 0  # and never past the day's limit


def test_a_later_round_makes_up_a_missed_one(settings, monkeypatch):
    monkeypatch.setitem(rv.PACE, "instagram", (6, 0, 0))
    monkeypatch.setitem(rv.ROUND, "instagram", 2)
    for i in range(9):
        add(settings, f"a{i}")
    clock_at(monkeypatch, 9, 30)
    assert go(settings, Fetcher())["reread"] == 2
    assert go(settings, Fetcher())["reread"] == 0  # the morning's share is used
    clock_at(monkeypatch, 18, 30)  # 14:00 never ran
    assert go(settings, Fetcher())["reread"] == 4
    assert go(settings, Fetcher())["reread"] == 0


def test_wait_carries_on_after_the_game(settings, monkeypatch):
    add(settings, "a1")
    says = iter(["a game is running", "", ""])
    monkeypatch.setattr(rv, "busy", lambda: next(says))
    naps = []
    got = rv.run(settings, Fetcher(), 10, sleep=naps.append, wait=True)
    assert got["reread"] == 1 and 300 in naps


def test_two_runs_never_overlap(settings, monkeypatch, capsys):
    monkeypatch.setattr(rv, "load_settings", lambda: settings)
    monkeypatch.setattr(rv, "run", lambda *a, **k: pytest.fail("started beside another run"))
    path = settings.resolve(rv.LOCK)
    path.parent.mkdir(parents=True, exist_ok=True)
    with rv.FileLock(path):
        rv.main(["--apply"])
    assert "another reread is running" in capsys.readouterr().out


def test_a_run_ends_with_the_day_and_a_killed_fetch_is_counted(settings, monkeypatch):
    for i in range(3):
        add(settings, f"a{i}")
    days = iter([datetime(2026, 12, 27, 23)] * 2 + [datetime(2026, 12, 28)] * 9)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return next(days) if tz is None else datetime.now(tz)

    def killed(*a):
        raise KeyboardInterrupt

    monkeypatch.setattr(rv, "datetime", Clock)
    monkeypatch.setattr(rv, "reread", lambda *a: ("reread", ""))
    assert rv.run(settings, None, 10, sleep=lambda _: None)["reread"] == 1
    days = iter([datetime(2026, 12, 29)] * 9)
    monkeypatch.setattr(rv, "reread", killed)
    with pytest.raises(KeyboardInterrupt):
        rv.run(settings, None, 10, sleep=lambda _: None)
    book = json.loads(settings.resolve(rv.LEDGER).read_text(encoding="utf-8"))
    assert book["days"]["2026-12-29"]["instagram"] == 1


def test_removed_posts_in_a_row_are_gone_and_the_round_carries_on(settings):
    seen_before(settings)
    gone = {f"g{i}": "missing" for i in range(4)}
    paths = [add(settings, cid) for cid in gone]
    add(settings, "a1")
    fetcher = Instagram(gone)
    assert go(settings, fetcher) == {"gone": 4, "reread": 1}
    assert ledger_of(settings)["halted"] == {}
    assert all(rv.GONE in p.read_text(encoding="utf-8") for p in paths)


def test_a_lookup_that_fails_for_every_post_marks_nothing_gone(settings):
    seen_before(settings)
    paths = [add(settings, f"g{i}") for i in range(4)]
    fetcher = Instagram({f"g{i}": "missing" for i in range(4)}, known="missing")
    assert go(settings, fetcher) == {"retry": 2}
    assert "instagram" in ledger_of(settings)["halted"]
    assert not any("## Visuals" in p.read_text(encoding="utf-8") for p in paths)


def test_nothing_is_gone_without_a_known_post_to_compare(settings):
    path = add(settings, "g1")
    fetcher = Instagram({"g1": "missing"})
    assert go(settings, fetcher) == {"retry": 1}
    assert rv.GONE not in path.read_text(encoding="utf-8")


def test_an_empty_answer_nobody_can_explain_is_still_a_refusal(settings):
    seen_before(settings)
    states = {f"g{i}": "unclear" for i in range(4)}
    for cid in states:
        add(settings, cid)
    fetcher = Instagram(states)
    assert go(settings, fetcher) == {"retry": 2}
    book = ledger_of(settings)
    assert "instagram" in book["halted"]
    assert all(i["tries"] == 0 for i in book["items"].values())


def test_a_post_that_is_still_up_is_tried_again_without_a_pause(settings):
    seen_before(settings)
    for cid in ("g1", "g2", "a1"):
        add(settings, cid)
    assert go(settings, Instagram({"g1": "there", "g2": "there"})) == {"retry": 2, "reread": 1}
    book = ledger_of(settings)
    assert book["halted"] == {}
    assert book["items"]["g1"]["tries"] == book["items"]["g2"]["tries"] == 1


def test_posts_that_are_up_but_never_read_pause_the_site(settings):
    seen_before(settings)
    states = {f"g{i}": "there" for i in range(6)}
    for cid in states:
        add(settings, cid)
    assert go(settings, Instagram(states)) == {"retry": 3}
    book = ledger_of(settings)
    assert "instagram" in book["halted"]
    assert all(i["tries"] == 0 for i in book["items"].values())


def test_posts_that_never_give_a_video_do_not_keep_the_job_open(settings):
    seen_before(settings)
    states = {f"g{i}": "there" for i in range(3)}
    paths = [add(settings, cid) for cid in states]
    asked = []
    for _ in range(5):
        fetcher = Instagram(states)
        go(settings, fetcher)
        asked.append(len(fetcher.asked))
        book = ledger_of(settings)
        book["halted"] = {}
        settings.resolve(rv.LEDGER).write_text(json.dumps(book), encoding="utf-8")
    assert asked == [3, 3, 3, 0, 0]
    assert all(rv.UNFETCHED in p.read_text(encoding="utf-8") for p in paths)


@pytest.mark.parametrize(("state", "known"), [("refused", "there"), ("missing", "refused")])
def test_a_refused_lookup_pauses_at_once(settings, state, known):
    seen_before(settings)
    states = {f"g{i}": state for i in range(4)}
    for cid in states:
        add(settings, cid)
    assert go(settings, Instagram(states, known)) == {"retry": 1}
    assert "instagram" in ledger_of(settings)["halted"]


def test_answers_between_refusals_do_not_hide_them(settings):
    seen_before(settings)
    states = {"g1": "unclear", "g2": "there", "g3": "missing", "g4": "unclear", "g5": "there"}
    for cid in states:
        add(settings, cid)
    fetcher = Instagram(states)
    go(settings, fetcher)
    assert len(fetcher.asked) == 4 and "instagram" in ledger_of(settings)["halted"]


def test_a_plain_refusal_is_not_looked_up(settings):
    seen_before(settings)
    for i in range(3):
        add(settings, f"a{i}")
    fetcher = Instagram({})
    fetcher.error = DownloadError("login required")
    assert go(settings, fetcher) == {"retry": 2}
    assert fetcher.looked == [] and "instagram" in ledger_of(settings)["halted"]
