"""Frame, on-screen text and editing analysis (visual_analysis.py), its Visuals
section in the note, and the worker's rule that it never fails an item."""

from __future__ import annotations

import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_worker_flow import CapturingEnricher, build_pipeline, make_settings

from reel_pipeline import visual_analysis as va
from reel_pipeline.config import Settings, VisualConfig
from reel_pipeline.models import (
    ContentItem,
    DownloadResult,
    EnrichmentResult,
    ItemStatus,
    MediaType,
    OnScreenText,
    TranscriptResult,
    VisualAnalysis,
)
from reel_pipeline.obsidian_writer import write_note

HAS_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
needs_ffmpeg = pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg/ffprobe not installed")


def _scores(values: list[float], fps: float = 10.0) -> list[tuple[float, float]]:
    return [(round(i / fps, 2), v) for i, v in enumerate(values)]


# --- cuts ---------------------------------------------------------------------


def test_parse_scene_scores_pairs_each_time_with_its_score():
    log = (
        "[Parsed_metadata_2 @ 0x1] frame:0    pts:0       pts_time:0\n"
        "[Parsed_metadata_2 @ 0x1] lavfi.scene_score=0.000000\n"
        "[Parsed_metadata_2 @ 0x1] frame:1    pts:512     pts_time:0.0333333\n"
        "[Parsed_metadata_2 @ 0x1] lavfi.scene_score=0.512000\n"
        "unrelated line\n"
    )
    assert va.parse_scene_scores(log) == [(0.0, 0.0), (0.0333333, 0.512)]


def test_a_score_over_the_threshold_is_always_a_cut():
    values = [0.0] * 30
    values[15] = 0.6
    assert va.detect_cuts(_scores(values), VisualConfig()) == [1.5]


def test_a_spike_between_similar_shots_counts_even_under_the_threshold():
    values = [0.01] * 40
    values[20] = 0.15  # two shots on the same set: a small but sudden change
    assert va.detect_cuts(_scores(values), VisualConfig()) == [2.0]


def test_steady_motion_is_not_a_cut():
    # A handheld pan: every frame changes a bit, none stands out.
    values = [0.1, 0.12, 0.11, 0.13, 0.12, 0.1, 0.11, 0.12, 0.13, 0.12] * 4
    assert va.detect_cuts(_scores(values), VisualConfig()) == []


def test_cuts_closer_than_the_minimum_shot_count_once():
    values = [0.0] * 30
    values[10] = 0.7
    values[11] = 0.65  # a two-frame flash at 10 fps
    assert va.detect_cuts(_scores(values), VisualConfig()) == [1.0]


def test_shot_stats():
    analysis = VisualAnalysis(duration_seconds=10.0)
    va.apply_shot_stats(analysis, [0.5, 2.0, 9.4])
    assert analysis.cut_times == [0.5, 2.0, 9.4]
    assert analysis.shot_count == 4
    assert analysis.cuts_per_minute == 18.0
    assert analysis.shortest_shot_seconds == 0.5
    assert analysis.longest_shot_seconds == 7.4
    assert analysis.share_shots_under_1s == 0.5
    assert analysis.cuts_in_first_3s == 2


def test_no_cuts_is_one_shot():
    analysis = VisualAnalysis(duration_seconds=8.0)
    va.apply_shot_stats(analysis, [])
    assert (analysis.shot_count, analysis.cuts_per_minute, analysis.median_shot_seconds) == (
        1,
        0.0,
        8.0,
    )


# --- audio and palette ----------------------------------------------------------


def test_audio_log_reads_loudness_and_silence_including_an_unclosed_silence():
    log = (
        "[silencedetect @ 0x1] silence_start: 1\n"
        "[silencedetect @ 0x1] silence_end: 2 | silence_duration: 1\n"
        "[silencedetect @ 0x1] silence_start: 8\n"
        "[Parsed_ebur128_0 @ 0x1] Summary:\n"
        "  Integrated loudness:\n    I:         -14.3 LUFS\n"
        "  Loudness range:\n    LRA:         5.2 LU\n"
    )
    analysis = VisualAnalysis(duration_seconds=10.0)
    va.parse_audio_log(analysis, log)
    assert analysis.loudness_lufs == -14.3
    assert analysis.loudness_range_lu == 5.2
    assert analysis.silence_share == 0.3  # 1s, then 8s to the end


