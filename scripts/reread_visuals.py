"""Read the on-screen text of videos saved before that step existed, and add it to their notes.

Owner's request, 2026-12-27: reread every older video. Only adds to a note: its text, filing and
links stay as they are. A video that is gone gets one line saying so. Progress is in
data/review/reread.json, so a run can stop anywhere and the next one carries on.

It asks Instagram and Facebook with the owner's own sign-in, so it goes slowly: a daily cap and a
random gap per site, and a site that starts refusing is left alone for a day. A removed Instagram
post looks like a refusal at first, so it is looked up before the site is blamed. It does nothing
while a game or another job holds the graphics card. Instagram is 120 a day in three rounds of 40
(owner, 2026-12-27); run-reread.bat starts the rounds, and a second run never starts beside one.

  python scripts/reread_visuals.py                 what is left, nothing fetched
  python scripts/reread_visuals.py --apply [--limit N] [--minutes N] [--wait]
"""

from __future__ import annotations

import argparse
import json
import random
import re
import shutil
import sys
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from datetime import time as clock
from pathlib import Path

from filelock import FileLock, Timeout

from reel_pipeline import llm_client
from reel_pipeline.comment_gate import atomic_write
from reel_pipeline.config import load_settings
from reel_pipeline.downloader import NoMediaError, PostUnavailableError, get_downloader, is_refusal
from reel_pipeline.models import (
    ContentItem,
    EnrichmentResult,
    ItemStatus,
    TranscriptResult,
    VisualAnalysis,
)
from reel_pipeline.obsidian_writer import _copy_contact_sheet, read_frontmatter, render_visuals
from reel_pipeline.queue_manager import QueueManager
from reel_pipeline.text_clean import english_clean
from reel_pipeline.visual_analysis import analyze_video, probe_duration

LEDGER = "data/review/reread.json"
GAME_MARKER = Path.home() / ".claude" / "cache" / "game-mode-active.json"
# site: (videos a day, shortest and longest gap in seconds)
PACE = {
    "instagram": (120, 45, 120),
    "facebook": (20, 45, 120),
    "youtube": (40, 15, 40),
    "linkedin": (5, 45, 120),
}
OTHER = (20, 15, 40)
ROUND = {"instagram": 40}  # each round's share of the day; a later one makes up what was missed
ROUND_TIMES = (clock(9, 30), clock(14, 0), clock(18, 30))  # as in the "Reel Reread" task
RUN_SECONDS = 75 * 60  # unless --minutes says otherwise
LOCK = "data/review/reread.lock"
MAX_TRIES = 3
MAX_LOCAL = 5
MAX_UNREAD = 3  # posts that are up but give no video, with none read between them
HALT = timedelta(hours=20)  # so the next nightly run may try again
GONE = "Video no longer available, on-screen text not read."
UNFETCHED = "On-screen text could not be read."
_LIMIT_RE = re.compile(r"\b429\b|rate.?limit|try again later|challenge|checkpoint", re.I)
# yt-dlp says this for a removed post, and its advice after it ("logged-in") reads as a refusal
_EMPTY_RE = re.compile(r"sent an empty media response", re.I)
_GONE_RE = re.compile(
    r"HTTP Error 4(?:04|10)|video unavailable|private video|has been removed|no longer available"
    r"|account .{0,40}terminated",
    re.I,
)
FINISHED = {"reread", "gone", "no video", "failed"}
# a "/p/" link is a photo post unless its transcript is speech
_PICTURES = re.compile(
    r"\b(?:images?|photos?|slides?|carousel|screenshots?|graphic|infographic)\b", re.I
)
_PROMPT = """Below are a saved video's note and the text that was on screen in the video.
List what the screen shows that the note does not have: names of tools, sites, books, places or
people, items of a list, steps, prices, dates, commands. Use only the on-screen text and skip a
garbled line. Write each point as the fact itself ("Taxes and fees are around $70"), never about
the screen, the text or the note, and never say what is missing. Respond with only JSON:
{{"names": ["..."], "points": ["one short sentence", ...]}},
at most 12 of each, both empty when the note already has everything.

NOTE:
{note}

ON-SCREEN TEXT:
{screen}
"""


class LocalError(RuntimeError):
    """The video was fetched, and reading it failed on this computer."""


def _plain(exc: Exception) -> str:
    return re.sub(r"https?://\S+", "<link>", f"{type(exc).__name__}: {exc}")[:200]


