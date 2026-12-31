"""Media download module.

Dispatches by platform: Instagram goes through gallery-dl (better-maintained
Instagram extractor than yt-dlp - see the research note in the Obsidian vault
under 20-Resources/Tools/), everything else (YouTube, Facebook, LinkedIn,
TikTok, X/Twitter, Vimeo) through yt-dlp. URL-level guardrails (blocked
domains, allow-list) are enforced upstream in validators.validate_url /
queue_manager - this module assumes it is only ever called with a URL that
already passed validation, but still surfaces downloader failures clearly
rather than swallowing them.

Instagram requires an authenticated session to download reliably; see
Settings.require_instagram_cookies() and docs/runbook.md for how to configure
REEL_INSTAGRAM_COOKIES_FILE / REEL_INSTAGRAM_COOKIES_BROWSER. Facebook
generally requires the same, via the separate, optional
REEL_YTDLP_COOKIES_FILE / REEL_YTDLP_COOKIES_BROWSER (see
Settings.optional_ytdlp_cookies()) - optional because public YouTube already
works anonymously.

LinkedIn is a narrower case than "generally works with cookies": yt-dlp
2026.07.04 (the pinned version) removed LinkedIn login support entirely
(upstream commit a5e0f87, issue #17039 - "Remove broken login support"), so
REEL_YTDLP_COOKIES_FILE/_BROWSER do nothing for LinkedIn regardless of
config. Separately, yt-dlp's LinkedInIE only recognizes
`linkedin.com/posts/...-<id>-<hash>` and
`linkedin.com/feed/update/urn:li:activity:<id>` URLs (confirmed against its
source) - `urn:li:groupPost:...` URLs (LinkedIn Group posts) aren't matched
by any LinkedIn-specific pattern at all and fall through to yt-dlp's generic
webpage extractor, which 404s. A DownloadError on a LinkedIn URL is very
likely one of these two verified gaps, not a config problem - check whether
the URL is a group post (`urn:li:groupPost:`) before assuming cookies would
help.

(2026-07-13 currency check: yt-dlp 2026.07.04 reworked its Instagram extractor
and added cookie-invalidation detection; gallery-dl 1.32.6 shipped no
Instagram-specific changes in the same window. Neither changes the gallery-dl-
for-Instagram recommendation above - yt-dlp here only ever handles bestaudio
for non-Instagram URLs.)

Ladder (2026-11-01): an Instagram `?img_index=N` that matches nothing retries the
whole post, because gallery-dl exits 0 with no files and the post only looks empty.
A gallery-dl failure falls to yt-dlp once, unless it was a refusal (429, rate limit,
challenge, checkpoint, login) - those are respected, not retried from a second tool.
NoMediaError marks yt-dlp saying a page has no media, which lets the worker try text
capture for the hosts in `text_capture.media_text_fallback_domains`.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Protocol
from urllib.parse import urlparse

from reel_pipeline.config import Settings
from reel_pipeline.models import IMAGE_SUFFIXES, VIDEO_SUFFIXES, DownloadResult, MediaType
from reel_pipeline.validators import parse_img_index

_INSTAGRAM_DOMAINS = ("instagram.com",)


class Downloader(Protocol):
    def download(self, url: str, content_id: str) -> DownloadResult: ...


class DownloadError(RuntimeError):
    """Raised when a downloader backend fails to produce a usable media file."""


class NoMediaError(DownloadError):
    """yt-dlp reached the page and says there is nothing on it to download."""


# "unable to extract video;" is LinkedIn's extractor finding no <video> tag (a text
# post). Only that exact field name: "video url" or "video id" is a broken extractor.
_NO_MEDIA_RE = re.compile(
    r"unsupported url|no video|no media|nothing to download|requested format"
    r"|unable to extract video;",
    re.IGNORECASE,
)


# A Facebook share link that redirects to a Marketplace listing: there is no
# post to fetch, and every retry gets the same redirect.
_MARKETPLACE_RE = re.compile(
    r"unsupported url: https://(?:www\.)?facebook\.com/(?:marketplace/|login/\?next=%2fmarketplace)",
    re.IGNORECASE,
)


def _yt_dlp_error(message: str, cause: Exception) -> DownloadError:
    full = f"{message}: {cause}"
    if _MARKETPLACE_RE.search(str(cause)):
        return PostUnavailableError(full)
    return NoMediaError(full) if _NO_MEDIA_RE.search(str(cause)) else DownloadError(full)


class PostUnavailableError(DownloadError):
    """The post can never be fetched: Instagram says it is gone, or the link is a
    Facebook Marketplace listing.

    Waiting can't bring it back, so the worker parks the item instead of retrying.
    """


class YtDlpDownloader:
    """Downloads best-effort audio for a URL into settings.tmp_dir/<content_id>/."""

    def __init__(self, settings: Settings):
        self.settings = settings

    def download(self, url: str, content_id: str) -> DownloadResult:
        # Imported lazily: keeps unit tests fast and yt-dlp's untyped internals out of
        # the module's static-analysis surface until this code path actually runs.
        import yt_dlp  # type: ignore[import-untyped]
        from yt_dlp.utils import DownloadError as YtDlpDownloadError

        out_dir = self.settings.tmp_dir / content_id
        # Clear any stale/partial files from a previous failed attempt at this same
        # content_id - download() is only ever called again for an item whose
        # cached result Task 5's resumability check found incomplete or missing,
        # so anything already here is leftover junk, never data worth keeping.
        if out_dir.exists():
            shutil.rmtree(out_dir)
        out_dir.mkdir(parents=True)
        output_template = str(out_dir / "audio.%(ext)s")

        ydl_opts: dict = {
            "format": "bestaudio/best",
            "outtmpl": output_template,
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            # yt-dlp has no read timeout by default, so a stalled transfer would
            # hold the worker (and the webhook's single-flight lock) forever.
            "socket_timeout": 30,
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ],
        }

        # Optional: public YouTube works anonymously, but Facebook generally requires a
        # logged-in session the same way Instagram does. LinkedIn is the exception - see
        # this module's docstring: yt-dlp 2026.07.04 dropped LinkedIn login support, so
        # this option is inert there regardless of config. If configured, yt-dlp uses it
        # for every domain except download.anonymous_domains; if not, yt-dlp
        # attempts anonymous access and raises its own clear "log in required" error
        # for content that needs it.
        self._add_cookies(ydl_opts, url)

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:  # pyright: ignore[reportArgumentType]
                info = ydl.extract_info(url, download=True)
        except YtDlpDownloadError as exc:
            raise _yt_dlp_error(f"yt-dlp failed to download {url!r}", exc) from exc

        media_path = out_dir / "audio.mp3"
        if not media_path.exists():
            candidates = sorted(out_dir.glob("audio.*"))
            if not candidates:
                raise DownloadError(f"yt-dlp produced no output file for {url!r}")
            media_path = candidates[0]

        return DownloadResult(
            content_id=content_id,
            media_type=MediaType.VIDEO,
            media_paths=[str(media_path)],
            platform=(info or {}).get("extractor_key", "unknown"),
            source_title=(info or {}).get("title"),
            duration_seconds=(info or {}).get("duration"),
            caption=(info or {}).get("description"),
        )

    def download_video(self, url: str, content_id: str) -> Path:
        """Fetch a small (720p at most) video copy of `url`, with its sound, for
        the frame description of a clip with no speech and for visual analysis.

        Instagram serves video and audio as separate streams, so `bv*` alone
        would pick a silent file; `+ba` has yt-dlp join the best audio back on
        with ffmpeg. A site with one combined stream falls to `b[height<=720]`."""
        import yt_dlp  # type: ignore[import-untyped]
        from yt_dlp.utils import DownloadError as YtDlpDownloadError

        out_dir = self.settings.tmp_dir / content_id
        out_dir.mkdir(parents=True, exist_ok=True)
        ydl_opts: dict = {
            "format": "bv*[height<=720]+ba/b[height<=720]/b",
            "merge_output_format": "mp4",
            "outtmpl": str(out_dir / "video.%(ext)s"),
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "socket_timeout": 30,
        }
        self._add_cookies(ydl_opts, url)
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:  # pyright: ignore[reportArgumentType]
                ydl.extract_info(url, download=True)
        except YtDlpDownloadError as exc:
            raise _yt_dlp_error(f"yt-dlp failed to download video for {url!r}", exc) from exc
        videos = [p for p in sorted(out_dir.glob("video.*")) if p.suffix.lower() in VIDEO_SUFFIXES]
        if not videos:
            raise DownloadError(f"yt-dlp produced no video file for {url!r}")
        return videos[0]

    def _add_cookies(self, ydl_opts: dict, url: str) -> None:
        host = (urlparse(url).hostname or "").lower()
        anonymous = self.settings.download.anonymous_domains
        if any(host == d or host.endswith(f".{d}") for d in anonymous):
            return
        cookies = self.settings.optional_ytdlp_cookies()
        if cookies is not None:
            cookie_kind, cookie_value = cookies
            if cookie_kind == "file":
                ydl_opts["cookiefile"] = cookie_value
            else:
                ydl_opts["cookiesfrombrowser"] = (cookie_value,)


def _video_has_audio_stream(path: Path) -> bool:
    """Instagram sometimes serves what displays as a static photo as a
    silent .mp4 (a "motion photo"/near-static clip) rather than a real jpg -
    downloader.py used to classify any .mp4 as MediaType.VIDEO purely by file
    extension, sending these to Transcriber, which then fails outright
    ("no audio track") since faster-whisper has nothing to transcribe. ffprobe
    (ships alongside ffmpeg, already a documented required system dependency
    for yt-dlp's audio postprocessing - see docs/runbook.md) tells us up
    front whether a stream actually exists to transcribe.
    """
    try:
        result = subprocess.run(  # noqa: S603 - fixed argv, no shell, path is our own download
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "a",
                "-show_entries",
                "stream=index",
                "-of",
                "csv=p=0",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        # ffprobe missing/broken - fall back to today's behavior (assume it's
        # a real video) rather than silently misrouting on a probe failure.
        return True
    return result.returncode == 0 and result.stdout.strip() != ""


def _extract_first_frame(video_path: Path) -> Path:
    """Extracts a single representative frame from a silent video so it can
    go through the vision (image-description) path instead of transcription.
    Raises DownloadError on failure rather than silently dropping the item.
    """
    frame_path = video_path.with_suffix(".frame.jpg")
    try:
        result = subprocess.run(  # noqa: S603 - fixed argv, no shell, path is our own download
            ["ffmpeg", "-y", "-i", str(video_path), "-frames:v", "1", str(frame_path)],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise DownloadError(f"ffmpeg failed to extract a frame from {video_path}: {exc}") from exc
    if result.returncode != 0 or not frame_path.exists():
        detail = result.stderr.strip()
        raise DownloadError(f"ffmpeg failed to extract a frame from {video_path}: {detail}")
    return frame_path


def _extract_frames(video_path: Path, count: int = 4) -> list[Path]:
    """Samples `count` evenly spaced frames from a video whose audio has no
    speech, so on-screen text that changes over the clip reaches the vision
    path (one first frame often shows only a title card). Same failure
    contract as _extract_first_frame.
    """
    frame_dir = video_path.with_suffix(".frames")
    frame_dir.mkdir(exist_ok=True)
    try:
        probe = subprocess.run(  # noqa: S603 - fixed argv, no shell, path is our own download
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
            capture_output=True,
            text=True,
            timeout=30,
        )
        duration = float(probe.stdout.strip())
        # Fixed frame count: scale with duration if long reels lose text
        rate = count / duration
        result = subprocess.run(  # noqa: S603 - fixed argv, no shell, path is our own download
            [
                "ffmpeg",
                "-y",
                "-i",
                str(video_path),
                "-vf",
                f"fps={rate}",
                "-frames:v",
                str(count),
                str(frame_dir / "%02d.jpg"),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError, ValueError, ZeroDivisionError) as exc:
        raise DownloadError(f"ffmpeg failed to sample frames from {video_path}: {exc}") from exc
    frames = sorted(frame_dir.glob("*.jpg"))
    if result.returncode != 0 or not frames:
        raise DownloadError(
            f"ffmpeg failed to sample frames from {video_path}: {result.stderr.strip()}"
        )
    return frames


def _gallery_dl_caption(files: list[Path]) -> str | None:
    for p in files:
        if p.suffix.lower() == ".json":
            try:
                caption = json.loads(p.read_text(encoding="utf-8")).get("description")
            except (OSError, ValueError, AttributeError):
                continue
            if caption:
                return caption
    return None


def _gallery_dl_executable() -> str:
    """The gallery-dl installed beside this Python, else whatever PATH finds.

    A venv's Python started without activation has no Scripts dir on PATH, so a bare
    name fails with WinError 2 and costs the item one of its retries.
    """
    return shutil.which("gallery-dl", path=str(Path(sys.executable).parent)) or "gallery-dl"


_MEDIA_INFO_400 = re.compile(r"HttpError: '400 Bad Request' for '\S*/api/v1/media/")
_API_MESSAGE = re.compile(r'"message"\s*:\s*"([^"]*)"')
_POST_GONE_MESSAGE = "Media not found or unavailable"


def _instagram_api_message(command: list[str]) -> str | None:
    """Re-run a failed media lookup with --write-pages to read the API's own message.

    gallery-dl's stderr names only the status and endpoint, and 400 alone proves
    nothing: Instagram also answers 400 for account trouble such as a checkpoint.
    --simulate fetches no media; the dump lands in a directory removed right after.
    """
    probe = [*command[:-1], "--simulate", "--write-pages", command[-1]]
    with tempfile.TemporaryDirectory() as tmp:
        try:
            subprocess.run(  # noqa: S603 - same fixed argv as the caller, no shell
                probe, capture_output=True, text=True, timeout=120, cwd=tmp
            )
        except (OSError, subprocess.SubprocessError):
            return None
        for page in sorted(Path(tmp).rglob("*")):
            if page.is_file():
                match = _API_MESSAGE.search(page.read_text(encoding="utf-8", errors="replace"))
                if match:
                    return match.group(1)
    return None


# What the post lookup answers for a post that does not exist (compared on 2026-12-31 with
# a made-up post and one that is up). The same query failing for another reason has another code.
_NO_SUCH_POST = 1675030
_POST_LOOKUP = ["xdt_api__v1__media__shortcode__web_info"]


def _says_no_such_post(page: str) -> bool:
    try:
        data = json.loads(page[max(page.find("{"), 0) :])
    except ValueError:
        return False
    if not isinstance(data, dict):
        return False
    if data.get("message") == _POST_GONE_MESSAGE:
        return True
    errors = data.get("errors")
    return isinstance(errors, list) and any(
        isinstance(e, dict)
        and e.get("code") == _NO_SUCH_POST
        and e.get("path") == _POST_LOOKUP
        and e.get("requires_reauth") is False
        and e.get("is_transient") is False
        for e in errors
    )


class GalleryDlDownloader:
    """Downloads Instagram media via the gallery-dl CLI, using a cookies file or
    browser cookie jar from the account owner's own logged-in session (never a
    hardcoded credential - see Settings.require_instagram_cookies()).
    """

    def __init__(self, settings: Settings):
        self.settings = settings

    def download(self, url: str, content_id: str) -> DownloadResult:
        cookie_kind, cookie_value = self.settings.require_instagram_cookies()

        out_dir = self.settings.tmp_dir / content_id
        if out_dir.exists():
            shutil.rmtree(out_dir)
        out_dir.mkdir(parents=True)

        # --write-metadata: a <file>.json beside each file, read below for the caption.
        command = [_gallery_dl_executable(), "--dest", str(out_dir), "--quiet", "--write-metadata"]
        if cookie_kind == "file":
            command += ["--cookies", cookie_value]
        else:
            command += ["--cookies-from-browser", cookie_value]

        # img_index and gallery-dl's --range are both 1-based; combined with its own
        # extractor.instagram.order-files=asc default (post-display order), this
        # addresses the same item a "?img_index=N" URL was deep-linking to, instead
        # of downloading (and then silently discarding) the whole carousel.
        img_index = parse_img_index(url)
        if img_index is None:
            self._run(command + [url], url)
        else:
            self._run(command + ["--range", str(max(img_index, 1)), url], url)
            if not _has_media(out_dir):
                # The index points past what gallery-dl sees (exit 0, no files). The
                # post still has content, and a wrong picture beats no note.
                self._run(command + [url], url)

        all_files = sorted(p for p in out_dir.rglob("*") if p.is_file())
        caption = _gallery_dl_caption(all_files)
        all_videos = [p for p in all_files if p.suffix.lower() in VIDEO_SUFFIXES]
        images = [p for p in all_files if p.suffix.lower() in IMAGE_SUFFIXES]

        videos = [p for p in all_videos if _video_has_audio_stream(p)]
        video_set = set(videos)
        silent_videos = [p for p in all_videos if p not in video_set]
        if silent_videos:
            # A silent "video" (no audio track) has nothing for Transcriber to
            # transcribe - it's effectively a photo, so route it through the
            # vision path like any other image instead (see
            # _video_has_audio_stream's docstring for why this happens).
            images += [_extract_first_frame(p) for p in silent_videos]

        if videos:
            # Keep every downloaded video, not just the first - a multi-video carousel
            # (no img_index, or a range that still matched several files) used to have
            # all but videos[0] silently discarded here with no error or log entry.
            # worker.py transcribes each and combines them, mirroring how a multi-image
            # carousel already gets combined into one description.
            return DownloadResult(
                content_id=content_id,
                media_type=MediaType.VIDEO,
                media_paths=[str(p) for p in videos],
                platform="instagram",
                caption=caption,
            )

        if images:
            # A photo post or multi-image carousel, in gallery-dl's download
            # order (silent-video frames extracted above are appended after).
            return DownloadResult(
                content_id=content_id,
                media_type=MediaType.IMAGE,
                media_paths=[str(p) for p in images],
                platform="instagram",
                caption=caption,
            )

        raise DownloadError(f"gallery-dl produced no video or image files for {url!r}")

    def post_state(self, url: str) -> str:
        """One lookup of an Instagram post, "there", "missing", "refused" or
        "unclear". Downloads nothing.

        A broken query can answer "missing" for every post, so a caller compares with a
        post it knows is up before it believes that word."""
        try:
            kind, value = self.settings.require_instagram_cookies()
        except RuntimeError:
            return "unclear"  # no sign-in to ask with
        cookies = ["--cookies" if kind == "file" else "--cookies-from-browser", value]
        command = [_gallery_dl_executable(), *cookies, "--simulate", "--write-pages"]
        command += ["-o", "retries=0", url]  # a 429 is not asked again
        with tempfile.TemporaryDirectory() as tmp:
            try:
                result = subprocess.run(  # noqa: S603 - fixed argv, no shell, url from the queue
                    command, capture_output=True, text=True, timeout=120, cwd=tmp
                )
            except (OSError, subprocess.SubprocessError):
                return "unclear"
            if result.returncode == 0:
                return "there" if result.stdout.strip() else "unclear"
            pages = [p for p in Path(tmp).rglob("*") if p.is_file()]
            texts = (p.read_text(encoding="utf-8", errors="replace") for p in pages)
            answers = [t for t in texts if t.lstrip().startswith(("{", "for (;;);"))]
            said = [line for line in result.stderr.splitlines() if "[error]" in line]
            said += [m for t in answers for m in _API_MESSAGE.findall(t)]
            if any(_REFUSAL_RE.search(s.replace(url, "")) for s in said) or any(
                re.search(r'"requires_reauth"\s*:\s*true', t) for t in answers
            ):
                return "refused"
            return "missing" if any(_says_no_such_post(t) for t in answers) else "unclear"

    def _run(self, command: list[str], url: str) -> None:
        try:
            result = subprocess.run(  # noqa: S603 - fixed argv, no shell, url already validated upstream
                command, capture_output=True, text=True, timeout=300
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise DownloadError(f"gallery-dl failed to run for {url!r}: {exc}") from exc

        if result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip()
            if _MEDIA_INFO_400.search(detail):
                message = _instagram_api_message(command)
                if message == _POST_GONE_MESSAGE:
                    raise PostUnavailableError(f"Instagram post unavailable {url!r}: {message}")
            raise DownloadError(f"gallery-dl failed to download {url!r}: {detail}")


def _has_media(out_dir: Path) -> bool:
    return any(
        p.is_file() and p.suffix.lower() in VIDEO_SUFFIXES + IMAGE_SUFFIXES
        for p in out_dir.rglob("*")
    )


# A refusal is respected, not retried from a second tool against the same account.
_REFUSAL_RE = re.compile(
    # A bare 401 or 403 can be a yt-dlp format id, and a bare "rate" a frame rate.
    r"(?:http|status|code|error)\W*(?:error\W*|code\W*)?(?:401|403|429|451)\b"
    r"|forbidden|unauthori[sz]ed|\brate.?limit|\brate.?exceed|too many requests"
    r"|challenge|checkpoint|\blog(?:ged)?.?in\b|\bsign(?:ed)?.?in\b",
    re.IGNORECASE,
)


def is_refusal(error: Exception, url: str) -> bool:
    """Whether a download error reads as the site saying no. The submitted URL is left out,
    since errors quote it and a post id of 403 or a path with "login" in it says nothing."""
    return bool(_REFUSAL_RE.search(str(error).replace(url, "")))


def _registrable_domain(netloc: str) -> str:
    host = netloc.split(":")[0].lower()
    return host[4:] if host.startswith("www.") else host


class DispatchingDownloader:
    """Routes each URL to the platform-appropriate concrete downloader."""

    def __init__(self, settings: Settings):
        self._yt_dlp = YtDlpDownloader(settings)
        self._gallery_dl = GalleryDlDownloader(settings)

    def download(self, url: str, content_id: str) -> DownloadResult:
        domain = _registrable_domain(urlparse(url).netloc)
        if not any(domain == d or domain.endswith(f".{d}") for d in _INSTAGRAM_DOMAINS):
            return self._yt_dlp.download(url, content_id)
        try:
            return self._gallery_dl.download(url, content_id)
        except PostUnavailableError:
            raise
        except DownloadError as gallery_error:
            if is_refusal(gallery_error, url):
                raise
            try:
                return self._yt_dlp.download(url, content_id)
            except DownloadError as yt_dlp_error:
                raise DownloadError(f"{gallery_error}; then {yt_dlp_error}") from gallery_error

    def download_video(self, url: str, content_id: str) -> Path:
        # gallery-dl (Instagram) already returns video files; only yt-dlp is audio-only.
        return self._yt_dlp.download_video(url, content_id)

    def post_state(self, url: str) -> str:
        return self._gallery_dl.post_state(url)


def get_downloader(settings: Settings) -> Downloader:
    return DispatchingDownloader(settings)