def test_audio_log_without_audio_leaves_audio_fields_empty():
    analysis = VisualAnalysis(duration_seconds=5.0)
    va.parse_audio_log(analysis, "Stream map '0:a' matches no streams.\n")
    assert analysis.loudness_lufs is None
    assert analysis.silence_share is None
    assert analysis.notes == ["No audio track to measure."]


def test_palette_keeps_the_distinct_leading_colours():
    raw = bytes([0, 0, 125, 255, 255, 255, 255, 255, 255]) + bytes([255, 255, 255]) * 253
    assert va.parse_palette(raw, 6) == ["#00007d", "#ffffff"]


# --- on-screen text ----------------------------------------------------------------


def test_merge_ocr_keeps_lines_with_first_time_and_folds_misreads():
    timed = [
        (0.0, "STOP USING CHATGPT\n"),
        (1.0, "ST0P USING CHATGPT\n~ |\n"),  # a misread and junk
        (2.0, "Try Claude Code"),
        (3.0, "Try Claude Code\nx7#"),
        (4.0, ""),
    ]
    items, share = va.merge_ocr(timed)
    assert [(i.time_seconds, i.text) for i in items] == [
        (0.0, "STOP USING CHATGPT"),
        (2.0, "Try Claude Code"),
    ]
    assert share == 0.8


def test_merge_ocr_drops_a_one_frame_fragment_but_keeps_a_one_frame_sentence():
    items, _ = va.merge_ocr([(0.0, "lll Bxq"), (1.0, "Link in bio for the template")])
    assert [i.text for i in items] == ["Link in bio for the template"]


def test_spoken_words_screen_out_misreads():
    """Lines from the Claude Code reel in the desktop trial (2026-12-15)."""
    said = "Most people open Claude Code and say build me this. Ask Claude to explore first."
    timed = [
        (6.0, "Most people open\nO build ne this"),
        (6.5, "bund me this\nresearch Md mt"),
        (7.0, "build me this"),
        (8.0, "Ask Claude to explore"),
    ]
    items, _ = va.merge_ocr(timed, known_text=said)
    assert [i.text for i in items] == ["Most people open", "build me this", "Ask Claude to explore"]


def test_text_that_stays_on_screen_is_kept_even_if_never_said():
    timed = [(t / 2, "Best practices for agentic coding") for t in range(4)]
    timed.append((2.0, "lone fragment here"))
    items, _ = va.merge_ocr(timed, known_text="something else entirely was said")
    assert [i.text for i in items] == ["Best practices for agentic coding"]


def test_word_by_word_caption_keeps_its_fullest_reading_at_its_first_time():
    said = "most people open claude code and say"
    timed = [
        (6.0, "Most people"),
        (6.5, "Most people open"),
        (7.0, "Most people open Claude Code"),
        (12.0, "and say"),
    ]
    items, share = va.merge_ocr(timed, known_text=said)
    assert [(i.time_seconds, i.text) for i in items] == [
        (6.0, "Most people open Claude Code"),
        (12.0, "and say"),
    ]
    assert share == 1.0


def test_ocr_backend_choice(monkeypatch):
    found = {"tesseract": "/usr/bin/tesseract", "powershell": "C:/ps.exe"}
    monkeypatch.setattr(va.shutil, "which", lambda name: found.get(name))
    monkeypatch.setattr(va.sys, "platform", "win32")
    assert va.pick_ocr_backend("auto") == "windows"
    assert va.pick_ocr_backend("tesseract") == "tesseract"
    assert va.pick_ocr_backend("none") is None
    monkeypatch.setattr(va.sys, "platform", "linux")
    assert va.pick_ocr_backend("auto") == "tesseract"
    assert va.pick_ocr_backend("windows") is None
    found.clear()
    assert va.pick_ocr_backend("auto") is None


