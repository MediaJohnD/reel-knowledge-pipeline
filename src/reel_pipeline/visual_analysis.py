"""Frame, on-screen text and editing analysis for video reels.

The transcript says what a reel *says*. This module records what it *shows*
and how it is cut, so a note about an editing-heavy or text-on-screen reel
isn't missing half the content:

- a labelled contact sheet (evenly spaced frames, each stamped with its time)
- on-screen text read off sampled frames by a local OCR engine
- cut (shot change) detection
- pacing and editing measures: cuts per minute, shot lengths, cuts in the
  first 3 seconds, loudness, silence, spoken words per minute, colour palette

Ideas adapted from claude-eyes (github.com/moritzkremb/claude-eyes, MIT), which
is not a dependency. Everything runs locally on the CPU: ffmpeg/ffprobe (already
a required system dependency, see docs/runbook.md) does the frames, cuts,
loudness and palette; OCR is the Windows built-in engine (Windows.Media.Ocr,
Microsoft) on Windows or Tesseract (Apache-2.0, maintained under Google's
GitHub org) where installed. RapidOCR, which claude-eyes uses off macOS, is not
used: its default models come from Baidu's PaddleOCR, and the owner avoids tools
that could send data to China (it would not here, but the rule is about origin
too). Nothing is uploaded and no model or GPU is involved.

Every step is optional. A step that fails adds a line to `notes` and the rest
still run; the worker treats the whole analysis as optional, so a failure here
never fails an item.
"""

from __future__ import annotations

import difflib
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
from pathlib import Path

from reel_pipeline.config import VisualConfig
from reel_pipeline.models import OnScreenText, VisualAnalysis

_WINDOWS_OCR_SCRIPT = Path(__file__).with_name("windows_ocr.ps1")
_PTS_RE = re.compile(r"pts_time:\s*(-?[\d.]+)")
_SCORE_RE = re.compile(r"lavfi\.scene_score=([\d.]+)")
_LUFS_RE = re.compile(r"\bI:\s+(-?[\d.]+|-inf) LUFS")
_LRA_RE = re.compile(r"\bLRA:\s+([\d.]+) LU\b")
_SILENCE_START_RE = re.compile(r"silence_start:\s*(-?[\d.]+)")
_SILENCE_END_RE = re.compile(r"silence_end:\s*(-?[\d.]+)")
_NO_AUDIO_RE = re.compile(r"matches no streams|does not contain any stream|no audio", re.I)


class VisualAnalysisError(RuntimeError):
    """The video could not be analysed at all (no duration, ffmpeg missing)."""


def _run(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv, no shell; paths are our own downloads
        argv,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def fmt_time(seconds: float) -> str:
    """0:03, 1:12 - how a reel's timestamps read in a note."""
    total = max(0, int(seconds))
    return f"{total // 60}:{total % 60:02d}"


# --- duration -----------------------------------------------------------------


def probe_duration(video_path: Path) -> float:
    try:
        result = _run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "csv=p=0",
                str(video_path),
            ],
            timeout=30,
        )
        duration = float(result.stdout.strip())
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise VisualAnalysisError(f"ffprobe could not read {video_path.name}: {exc}") from exc
    if not math.isfinite(duration) or duration <= 0:
        raise VisualAnalysisError(f"{video_path.name} has no usable duration ({duration})")
    return duration


# --- cuts ---------------------------------------------------------------------


def scene_scores(video_path: Path) -> list[tuple[float, float]]:
    """(time, scene-change score) for every frame, from ffmpeg's scene filter on
    a small copy of the picture. The score is 0 for an unchanged frame and
    approaches 1 for a completely different one."""
    result = _run(
        [
            "ffmpeg",
            "-hide_banner",
            "-nostats",
            "-v",
            "info",
            "-i",
            str(video_path),
            "-an",
            "-vf",
            "scale=160:-2,select='gte(scene,0)',metadata=print:key=lavfi.scene_score",
            "-f",
            "null",
            "-",
        ],
        timeout=300,
    )
    return parse_scene_scores(result.stderr)