def site_of(url: str) -> str:
    host = re.sub(r"^https?://", "", url).split("/")[0].lower()
    for name, words in (("instagram", "instagram"), ("facebook", "facebook|fb.watch"),
                        ("youtube", "youtu"), ("linkedin", "linkedin")):  # fmt: skip
        if re.search(words, host):
            return name
    return host


def pending(state, done) -> list:
    """Older video notes with no Visuals section: the least asked for first, then the newest."""
    out = []
    for r in state.values():
        if r.status != ItemStatus.DONE or r.content_kind != "media" or not r.note_path:
            continue
        if r.url.startswith("share:") or done.get(r.content_id, {}).get("status") in FINISHED:
            continue
        path = Path(r.note_path)
        if not path.is_file() or (read_frontmatter(path) or {}).get("content_id") != r.content_id:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if re.search(r"(?m)^## Visuals", text):
            continue
        said = text.split("## Transcript")[-1].strip()[:400]
        if "/p/" in r.url and _PICTURES.search(said):
            continue  # its pictures were read when it was saved
        out.append(r)
    asked = {cid: entry.get("asked", 0) for cid, entry in done.items()}
    return sorted(out, key=lambda r: (asked.get(r.content_id, 0), -r.added_at.timestamp()))


def add_section(path: Path, section: str) -> None:
    """Put the section before the transcript. Everything already in the note stays as it is."""
    raw = path.read_bytes().decode("utf-8")
    if re.search(r"(?m)^## Visuals", raw):
        return
    eol = "\r\n" if "\r\n" in raw else "\n"
    section = english_clean(section).strip().replace("\r\n", "\n").replace("\n", eol)
    spot = re.search(r"(?m)^## Transcript", raw)
    at = spot.start() if spot else len(raw)
    fresh = f"{raw[:at]}{'' if spot else eol * 2}{section}{eol * 2}{raw[at:]}"
    temp = path.with_suffix(".md.tmp")
    temp.write_bytes(fresh.encode("utf-8"))
    temp.replace(path)


_ABOUT = re.compile(r"\b(?:on-?screen|the screen|the note|garbled|is shown|not mentioned)\b", re.I)