def test_windows_ocr_output_is_matched_to_frames_by_index(monkeypatch, tmp_path):
    out = '{"i":1,"text":"Second frame"}\nnoise\n{"i":0,"text":"First\\nline two"}\n'
    calls = []

    def fake_run(argv, timeout):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(va, "_run", fake_run)
    frames = tmp_path / "frame"
    texts = va.run_ocr("windows", [frames / "a.png", frames / "b.png"])
    assert texts == ["First\nline two", "Second frame"]
    assert calls[0][0] == "powershell" and calls[0][6].endswith("windows_ocr.ps1")


def test_windows_ocr_gets_its_paths_in_a_file_not_on_the_command_line(monkeypatch, tmp_path):
    """A 63s reel has ~180 frame images; on one command line Windows refused
    them (WinError 206, desktop trial 2026-12-15)."""
    paths = [tmp_path / "frame" / f"{i:03d}-{'x' * 150}.png" for i in range(180)]
    listed: list[str] = []

    def fake_run(argv, timeout):
        assert len(argv) == 8 and argv[7].startswith("listfile=")
        listed.extend(Path(argv[7].removeprefix("listfile=")).read_text("utf-8").splitlines())
        out = "\n".join(f'{{"i":{i},"text":"t{i}"}}' for i in range(len(paths)))
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    monkeypatch.setattr(va, "_run", fake_run)
    texts = va.run_ocr("windows", paths)
    assert listed == [str(p.resolve()) for p in paths]
    assert texts[179] == "t179"
    assert list(tmp_path.glob("*.txt")) == []  # the list file is cleaned up


def test_a_title_read_slightly_differently_shows_once():
    """The leadership reel's title, as read 2 times a second (desktop trial 2)."""
    title = "5 RULES I GIVE MY TEAM SO THEY CAN"
    timed = [(t / 2, title) for t in range(16)]
    timed[3] = (1.5, "5 RUES I GIVE SO THEY CAN")
    timed[5] = (2.5, "5 RUI I GIVE SO CAN")
    timed[7] = (3.5, "5 RULES I GIVE I'. I Y SO T H CAN")
    timed[9] = (4.5, "to make\u00af")
    items, share = va.merge_ocr(timed, known_text="ownership comes first, then make decisions")
    assert [i.text for i in items] == [title]
    assert share == 0.75


def test_a_said_word_shown_big_is_kept():
    timed = [(0.0, "FLAT"), (0.5, "FLAT"), (1.0, "lmao")]
    items, _ = va.merge_ocr(timed, known_text="this shot looks flat")
    assert [i.text for i in items] == ["FLAT"]


def test_a_list_of_sites_is_kept_when_only_the_last_frame_shows_it_whole():
    """Two job board reels (2026-12-24): the speaker says "use this list" and stands in
    front of it. One- and two-word rows were dropped although OCR had read them."""
    covered = "Accounting -> auditfriendly.co\nTech sales job\nVenture capital Icareers.com\nbs.org"
    whole = (
        "Accounting -> auditfriendly.co\nTech sales jobs -> techsalesjobs.org\n"
        "Venture capital -> venturecapitalcareers.com\nJobspresso (jobspresso.co)"
    )
    timed = [(t / 2, covered) for t in range(8)] + [(4.0, whole)]
    for said in ("Stop using LinkedIn. Use this list instead.", None):
        items, _ = va.merge_ocr(timed, known_text=said)
        assert [i.text for i in items] == [
            "Accounting -> auditfriendly.co",
            "Tech sales jobs -> techsalesjobs.org",
            "Venture capital -> venturecapitalcareers.com",
            "Jobspresso (jobspresso.co)",
        ]