def parse_scene_scores(log: str) -> list[tuple[float, float]]:
    scores: list[tuple[float, float]] = []
    current: float | None = None
    for line in log.splitlines():
        pts = _PTS_RE.search(line)
        if pts:
            current = float(pts.group(1))
            continue
        score = _SCORE_RE.search(line)
        if score and current is not None:
            scores.append((current, float(score.group(1))))
            current = None
    return scores


def detect_cuts(scores: list[tuple[float, float]], cfg: VisualConfig) -> list[float]:
    """Times of hard cuts.

    A fixed threshold alone misses cuts between two similar-looking shots (same
    set, same colours) and fires on fast motion. Like claude-eyes, this also
    looks for a spike against the frames around it: a frame counts when its
    score is at least `cut_threshold`, or when it is at least `cut_min_score`,
    `cut_local_ratio` times the median of its neighbours, and the highest score
    within three frames. Cuts closer than `min_shot_seconds` to the previous one
    are dropped (flashes and fades would otherwise count several times).
    """
    cuts: list[float] = []
    values = [s for _, s in scores]
    for i, (t, score) in enumerate(scores):
        if i == 0 or score < cfg.cut_min_score:
            continue
        window = values[max(0, i - 15) : i] + values[i + 1 : i + 16]
        local = statistics.median(window) if window else 0.0
        peak = max(values[max(0, i - 3) : i + 4])
        is_cut = score >= cfg.cut_threshold or (
            score >= cfg.cut_local_ratio * max(local, 0.005) and score >= peak
        )
        if not is_cut or t < cfg.min_shot_seconds:
            continue
        if cuts and t - cuts[-1] < cfg.min_shot_seconds:
            continue
        cuts.append(round(t, 2))
    return cuts


def apply_shot_stats(analysis: VisualAnalysis, cuts: list[float]) -> None:
    duration = analysis.duration_seconds
    bounds = [0.0, *[c for c in cuts if 0 < c < duration], duration]
    shots = [b - a for a, b in zip(bounds, bounds[1:], strict=False) if b - a > 0]
    if not shots:
        shots = [duration]
    analysis.cut_times = [round(c, 2) for c in bounds[1:-1]]
    analysis.shot_count = len(shots)
    analysis.cuts_per_minute = round(len(analysis.cut_times) / duration * 60, 1)
    analysis.median_shot_seconds = round(statistics.median(shots), 2)
    analysis.shortest_shot_seconds = round(min(shots), 2)
    analysis.longest_shot_seconds = round(max(shots), 2)
    analysis.share_shots_under_1s = round(sum(1 for s in shots if s < 1.0) / len(shots), 2)
    analysis.cuts_in_first_3s = sum(1 for c in analysis.cut_times if c <= 3.0)


# --- audio --------------------------------------------------------------------


def apply_audio_stats(analysis: VisualAnalysis, video_path: Path) -> None:
    """Integrated loudness and loudness range (EBU R128, the measure platforms
    normalise to) and how much of the clip is near-silent."""
    result = _run(
        [
            "ffmpeg",
            "-hide_banner",
            "-nostats",
            "-i",
            str(video_path),
            "-vn",
            "-af",
            "ebur128=framelog=quiet,silencedetect=n=-45dB:d=0.4",
            "-f",
            "null",
            "-",
        ],
        timeout=300,
    )
    parse_audio_log(analysis, result.stderr)


def parse_audio_log(analysis: VisualAnalysis, log: str) -> None:
    lufs = _LUFS_RE.findall(log)
    if not lufs:
        if _NO_AUDIO_RE.search(log) or "Stream #" in log:
            analysis.notes.append("No audio track to measure.")
        return
    if lufs[-1] != "-inf":
        analysis.loudness_lufs = round(float(lufs[-1]), 1)
    lra = _LRA_RE.findall(log)
    if lra:
        analysis.loudness_range_lu = round(float(lra[-1]), 1)
    starts = [float(x) for x in _SILENCE_START_RE.findall(log)]
    ends = [float(x) for x in _SILENCE_END_RE.findall(log)]
    duration = analysis.duration_seconds
    silent = 0.0
    for i, start in enumerate(starts):
        end = ends[i] if i < len(ends) else duration
        silent += max(0.0, min(end, duration) - max(start, 0.0))
    analysis.silence_share = round(min(1.0, silent / duration), 2)