def _squash(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def news(settings, note: str, visual: VisualAnalysis) -> list[str]:
    """What only the screen showed. Each name must really be in the on-screen text and not in
    the note, so a model can't add one of its own."""
    screen = "\n".join(i.text for i in visual.on_screen_text)
    if len(screen) < 20:
        return []
    raw = llm_client.call_llm(
        settings,
        _PROMPT.format(note=note[:6000], screen=screen[:9000]),
        model=settings.enrichment.model,
        max_tokens=1200,
        json_mode=True,
        local_only=True,
    )
    found = re.search(r"\{.*\}", raw, re.S)
    got = json.loads(found[0]) if found else {}
    shown, known = _squash(screen), _squash(note)
    names = [
        n for n in got.get("names") or []
        if isinstance(n, str) and "@" not in n and len(_squash(n)) > 2 and _squash(n) in shown
        and _squash(n) not in known
    ]  # fmt: skip
    points = []
    for p in got.get("points") or []:
        words = re.findall(r"[a-z0-9$]{3,}", p.lower()) if isinstance(p, str) else []
        on_screen = [w for w in words if _squash(w) in shown]
        if (
            words
            and not _ABOUT.search(p)
            and len(on_screen) * 2 >= len(words)
            and any(_squash(w) not in known for w in on_screen)
        ):
            points.append(" ".join(p.split()))
    lines = [f"- Named on screen: {', '.join(dict.fromkeys(names))}"] if names else []
    return lines + [f"- {p[:240]}" for p in points[:12] if p]


def reread(settings, downloader, record) -> tuple[str, str]:
    """-> (status, detail). Raises what the download raises."""
    cid, path = record.content_id, Path(record.note_path)
    work = settings.tmp_dir / cid
    ours = not work.exists()
    try:
        video = downloader.download_video(record.url, cid)
        try:
            return _read(settings, record, path, work, video)
        except Exception as exc:
            raise LocalError(_plain(exc)) from exc
    finally:
        if ours:
            shutil.rmtree(work, ignore_errors=True)


def _read(settings, record, path: Path, work: Path, video: Path) -> tuple[str, str]:
    cid = record.content_id
    # The nightly job skips videos over 10 minutes; here every one is read, with more frames.
    length = probe_duration(video)
    cfg = settings.visual.model_copy(
        update={"ocr_max_frames": max(settings.visual.ocr_max_frames, min(360, int(length / 5)))}
    )
    note = path.read_text(encoding="utf-8", errors="ignore")
    said = note.split("## Transcript")[-1]
    visual = analyze_video(video, work / "visual", cfg, None, known_text=said)
    if visual.ocr_backend is None:
        raise RuntimeError("; ".join(visual.notes) or "on-screen text was not read")
    front = read_frontmatter(path) or {}
    item = ContentItem(
        content_id=cid,
        source_url=record.url,
        created_at=record.added_at,
        transcript=TranscriptResult(content_id=cid, text="", backend="reread", visual=visual),
        enrichment=EnrichmentResult(title=str(front.get("title") or path.stem), summary=""),
    )
    only = news(settings, note, visual)
    lines = render_visuals(visual, _copy_contact_sheet(settings, item))
    if only:
        lines += ["### Only on screen", *only, ""]
    lines.append(f"Read again for its on-screen text on {datetime.now():%Y-%m-%d}.")
    add_section(path, "\n".join(lines))
    return "reread", f"{len(visual.on_screen_text)} lines, {len(only)} new"


def allowed(site: str, at: clock) -> int:
    """How many videos of the site may have been asked for by this time of day."""
    cap = PACE.get(site, OTHER)[0]
    if site not in ROUND:
        return cap
    return min(cap, ROUND[site] * max(1, sum(t <= at for t in ROUND_TIMES)))


def looked_up(downloader, url: str, items, state, nap) -> str:
    """What the account's own lookup says of a post yt-dlp got nothing for. "missing" counts
    only while a post read before still loads; else Instagram or the lookup is the trouble."""
    nap()
    says = downloader.post_state(url)
    if says != "missing":
        return says
    read = [
        (entry["at"], state[cid].url)
        for cid, entry in items.items()
        if entry.get("status") == "reread" and entry.get("site") == "instagram" and cid in state
    ]
    if not read:
        return "unclear"
    nap()
    known = downloader.post_state(max(read)[1])
    return {"there": says, "refused": known}.get(known, "unclear")


def busy() -> str:
    if GAME_MARKER.exists():
        return "a game is running"
    try:
        llm_client._require_free_gpu("http://127.0.0.1")
    except llm_client.GpuLeaseHeldError as exc:
        return f"the graphics card is held by {exc.holder}"
    return ""


def note_failures(state, items) -> None:
    """Say so in the note of a video given up on. At the end of a run, since a site that turns
    out to be refusing gives its videos their tries back."""
    for cid, entry in items.items():
        if entry.get("status") == "failed" and cid in state:
            try:
                add_section(Path(state[cid].note_path or "?"), f"## Visuals\n\n{UNFETCHED}")
            except OSError:
                continue  # moved meanwhile: the next run writes it


def run(
    settings, downloader, limit, sleep=time.sleep, now=lambda: datetime.now(UTC), wait=False
) -> Counter:
    path = settings.resolve(LEDGER)
    book = (
        json.loads(path.read_text(encoding="utf-8"))
        if path.is_file()
        else {"items": {}, "halted": {}, "days": {}}
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    count: Counter = Counter()
    streak: dict[str, list] = {}
    unread: dict[str, list] = {}
    last: dict[str, float] = {}
    local = 0  # failures on this computer in a row
    queue = QueueManager(settings)
    started, local_start = now(), datetime.now()
    today = f"{local_start:%Y-%m-%d}"
    used = book["days"].setdefault(today, {})
    todo: dict[str, list] = {}
    for r in pending(queue.load_state(), book["items"]):
        todo.setdefault(site_of(r.url), []).append(r)
    while any(todo.values()) and sum(count.values()) < limit:
        if local >= 3:
            print("stopped: reading keeps failing on this computer")
            break
        if (now() - started).total_seconds() > RUN_SECONDS:
            print("paused: time is up for this run")
            break
        if f"{datetime.now():%Y-%m-%d}" != today:  # the daily counts start over in a new run
            print("paused: the day is over")
            break
        if why := busy():
            print(f"paused: {why}", flush=True)
            if not wait:
                break
            sleep(300)
            continue
        for site in list(todo):
            halted = book["halted"].get(site)
            full = used.get(site, 0) >= allowed(site, local_start.time())
            if full or (halted and now() < datetime.fromisoformat(halted)):
                del todo[site]
        open_sites = [s for s, rows in todo.items() if rows]
        if not open_sites:
            break
        site = min(open_sites, key=lambda s: last.get(s, 0))
        _, low, high = PACE.get(site, OTHER)
        if site in last:
            sleep(max(0, last[site] + random.uniform(low, high) - time.monotonic()))
        record = todo[site].pop(0)
        record = queue.load_state().get(record.content_id, record)  # its note may have moved
        entry = book["items"].setdefault(record.content_id, {"tries": 0})
        entry["asked"] = entry.get("asked", 0) + 1
        streak.setdefault(site, [])
        used[site] = used.get(site, 0) + 1  # saved now, so a killed run counts too
        atomic_write(path, json.dumps(book, ensure_ascii=False, indent=1))
        try:
            status, detail = reread(settings, downloader, record)
            streak[site], unread[site], local = [], [], 0
        except LocalError as exc:  # this computer's fault, not the video's
            entry["local"] = entry.get("local", 0) + 1
            status, detail = "failed" if entry["local"] >= MAX_LOCAL else "retry", _plain(exc)
            local += 1
        except NoMediaError:
            status, detail = "no video", "the post has no video"
        except Exception as exc:  # noqa: BLE001 - one video must not stop the rest
            local, detail = 0, _plain(exc)
            limited = bool(_LIMIT_RE.search(str(exc).replace(record.url, "")))
            post = ""
            if site == "instagram" and not limited and _EMPTY_RE.search(str(exc)):
                post = looked_up(
                    downloader, record.url, book["items"], queue.load_state(),
                    lambda: sleep(random.uniform(10, 20)),
                )  # fmt: skip
            limited = limited or post == "refused"
            if post == "missing":
                status, detail = "gone", "Instagram has no such post"
            elif isinstance(exc, PostUnavailableError) or (_GONE_RE.search(detail) and not limited):
                status = "gone"
            else:
                entry["tries"] += 1
                status = "failed" if entry["tries"] >= MAX_TRIES else "retry"
                if post == "there":
                    detail = "the post is up, but yt-dlp got no video from it"
                    entry["up"] = entry.get("up", 0) + 1  # kept through a pause, so it ends
                    unread.setdefault(site, []).append(entry)
                    refusing = len(unread[site]) >= MAX_UNREAD
                elif refusing := limited or is_refusal(exc, record.url):
                    streak[site].append(entry)
                    refusing = limited or len(streak[site]) >= 2
                # Instagram words a removed post like a refusal, so it takes two in a row
                if refusing:
                    for refused in streak[site] + unread.get(site, []):
                        refused["tries"] -= 1  # the site's no says nothing about the video
                        refused["status"] = "retry"
                    status = "retry"
                    book["halted"][site] = (now() + HALT).isoformat()
                    print(f"{site} is refusing, left alone until tomorrow")
                for seen in unread.get(site, []):
                    if seen.get("up", 0) >= MAX_TRIES:
                        seen["status"] = "failed"
                if entry.get("up", 0) >= MAX_TRIES:
                    status = "failed"
            if status == "gone":
                try:
                    add_section(Path(record.note_path), f"## Visuals\n\n{GONE}")
                except OSError as gone:  # moved meanwhile: tomorrow's run finds it again
                    status, detail = "retry", _plain(gone)
        last[site] = time.monotonic()
        entry.update(status=status, detail=detail, at=now().isoformat(), site=site)
        count[status] += 1
        atomic_write(path, json.dumps(book, ensure_ascii=False, indent=1))
        print(f"{status}: {Path(record.note_path).stem[:70]} ({detail})", flush=True)
    note_failures(queue.load_state(), book["items"])
    return count


def main(argv: list[str]) -> None:
    global RUN_SECONDS
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--limit", type=int, default=1000)
    ap.add_argument("--minutes", type=int, default=RUN_SECONDS // 60)
    ap.add_argument("--wait", action="store_true", help="wait while a game or another job runs")
    args = ap.parse_args(argv)
    settings = load_settings()
    if args.apply:
        RUN_SECONDS = args.minutes * 60
        lock = FileLock(settings.resolve(LOCK))
        try:
            with lock.acquire(timeout=0):
                got = run(settings, get_downloader(settings), args.limit, wait=args.wait)
        except Timeout:
            print("another reread is running, so this one did not start")
            return
        print("this run:", dict(got))
    path = settings.resolve(LEDGER)
    items = json.loads(path.read_text(encoding="utf-8"))["items"] if path.is_file() else {}
    left = pending(QueueManager(settings).load_state(), items)
    print("so far:", dict(Counter(i["status"] for i in items.values() if "status" in i)))
    print(f"left: {len(left)}", dict(Counter(site_of(r.url) for r in left)))


if __name__ == "__main__":
    main(sys.argv[1:])