def test_similar_rows_of_a_list_are_not_variants_of_one_title():
    timed = [(t / 2, "Design jobs -> woodyjobs.com") for t in range(8)]
    timed.append((4.0, "Design jobs -> woodyjobs.com\nAI jobs -> nextaijobs.com"))
    items, _ = va.merge_ocr(timed, known_text="Use this list instead.")
    assert [i.text for i in items] == ["Design jobs -> woodyjobs.com", "AI jobs -> nextaijobs.com"]


def test_a_spoken_caption_that_starts_like_a_row_is_kept():
    timed = [(0.0, "Remote jobs -> careerhound.io"), (1.0, "A REMOTE JOB")]
    items, _ = va.merge_ocr(timed, known_text="If you want a remote job this year")
    assert [i.text for i in items] == ["Remote jobs -> careerhound.io", "A REMOTE JOB"]


def test_an_impossible_speaking_rate_is_not_shown(tmp_path, monkeypatch):
    monkeypatch.setattr(va, "probe_duration", lambda path: 8.6)
    monkeypatch.setattr(va, "scene_scores", lambda path: [])
    monkeypatch.setattr(va, "dominant_palette", lambda path, colors=6: [])
    monkeypatch.setattr(va, "build_contact_sheet", lambda *a: ([], True))
    monkeypatch.setattr(va.shutil, "which", lambda name: "/usr/bin/" + name)

    def audio(analysis, path):
        analysis.silence_share = 0.1

    monkeypatch.setattr(va, "apply_audio_stats", audio)
    cfg = VisualConfig(ocr_backend="none")
    assert va.analyze_video(tmp_path / "v.mp4", tmp_path / "w", cfg, 405).words_per_minute is None
    assert va.analyze_video(tmp_path / "v.mp4", tmp_path / "w", cfg, 30).words_per_minute == 209


def test_windows_ocr_script_ships_with_the_package():
    assert va._WINDOWS_OCR_SCRIPT.is_file()


def test_enrichment_block_lists_text_then_editing():
    v = VisualAnalysis(
        duration_seconds=30.0,
        cut_times=[3.0],
        cuts_per_minute=2.0,
        median_shot_seconds=15.0,
        on_screen_text=[OnScreenText(time_seconds=65.0, text="Use the /review command")],
    )
    block = va.enrichment_block(v)
    assert block.splitlines()[:3] == [
        "[On-screen text]",
        "1:05 Use the /review command",
        "[Editing]",
    ]
    assert "1 cuts in 0:30 (2 per minute)" in block


# --- real ffmpeg -----------------------------------------------------------------


def _make_clip(path: Path) -> Path:
    """Three flat colour shots (2s, 2s, 2s) with a tone: cuts at 2s and 4s."""
    subprocess.run(  # noqa: S603
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=navy:s=320x568:d=2",
            "-f",
            "lavfi",
            "-i",
            "color=c=darkred:s=320x568:d=2",
            "-f",
            "lavfi",
            "-i",
            "color=c=white:s=320x568:d=2",
            "-f",
            "lavfi",
            "-i",
            "sine=f=440:d=6",
            "-filter_complex",
            "[0:v][1:v][2:v]concat=n=3:v=1:a=0,fps=25,format=yuv420p[v]",
            "-map",
            "[v]",
            "-map",
            "3:a",
            "-shortest",
            str(path),
        ],
        check=True,
        timeout=60,
    )
    return path


@needs_ffmpeg
def test_analyze_video_end_to_end(tmp_path):
    clip = _make_clip(tmp_path / "clip.mp4")
    analysis = va.analyze_video(clip, tmp_path / "work", VisualConfig(ocr_backend="none"), 12)
    assert [round(c) for c in analysis.cut_times] == [2, 4]
    assert analysis.shot_count == 3
    assert analysis.loudness_lufs is not None
    assert analysis.words_per_minute == 120
    assert analysis.palette
    assert analysis.contact_sheet_path and Path(analysis.contact_sheet_path).stat().st_size > 0
    assert len(analysis.sheet_frame_times) == 12
    assert analysis.on_screen_text == [] and analysis.ocr_backend is None