# --- palette ------------------------------------------------------------------


def dominant_palette(video_path: Path, colors: int = 6) -> list[str]:
    """The clip's main colours as hex, from ffmpeg's palettegen over one small
    frame per second. palettegen fills its 256 slots by repeating the last
    colour, so only the distinct leading entries are kept."""
    result = subprocess.run(  # noqa: S603 - fixed argv, no shell; path is our own download
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(video_path),
            "-vf",
            f"fps=1,scale=64:-2,palettegen=max_colors={colors}"
            ":reserve_transparent=0:stats_mode=full",
            "-frames:v",
            "1",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ],
        capture_output=True,
        timeout=120,
    )
    return parse_palette(result.stdout, colors)


def parse_palette(raw: bytes, colors: int) -> list[str]:
    hexes: list[str] = []
    for i in range(0, min(len(raw), colors * 3) - 2, 3):
        value = "#{:02x}{:02x}{:02x}".format(*raw[i : i + 3])
        if value not in hexes:
            hexes.append(value)
    return hexes


# --- contact sheet ------------------------------------------------------------


def _label_filters() -> list[str | None]:
    """drawtext options to try, best first. drawtext needs a font; ffmpeg finds
    one through fontconfig on most builds, and Windows always has Arial. The
    last option, None, draws the sheet without labels (the note still lists
    each tile's time)."""
    label = (
        "drawtext=text='%{{eif\\:t\\:d}}s':x=6:y=6:fontsize=22:fontcolor=white"
        ":box=1:boxcolor=black@0.6:boxborderw=4{font}"
    )
    options: list[str | None] = [label.format(font="")]
    arial = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / "arial.ttf"
    if sys.platform == "win32" and arial.is_file():
        escaped = arial.as_posix().replace(":", "\\:")
        options.append(label.format(font=f":fontfile='{escaped}'"))
    options.append(None)
    return options


def build_contact_sheet(
    video_path: Path, out_path: Path, duration: float, cfg: VisualConfig
) -> tuple[list[float], bool]:
    """Writes a grid of `sheet_frames` evenly spaced frames to `out_path`.
    Returns the tile times (reading order) and whether tiles are labelled."""
    count = max(1, cfg.sheet_frames)
    rate = count / duration
    columns = max(1, min(cfg.sheet_columns, count))
    rows = math.ceil(count / columns)
    times = [round(k / rate, 2) for k in range(count)]
    last_error = ""
    for label in _label_filters():
        chain = [f"fps={rate:.6f}", f"scale={cfg.sheet_tile_width}:-2"]
        if label:
            chain.append(label)
        chain.append(f"tile={columns}x{rows}:padding=4:margin=4:color=0x202020")
        out_path.unlink(missing_ok=True)
        result = _run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-y",
                "-i",
                str(video_path),
                "-an",
                "-vf",
                ",".join(chain),
                "-frames:v",
                "1",
                "-q:v",
                "5",
                str(out_path),
            ],
            timeout=180,
        )
        if result.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0:
            return times, label is not None
        last_error = result.stderr.strip()[-300:]
    raise VisualAnalysisError(f"ffmpeg could not build a contact sheet: {last_error}")


# --- on-screen text -----------------------------------------------------------