@needs_ffmpeg
@pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract not installed")
def test_on_screen_text_is_read_with_tesseract(tmp_path):
    font = next(
        (
            p
            for p in (
                Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
                Path("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"),
            )
            if p.is_file()
        ),
        None,
    )
    if font is None:
        pytest.skip("no font to draw test text with")
    clip = tmp_path / "text.mp4"
    subprocess.run(  # noqa: S603
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c=black:s=720x1280:d=3,drawtext=fontfile={font}:text='Save this workflow'"
            ":fontsize=64:fontcolor=white:x=(w-tw)/2:y=600",
            "-pix_fmt",
            "yuv420p",
            str(clip),
        ],
        check=True,
        timeout=60,
    )
    analysis = va.analyze_video(clip, tmp_path / "w", VisualConfig(ocr_backend="tesseract"))
    assert [i.text for i in analysis.on_screen_text] == ["Save this workflow"]
    assert analysis.ocr_backend == "tesseract"


@needs_ffmpeg
@pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract not installed")
def test_thin_white_captions_on_a_bright_shot_are_read(tmp_path):
    """The camera-tips reel in the desktop trial lost these: thin white text
    with a faint outline over a bright room. The white-text pass reads them."""
    font = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
    if not font.is_file():
        pytest.skip("no font to draw test text with")
    clip = tmp_path / "bright.mp4"
    caption = (
        f"drawtext=fontfile={font}:text='{{}}':fontsize=44:fontcolor=white:borderw=1"
        ":bordercolor=0x505050:x=(w-tw)/2:y={}"
    )
    subprocess.run(  # noqa: S603
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=720x1280:d=2,boxblur=6,eq=brightness=0.3:contrast=0.6,"
            + caption.format("This shot is on the", 820)
            + ","
            + caption.format("same plane.", 880),
            "-pix_fmt",
            "yuv420p",
            str(clip),
        ],
        check=True,
        timeout=60,
    )
    said = "this shot is on the same plane"
    on = va.analyze_video(clip, tmp_path / "on", VisualConfig(ocr_backend="tesseract"), 7, said)
    off = va.analyze_video(
        clip,
        tmp_path / "off",
        VisualConfig(ocr_backend="tesseract", ocr_white_text_pass=False),
        7,
        said,
    )
    read = " ".join(i.text.lower() for i in on.on_screen_text)
    assert "is on the" in read and "plane" in read
    assert len(on.on_screen_text) > len(off.on_screen_text)


# --- note ----------------------------------------------------------------------------


def _item(tmp_path: Path, visual: VisualAnalysis | None) -> ContentItem:
    return ContentItem(
        content_id="abc123",
        source_url="https://www.youtube.com/watch?v=abc123",
        created_at=datetime(2026, 12, 14, tzinfo=UTC),
        transcript=TranscriptResult(
            content_id="abc123", text="spoken words", backend="fake", visual=visual
        ),
        enrichment=EnrichmentResult(title="Fast Cuts", summary="S."),
    )


def test_note_gets_a_visuals_section_and_the_sheet_in_the_vault(tmp_path):
    sheet = tmp_path / "sheet.jpg"
    sheet.write_bytes(b"jpg")
    visual = VisualAnalysis(
        duration_seconds=20.0,
        cut_times=[1.0, 2.5],
        shot_count=3,
        cuts_per_minute=6.0,
        median_shot_seconds=1.5,
        on_screen_text=[OnScreenText(time_seconds=1.0, text="Step one")],
        frames_with_text_share=0.25,
        ocr_backend="windows",
        contact_sheet_path=str(sheet),
        sheet_frame_times=[0.0, 10.0],
        palette=["#000000"],
    )
    settings = Settings(project_root=tmp_path)
    text = write_note(settings, _item(tmp_path, visual)).read_text(encoding="utf-8")
    assert (settings.vault_dir / "_attachments/reel-frames/abc123.jpg").read_bytes() == b"jpg"
    assert "![[_attachments/reel-frames/abc123.jpg]]" in text
    assert "Frames, left to right and top to bottom: 0:00, 0:10" in text
    assert "- 0:01 Step one" in text
    assert "- Cuts at: 0:01, 0:02" in text
    assert "cuts_per_minute: 6.0" in text
    assert text.index("## Visuals") < text.index("## Transcript")


def test_note_without_visuals_is_unchanged(tmp_path):
    text = write_note(Settings(project_root=tmp_path), _item(tmp_path, None)).read_text(
        encoding="utf-8"
    )
    assert "## Visuals" not in text and "cuts_per_minute" not in text


def test_note_says_when_no_ocr_engine_was_there(tmp_path):
    visual = VisualAnalysis(duration_seconds=5.0, notes=["On-screen text skipped: no engine."])
    text = write_note(Settings(project_root=tmp_path), _item(tmp_path, visual)).read_text(
        encoding="utf-8"
    )
    assert "- (not read)" in text and "- Note: On-screen text skipped: no engine." in text
    assert "![[" not in text


# --- worker --------------------------------------------------------------------------


class VideoDownloader:
    """Returns a real file; optionally audio only, with a separate video fetch."""

    def __init__(self, media: Path, video: Path | None = None):
        self.media, self.video = media, video
        self.video_calls: list[str] = []

    def download(self, url: str, content_id: str) -> DownloadResult:
        return DownloadResult(
            content_id=content_id,
            media_type=MediaType.VIDEO,
            media_paths=[str(self.media)],
            platform="youtube",
            duration_seconds=6.0,
        )

    def download_video(self, url: str, content_id: str) -> Path:
        self.video_calls.append(url)
        assert self.video is not None
        return self.video


def _note_text(record) -> str:
    assert record.note_path is not None
    return Path(record.note_path).read_text(encoding="utf-8")


def _run_one(tmp_path, downloader, visual: VisualConfig | None = None):
    settings = make_settings(tmp_path)
    if visual is not None:
        settings.visual = visual
    enricher = CapturingEnricher()
    pipeline = build_pipeline(settings, downloader, enricher=enricher)
    pipeline.queue_manager.queue_file.write_text(
        "https://www.youtube.com/watch?v=vis1\n", encoding="utf-8"
    )
    pipeline.run_once()
    record = next(iter(pipeline.queue_manager.load_state().values()))
    return record, enricher


@needs_ffmpeg
def test_worker_adds_visuals_to_note_and_enrichment(tmp_path):
    clip = _make_clip(tmp_path / "clip.mp4")
    record, enricher = _run_one(tmp_path, VideoDownloader(clip), VisualConfig(ocr_backend="none"))
    assert record.status is ItemStatus.DONE
    note = _note_text(record)
    assert "## Visuals" in note and "2 cuts in 0:06" in note
    assert "[Editing]" in enricher.transcripts[0].text
    assert "[Editing]" not in note.split("## Transcript")[1]


@needs_ffmpeg
def test_worker_fetches_a_video_copy_when_the_download_was_audio_only(tmp_path):
    clip = _make_clip(tmp_path / "clip.mp4")
    audio = tmp_path / "audio.m4a"
    audio.write_bytes(b"not really audio")
    downloader = VideoDownloader(audio, video=clip)
    record, _ = _run_one(tmp_path, downloader, VisualConfig(ocr_backend="none"))
    assert downloader.video_calls == ["https://www.youtube.com/watch?v=vis1"]
    assert "## Visuals" in _note_text(record)


def test_worker_skips_visuals_when_turned_off(tmp_path):
    audio = tmp_path / "audio.m4a"
    audio.write_bytes(b"x")
    downloader = VideoDownloader(audio, video=tmp_path / "unused.mp4")
    record, _ = _run_one(tmp_path, downloader, VisualConfig(enabled=False))
    assert downloader.video_calls == []
    assert record.status is ItemStatus.DONE