def sample_frames(
    video_path: Path, out_dir: Path, duration: float, cfg: VisualConfig
) -> list[tuple[float, list[Path]]]:
    """One frame per 1/ocr_fps seconds, at most ocr_max_frames, scaled up to at
    least 1080 px wide (small caption text reads better larger). With
    `ocr_white_text_pass`, each frame also gets a copy that keeps only
    near-white pixels as black on white, which lifts thin white captions off a
    bright background. Returns each frame's time and its image paths."""
    out_dir.mkdir(parents=True, exist_ok=True)
    for sub in ("frame", "white"):
        (out_dir / sub).mkdir(exist_ok=True)
        for old in (out_dir / sub).glob("*.png"):
            old.unlink()
    rate = min(cfg.ocr_fps, cfg.ocr_max_frames / duration)
    base = f"fps={rate:.6f},scale='if(lt(iw,1080),1080,iw)':-2:flags=lanczos"
    count = str(cfg.ocr_max_frames)
    frame_pattern = str(out_dir / "frame" / "%03d.png")
    if cfg.ocr_white_text_pass:
        level = max(1, min(254, cfg.ocr_white_level))
        graph = f"[0:v]{base},split=2[a][b];[b]format=gray,lut=c0='if(gt(val,{level}),0,255)'[w]"
        outputs = [
            "-map", "[a]", "-frames:v", count, frame_pattern,
            "-map", "[w]", "-frames:v", count, str(out_dir / "white" / "%03d.png"),
        ]  # fmt: skip
        argv = ["ffmpeg", "-v", "error", "-y", "-i", str(video_path), "-filter_complex", graph]
        argv += outputs
    else:
        argv = ["ffmpeg", "-v", "error", "-y", "-i", str(video_path), "-an", "-vf", base]
        argv += ["-frames:v", count, frame_pattern]
    result = _run(argv, timeout=300)
    frames = sorted((out_dir / "frame").glob("*.png"))
    if result.returncode != 0 or not frames:
        raise VisualAnalysisError(f"ffmpeg could not sample frames: {result.stderr.strip()[-300:]}")
    sampled: list[tuple[float, list[Path]]] = []
    for i, path in enumerate(frames):
        white = out_dir / "white" / path.name
        sampled.append((round(i / rate, 2), [path, white] if white.is_file() else [path]))
    return sampled


def pick_ocr_backend(requested: str) -> str | None:
    requested = requested.lower()
    if requested == "none":
        return None
    windows_ok = sys.platform == "win32" and shutil.which("powershell") is not None
    tesseract_ok = shutil.which("tesseract") is not None
    if requested == "windows":
        return "windows" if windows_ok else None
    if requested == "tesseract":
        return "tesseract" if tesseract_ok else None
    if windows_ok:
        return "windows"
    if tesseract_ok:
        return "tesseract"
    return None


def _ocr_tesseract(paths: list[Path]) -> list[str]:
    texts: list[str] = []
    for path in paths:
        # --psm 11: sparse text, for captions scattered over a picture.
        result = _run(["tesseract", str(path), "stdout", "--psm", "11", "-l", "eng"], timeout=60)
        texts.append(result.stdout if result.returncode == 0 else "")
    return texts


def _ocr_windows(paths: list[Path]) -> list[str]:
    if not paths:
        return []
    # The paths go in a list file: ~180 frame paths of a long reel overflow a
    # Windows command line (WinError 206, desktop trial 2026-12-15).
    list_file = paths[0].parent.parent / "ocr-paths.txt"
    list_file.write_text("\n".join(str(p.resolve()) for p in paths) + "\n", encoding="utf-8")
    try:
        result = _run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(_WINDOWS_OCR_SCRIPT),
                f"listfile={list_file.resolve()}",
            ],
            timeout=60 + 5 * len(paths),
        )
    finally:
        list_file.unlink(missing_ok=True)
    if result.returncode != 0:
        raise VisualAnalysisError(f"Windows OCR failed: {result.stderr.strip()[-300:]}")
    texts = [""] * len(paths)
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            row = json.loads(line)
            texts[int(row["i"])] = str(row.get("text", ""))
        except (ValueError, KeyError, IndexError, TypeError):
            continue
    return texts


def run_ocr(backend: str, paths: list[Path]) -> list[str]:
    if backend == "windows":
        return _ocr_windows(paths)
    if backend == "tesseract":
        return _ocr_tesseract(paths)
    raise VisualAnalysisError(f"unknown OCR backend {backend!r}")


_EDGE_JUNK = re.compile(r"^[^\w\"'(\[#@/$]+|[^\w\"').!?:%\]]+$")