def test_worker_skips_videos_longer_than_the_limit(tmp_path):
    audio = tmp_path / "audio.m4a"
    audio.write_bytes(b"x")
    downloader = VideoDownloader(audio, video=tmp_path / "unused.mp4")
    record, _ = _run_one(tmp_path, downloader, VisualConfig(max_duration_seconds=5))
    assert downloader.video_calls == []


def test_a_failed_analysis_never_fails_the_item(tmp_path, monkeypatch):
    clip = tmp_path / "broken.mp4"
    clip.write_bytes(b"not a video")

    def boom(*args, **kwargs):
        raise va.VisualAnalysisError("ffprobe could not read broken.mp4")

    monkeypatch.setattr("reel_pipeline.worker.analyze_video", boom)
    record, enricher = _run_one(tmp_path, VideoDownloader(clip))
    assert record.status is ItemStatus.DONE
    assert "## Visuals" not in _note_text(record)
    assert "[Editing]" not in enricher.transcripts[0].text


@pytest.mark.skipif(sys.platform != "win32", reason="Windows OCR needs Windows")
def test_windows_ocr_runs_on_a_real_frame(tmp_path):  # pragma: no cover - Windows only
    if not HAS_FFMPEG:
        pytest.skip("ffmpeg not installed")
    frame = tmp_path / "f.png"
    subprocess.run(  # noqa: S603
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=720x400:d=1,drawtext=text='Hello Windows OCR'"
            ":fontsize=64:fontcolor=white:x=40:y=150",
            "-frames:v",
            "1",
            str(frame),
        ],
        check=True,
        timeout=60,
    )
    assert "Hello" in va.run_ocr("windows", [frame])[0]


def test_a_contact_sheet_that_cannot_be_copied_does_not_cost_the_note(tmp_path, monkeypatch):
    sheet = tmp_path / "sheet.jpg"
    sheet.write_bytes(b"jpg")
    visual = VisualAnalysis(duration_seconds=5, contact_sheet_path=str(sheet))

    def locked(*_a, **_k):
        raise PermissionError("in use")

    monkeypatch.setattr("reel_pipeline.obsidian_writer.shutil.copyfile", locked)
    text = write_note(Settings(project_root=tmp_path), _item(tmp_path, visual)).read_text(
        encoding="utf-8"
    )

    assert "## Visuals" in text and "![[" not in text


def test_a_video_of_unknown_length_over_the_limit_is_not_analyzed(tmp_path, monkeypatch):
    from reel_pipeline.models import TranscriptResult
    from reel_pipeline.worker import WorkerPipeline

    ran = []
    monkeypatch.setattr("reel_pipeline.worker.probe_duration", lambda _p: 99999.0)
    monkeypatch.setattr("reel_pipeline.worker.analyze_video", lambda *a, **k: ran.append(1))
    transcript = TranscriptResult(content_id="c", text="hi", backend="t")
    pipeline = WorkerPipeline.__new__(WorkerPipeline)
    pipeline.settings = Settings(project_root=tmp_path)

    result = pipeline._add_visual_analysis("c", transcript, [tmp_path / "v.mp4"], None, None, 1)

    assert result is transcript and not ran


def test_a_leftover_video_copy_is_not_a_second_clip_on_resume(tmp_path, monkeypatch):
    from reel_pipeline.worker import WorkerPipeline

    monkeypatch.setattr("reel_pipeline.worker._video_has_audio_stream", lambda _p: True)
    pipeline = WorkerPipeline.__new__(WorkerPipeline)
    pipeline.settings = Settings(project_root=tmp_path)
    folder = pipeline.settings.tmp_dir / "c"
    folder.mkdir(parents=True)
    (folder / "audio.m4a").write_bytes(b"a")
    (folder / "video.mp4").write_bytes(b"v")

    cached = pipeline._cached_download_result("c")

    assert cached and [Path(p).name for p in cached.media_paths] == ["audio.m4a"]