def _clean_line(line: str) -> str | None:
    line = _EDGE_JUNK.sub("", " ".join(line.split())).strip()
    visible = [c for c in line if not c.isspace()]
    if len(visible) < 3:
        return None
    letters = sum(c.isalpha() for c in visible)
    if letters / len(visible) < 0.6:
        return None
    if not any(len(re.sub(r"[^A-Za-z]", "", w)) >= 3 for w in line.split()):
        return None
    return line


def _key(line: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", line.lower()).strip()


def _tokens(line: str) -> list[str]:
    """Words of two or more letters, lower case, without punctuation."""
    words = (re.sub(r"[^a-z']", "", w.lower()).strip("'") for w in line.split())
    return [w for w in words if len(w) >= 2]


def _wordy(line: str) -> bool:
    alpha = sum(c.isalpha() or c.isspace() for c in line) / len(line)
    return len(_tokens(line)) >= 3 and alpha >= 0.85


def _known_share(line: str, vocab: set[str]) -> float:
    tokens = _tokens(line)
    return sum(t in vocab for t in tokens) / len(tokens) if tokens else 0.0


def _contained(short: str, long: str) -> bool:
    """True when the words of `short` appear in order, together, in `long`."""
    return short != long and f" {short} " in f" {long} "


# A web address in a line: a name of 4+ characters, a dot and an ending in lower case.
# Shorter names are nearly always the tail of an address behind something ("bs.org").
# "@" is allowed: OCR reads an underlined p as one ("cloud@eeps.com").
_ADDRESS = re.compile(r"(?<![\w@.-])(?:[\w@-]+\.)*[\w@-]{4,}\.[a-z]{2,6}(?![\w-])")
_LOOKALIKES = str.maketrans("il1|0", "llllo")


def _addresses(line: str) -> list[str]:
    return [a.lower().translate(_LOOKALIKES) for a in _ADDRESS.findall(line)]


def _squash(line: str) -> str:
    """Letters and digits only, with letters OCR confuses made equal."""
    return re.sub(r"[^a-z0-9]", "", line.lower().translate(_LOOKALIKES))


def _partial_reading(line: str, full: str) -> bool:
    """True when `line` is `full` with part of it covered, cut off or misread.
    `full` must hold a web address: in a list of sites, a person standing in
    front of it hides the end of a row in most frames."""
    whole, part = _addresses(full), _squash(line)
    if line == full or not whole or not part or len(part) >= len(_squash(full)):
        return False
    own = _addresses(line)
    if own:  # "Venture capital Icareers.com" of "... venturecapitalcareers.com"
        return all(any(w != a and w.endswith(a) for w in whole) for a in own)
    if len(part) < 4:
        return False
    if any(_squash(w).endswith(part) for w in whole):  # "bs.org" of "techsalesjobs.org"
        return True
    start = _squash(full)[: len(part)]
    return difflib.SequenceMatcher(None, part, start).ratio() >= 0.8


def _different_sites(a: str, b: str) -> bool:
    """Rows of a list of sites look alike ("... jobs -> ...jobs.com") but each is its own."""
    first, second = _addresses(a), _addresses(b)
    if not first:
        return False
    return not any(
        difflib.SequenceMatcher(None, x, y).ratio() >= 0.85 for x in first for y in second
    )


def merge_ocr(
    timed: list[tuple[float, str]], known_text: str | None = None
) -> tuple[list[OnScreenText], float]:
    """Turns per-frame OCR output into the list of distinct lines, each with
    when it first appeared, and the share of frames that showed any of them.

    OCR on busy footage emits misreads, so a line has to earn its place:
    - With `known_text` (what was said plus the post's caption), a line is kept
      when at least 3 in 4 of its words were said or captioned (most burned-in
      captions repeat the speech) and it has two or more words, or when it
      stays on screen for 3+ frames (titles, UI, handles) and reads as text.
    - Without it (no speech), a line is kept when read in 2+ frames or when it
      reads as a sentence.
    - Either way, a line with a web address is kept: lists of sites are often
      shown and never said. Partial readings of that row are dropped.
    Near repeats (a letter misread) fold into the first reading, and a caption
    that builds up word by word keeps only its fullest version.
    """
    seen: dict[str, list] = {}  # key -> [first_time, line, frame_count, last_time]
    readings: dict[str, list[str]] = {}
    order: list[str] = []
    frames_lines: list[set[str]] = []
    for t, text in timed:
        keys: set[str] = set()
        for raw in text.splitlines():
            line = _clean_line(raw)
            if line is None:
                continue
            key = _key(line)
            match = next(
                (k for k in order if difflib.SequenceMatcher(None, k, key).ratio() >= 0.85),
                None,
            )
            if match is None:
                seen[key] = [t, line, 0, t]
                order.append(key)
                match = key
            readings.setdefault(match, []).append(line)
            if match not in keys:
                seen[match][2] += 1
                seen[match][3] = t
                keys.add(match)
        frames_lines.append(keys)

    vocab = set(_tokens(known_text)) if known_text and known_text.strip() else None
    # Show the best of a line's readings: the one whose words were said, then
    # the one read most often ("bund me this" and "build me this" are one line).
    for key, lines in readings.items():
        seen[key][1] = max(
            lines,
            key=lambda ln: (
                bool(_addresses(ln)),
                _known_share(ln, vocab) if vocab else 0.0,
                lines.count(ln),
            ),
        )

    def keep(key: str) -> bool:
        line, frames = seen[key][1], seen[key][2]
        if _addresses(line):
            return True
        if vocab is None:
            return frames >= 2 or _wordy(line)
        tokens = _tokens(line)
        if len(tokens) >= 2 and _known_share(line, vocab) >= 0.75:
            return True
        if tokens and frames >= 2 and _known_share(line, vocab) == 1.0:
            return True  # a said word shown big ("FLAT", "cinematic.")
        return frames >= 3 and (_known_share(line, vocab) >= 0.5 or _wordy(line))

    kept = [k for k in order if keep(k)]
    with_address = [seen[k][1] for k in kept if _addresses(seen[k][1])]

    def covered_row(k: str) -> bool:
        line = seen[k][1]
        if vocab and not _addresses(line) and _known_share(line, vocab) == 1.0:
            return False  # a spoken caption that happens to start like a row
        return any(_partial_reading(line, w) for w in with_address)

    kept = [k for k in kept if not covered_row(k)]

    # A title that stays up reads slightly differently from frame to frame
    # ("5 RUES I GIVE SO THEY CAN"); drop a weaker variant of a line that was
    # read at least twice as often while it was on screen.
    def variant(k: str) -> bool:
        return any(
            o != k
            and not _different_sites(seen[k][1], seen[o][1])
            and seen[o][2] >= 2 * seen[k][2]
            and seen[o][0] - 1.0 <= seen[k][0] <= seen[o][3] + 1.0
            and difflib.SequenceMatcher(None, o, k).ratio() >= 0.6
            for o in kept
        )

    kept = [k for k in kept if not variant(k)]
    # A caption that appears word by word ("Most people", "Most people open
    # Claude") is one caption: keep the fullest reading, at its first time.
    final: list[str] = []
    for k in kept:
        bigger = [o for o in kept if _contained(k, o) and abs(seen[o][0] - seen[k][0]) <= 4.0]
        if bigger:
            for o in bigger:
                seen[o][0] = min(seen[o][0], seen[k][0])
            continue
        final.append(k)
    kept_set = set(final) | set(kept)
    items = [OnScreenText(time_seconds=seen[k][0], text=seen[k][1]) for k in final]
    items.sort(key=lambda item: item.time_seconds)
    with_text = sum(1 for keys in frames_lines if keys & kept_set)
    share = round(with_text / len(frames_lines), 2) if frames_lines else 0.0
    return items, share


# --- whole analysis -----------------------------------------------------------


def analyze_video(
    video_path: Path,
    work_dir: Path,
    cfg: VisualConfig,
    spoken_words: int | None = None,
    known_text: str | None = None,
) -> VisualAnalysis:
    """Runs every step on `video_path`, writing frames and the contact sheet
    under `work_dir`. Raises VisualAnalysisError only when the video can't be
    read at all; any single step that fails is recorded in `notes`."""
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        raise VisualAnalysisError("ffmpeg/ffprobe not on PATH")
    duration = probe_duration(video_path)
    analysis = VisualAnalysis(duration_seconds=round(duration, 2))
    work_dir.mkdir(parents=True, exist_ok=True)

    try:
        apply_shot_stats(analysis, detect_cuts(scene_scores(video_path), cfg))
    except (OSError, subprocess.SubprocessError) as exc:
        apply_shot_stats(analysis, [])
        analysis.notes.append(f"Cut detection failed: {exc}")

    try:
        apply_audio_stats(analysis, video_path)
    except (OSError, subprocess.SubprocessError) as exc:
        analysis.notes.append(f"Loudness check failed: {exc}")

    if spoken_words and analysis.silence_share is not None:
        wpm = round(spoken_words / duration * 60)
        # Above ~300 the words can't all be from this clip (a frame description
        # or a longer transcript stood in for speech), so say nothing.
        analysis.words_per_minute = wpm if wpm <= 300 else None

    try:
        analysis.palette = dominant_palette(video_path)
    except (OSError, subprocess.SubprocessError) as exc:
        analysis.notes.append(f"Palette failed: {exc}")

    sheet = work_dir / "contact-sheet.jpg"
    try:
        analysis.sheet_frame_times, labelled = build_contact_sheet(video_path, sheet, duration, cfg)
        analysis.contact_sheet_path = str(sheet)
        if not labelled:
            analysis.notes.append("Contact sheet tiles are unlabelled (ffmpeg had no font).")
    except (OSError, subprocess.SubprocessError, VisualAnalysisError) as exc:
        analysis.notes.append(f"Contact sheet failed: {exc}")

    backend = pick_ocr_backend(cfg.ocr_backend)
    if backend is None:
        if cfg.ocr_backend.lower() != "none":
            analysis.notes.append(
                "On-screen text skipped: no OCR engine (Windows OCR or Tesseract) found."
            )
    else:
        try:
            frames = sample_frames(video_path, work_dir / "ocr-frames", duration, cfg)
            paths = [p for _, group in frames for p in group]
            texts = iter(run_ocr(backend, paths))
            timed = [(t, "\n".join(next(texts) for _ in group)) for t, group in frames]
            items, share = merge_ocr(timed, known_text)
            analysis.on_screen_text = items
            analysis.frames_with_text_share = share
            analysis.ocr_backend = backend
        except (OSError, subprocess.SubprocessError, VisualAnalysisError, ValueError) as exc:
            analysis.notes.append(f"On-screen text failed ({backend}): {exc}")
    return analysis


def editing_summary(v: VisualAnalysis) -> str:
    """One plain sentence on pacing, for the note and the enrichment prompt."""
    parts = [
        f"{len(v.cut_times)} cuts in {fmt_time(v.duration_seconds)} "
        f"({v.cuts_per_minute:g} per minute)",
        f"median shot {v.median_shot_seconds:g}s",
        f"{round(v.share_shots_under_1s * 100)}% of shots under 1s",
        f"{v.cuts_in_first_3s} cuts in the first 3s",
    ]
    if v.loudness_lufs is not None:
        parts.append(f"loudness {v.loudness_lufs:g} LUFS")
    if v.silence_share is not None:
        parts.append(f"silent {round(v.silence_share * 100)}% of the time")
    if v.words_per_minute is not None:
        parts.append(f"{v.words_per_minute:g} spoken words per minute")
    return "; ".join(parts) + "."


def enrichment_block(v: VisualAnalysis) -> str:
    """Text the enrichment model reads alongside the transcript, so on-screen
    tips and tool names make it into the summary and takeaways."""
    lines: list[str] = []
    if v.on_screen_text:
        lines.append("[On-screen text]")
        lines.extend(f"{fmt_time(i.time_seconds)} {i.text}" for i in v.on_screen_text)
    lines.append("[Editing]")
    lines.append(editing_summary(v))
    return "\n".join(lines)
