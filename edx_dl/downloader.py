from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from rich.console import Console
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    TextColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)

from edx_dl import client as auth_client
from edx_dl.json_output import DownloadEvents, error_details

console = Console()

QUALITY_PREF = {
    "high": ["desktop_mp4", "mobile_low"],
    "medium": ["mobile_low", "desktop_mp4"],
    "low": ["mobile_low"],
}

GENERIC_VIDEO_NAMES = {"video", "video 1", "video 2", "video 3"}


def _sanitize(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*]', "_", name)
    name = re.sub(r"_+", "_", name).strip("_. ")
    return name[:200] or "untitled"


def _pick_video_url(encoded_videos: dict[str, Any], quality: str) -> tuple[str, str] | None:
    """Return (url, label) for the best matching video quality."""
    prefs = QUALITY_PREF.get(quality, QUALITY_PREF["high"])
    for key in prefs:
        entry = encoded_videos.get(key)
        if entry and entry.get("url"):
            return entry["url"], key
    return None


def _get_youtube_id(encoded_videos: dict[str, Any]) -> str | None:
    """Extract a YouTube video ID if the block only has YouTube sources."""
    yt = encoded_videos.get("youtube")
    if not yt:
        return None
    url = yt.get("url", "")
    m = re.search(r"(?:v=|youtu\.be/)([\w-]{11})", url)
    return m.group(1) if m else None


def _download_file(
    client: httpx.Client,
    url: str,
    dest: Path,
    progress: Progress | None,
    label: str,
    events: DownloadEvents | None = None,
) -> bool:
    """Stream-download *url* to *dest*. Skips if file already exists with nonzero size."""
    if dest.is_file() and dest.stat().st_size > 0:
        return False

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")

    with client.stream("GET", url, follow_redirects=True) as resp:
        resp.raise_for_status()
        total = int(resp.headers.get("content-length", 0)) or None
        task = progress.add_task(label, total=total) if progress is not None else None
        done = 0
        # Content-Length describes the encoded body; iter_bytes yields decoded bytes.
        encoding = resp.headers.get("content-encoding", "identity")
        decoded_total = total if encoding.lower() == "identity" else None
        try:
            with open(tmp, "wb") as f:
                for chunk in resp.iter_bytes(chunk_size=1024 * 64):
                    f.write(chunk)
                    if progress is not None and task is not None:
                        progress.update(task, advance=len(chunk))
                    if events is not None:
                        done += len(chunk)
                        events.progress(done, decoded_total)
            if events is not None and done == 0:
                raise ValueError("The response contained no file data.")
        finally:
            if progress is not None and task is not None:
                progress.remove_task(task)

    tmp.rename(dest)
    return True


def _download_youtube(yt_id: str, dest: Path, quality: str) -> bool:
    """Download a YouTube video via yt-dlp. Return False if the command fails."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fmt = "bestvideo[height<=720]+bestaudio/best[height<=720]" if quality == "high" else "bestvideo[height<=360]+bestaudio/best[height<=360]"
    url = f"https://www.youtube.com/watch?v={yt_id}"

    try:
        subprocess.run(
            ["yt-dlp", "-f", fmt, "--merge-output-format", "mp4", "-o", str(dest), url],
            check=True,
            capture_output=True,
        )
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def _smart_display_name(
    display_name: str,
    section_label: str,
    index: int,
    total_in_section: int,
) -> str:
    """Use section name as fallback when the video block has a generic name like 'Video'."""
    if display_name.strip().lower() not in GENERIC_VIDEO_NAMES:
        return display_name

    section_clean = re.sub(r"^\d+\s*-\s*", "", section_label).strip()
    if total_in_section == 1:
        return section_clean
    return f"{section_clean} - Part {index}"


def build_course_tree(
    blocks: dict[str, Any], root_id: str
) -> list[dict[str, Any]]:
    """
    Walk the block tree and return a flat list of downloadable items, each
    annotated with chapter/sequential names for folder structure.
    """
    items: list[dict[str, Any]] = []
    root = blocks[root_id]
    course_name = _sanitize(root.get("display_name", "course"))

    chapter_idx = 0
    for child_id in root.get("descendants", []):
        child = blocks.get(child_id, {})
        if child.get("type") != "chapter":
            continue
        chapter_idx += 1
        chapter_name = _sanitize(child.get("display_name", f"Chapter {chapter_idx}"))
        chapter_label = f"{chapter_idx:02d} - {chapter_name}"

        seq_idx = 0
        for seq_id in child.get("descendants", []):
            seq = blocks.get(seq_id, {})
            if seq.get("type") != "sequential":
                continue
            seq_idx += 1
            seq_name = _sanitize(seq.get("display_name", f"Section {seq_idx}"))
            seq_label = f"{seq_idx:02d} - {seq_name}"

            section_items: list[dict[str, Any]] = []
            _collect_videos(
                blocks, seq, section_items, course_name,
                chapter_label, seq_label, counter=[0],
            )

            total = len(section_items)
            for item in section_items:
                item["display_name"] = _smart_display_name(
                    item["display_name"], seq_label, item["index"], total,
                )
            items.extend(section_items)

    return items


def _collect_videos(
    blocks: dict[str, Any],
    node: dict[str, Any],
    items: list[dict[str, Any]],
    course_name: str,
    chapter_label: str,
    seq_label: str,
    counter: list[int],
) -> None:
    """Recursively collect video blocks under *node*."""
    if node.get("type") == "video":
        counter[0] += 1
        svd = node.get("student_view_data", {})
        items.append(
            {
                "course": course_name,
                "chapter": chapter_label,
                "section": seq_label,
                "index": counter[0],
                "display_name": node.get("display_name", f"Video {counter[0]}"),
                "encoded_videos": svd.get("encoded_videos", {}),
                "transcripts": svd.get("transcripts", {}),
                "only_on_web": svd.get("only_on_web", False),
            }
        )
        return

    for desc_id in node.get("descendants", []):
        desc = blocks.get(desc_id, {})
        _collect_videos(blocks, desc, items, course_name, chapter_label, seq_label, counter)


def _ensure_transcript_client(
    current: httpx.Client | None,
    token_holder: list[str],
) -> httpx.Client:
    """Return a transcript client with a valid token, refreshing if needed.

    Closes the old client and creates a new one if the token was refreshed.
    """
    old_token = token_holder[0]

    try:
        new_token, _ = auth_client.ensure_token()
    except Exception:
        new_token = old_token

    if current is not None and new_token == old_token:
        return current

    if current is not None:
        current.close()

    token_holder[0] = new_token
    return httpx.Client(
        timeout=30,
        headers={"Authorization": f"JWT {new_token}"},
        follow_redirects=True,
    )


@dataclass
class CourseFile:
    path: Path  # relative to the output directory
    label: str
    display_name: str
    url: str | None
    lang: str | None = None
    youtube_id: str | None = None
    web_only: bool = False


def _plan_files(
    items: list[dict[str, Any]], quality: str, langs: list[str]
) -> list[CourseFile]:
    files = []
    for item in items:
        folder = Path(item["course"]) / item["chapter"] / item["section"]
        name = item["display_name"]
        prefix = f"{item['index']:02d} - {_sanitize(name)}"
        short = f"{item['chapter'][:30]}/{prefix[:40]}"
        sources = item["encoded_videos"]
        pick = _pick_video_url(sources, quality)
        files.append(CourseFile(
            folder / f"{prefix}.mp4", short, name, pick[0] if pick else None,
            youtube_id=None if pick else _get_youtube_id(sources),
            web_only=item.get("only_on_web", False),
        ))
        for lang in langs:
            url = item["transcripts"].get(lang)
            if url:
                files.append(CourseFile(
                    folder / f"{prefix} [{lang}].srt", f"transcript [{lang}]",
                    f"{prefix} [{lang}]", url, lang=lang,
                ))
    return files


def _download_video(
    file: CourseFile,
    dest: Path,
    quality: str,
    http: httpx.Client,
    progress: Progress | None,
    events: DownloadEvents | None,
    log: Callable[[str], None],
) -> tuple[str, dict[str, Any] | None]:
    if (file.url or file.youtube_id) and dest.is_file() and dest.stat().st_size > 0:
        log(f"  [dim]skip (exists)[/dim] {file.label}")
        return "existing", None
    if file.url:
        log(f"  [green]downloading[/green] {file.label}")
        saved = _download_file(http, file.url, dest, progress, file.label, events)
        return "downloaded" if saved else "existing", None
    if file.youtube_id:
        if shutil.which("yt-dlp") is None:
            return "unavailable", {"code": "yt_dlp_missing", "message": "yt-dlp is not installed."}
        log(f"  [green]downloading (youtube)[/green] {file.label}")
        if _download_youtube(file.youtube_id, dest, quality):
            if events is None or (dest.is_file() and dest.stat().st_size > 0):
                return "downloaded", None
        log(f"  [red]yt-dlp failed[/red] {file.label}")
        return "failed", {"code": "yt_dlp_failed", "message": "yt-dlp failed to save the video."}
    if file.web_only:
        log(f"  [yellow]skip (web-only)[/yellow] {file.label}")
        return "unavailable", {"code": "web_only", "message": "Video is only available on the web."}
    log(f"  [yellow]no video URL[/yellow] {file.display_name}")
    return "unavailable", {"code": "no_video_source", "message": "No video source available."}


def download_course(
    items: list[dict[str, Any]],
    output_dir: Path,
    quality: str = "high",
    token: str = "",
    transcript_langs: list[str] | None = None,
    events: DownloadEvents | None = None,
) -> None:
    """Download the whole course in plan order, optionally reporting JSON events."""
    files = _plan_files(items, quality, ["en"] if transcript_langs is None else transcript_langs)
    if events is not None:
        events.start(len(files))
    if not files:
        if events is None:
            console.print("[yellow]No downloadable video content found.[/yellow]")
        return

    token_holder = [token]
    transcript_client: httpx.Client | None = None
    failed_transcripts: list[str] = []
    yt_dlp_warned = False

    def log(message: str) -> None:
        if events is None:
            console.print(message)

    progress = None if events else Progress(
        TextColumn("[bold blue]{task.description}"), BarColumn(), DownloadColumn(),
        TransferSpeedColumn(), TimeRemainingColumn(), console=console,
    )

    try:
        with (
            httpx.Client(timeout=httpx.Timeout(30, read=300), follow_redirects=True) as video_client,
            progress if progress is not None else nullcontext(),
        ):
            for file in files:
                dest = output_dir / file.path
                if events is not None:
                    events.start_file(file.path.as_posix(), file.lang)
                error = None
                try:
                    if file.lang is None:
                        status, error = _download_video(
                            file, dest, quality, video_client, progress, events, log
                        )
                        if events is None and error and error["code"] == "yt_dlp_missing":
                            if not yt_dlp_warned:
                                log(
                                    "\n  [yellow]Some videos are YouTube-only. "
                                    "Install yt-dlp to download them:[/yellow]"
                                    "\n  [dim]  pip install yt-dlp[/dim]\n"
                                )
                                yt_dlp_warned = True
                            log(f"  [yellow]skip (youtube, no yt-dlp)[/yellow] {file.label}")
                    elif dest.is_file() and dest.stat().st_size > 0:
                        status = "existing"
                    else:
                        transcript_client = _ensure_transcript_client(transcript_client, token_holder)
                        assert file.url is not None  # Only published transcript URLs enter the plan.
                        saved = _download_file(transcript_client, file.url, dest, progress, file.label, events)
                        status = "downloaded" if saved else "existing"
                except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError) as exc:
                    status = "failed"
                    error = error_details(exc)
                    if events is None:
                        if isinstance(exc, httpx.HTTPStatusError):
                            reason = str(exc.response.status_code)
                        elif isinstance(exc, httpx.TransportError) and file.lang is not None:
                            reason = "network error"
                        else:
                            raise
                        if file.lang is None:
                            log(f"  [red]failed ({reason})[/red] {file.label}")
                        else:
                            failed_transcripts.append(f"{file.display_name} ({reason})")
                if events is not None:
                    events.finish_file(status, error)
    finally:
        if transcript_client is not None:
            transcript_client.close()

    if failed_transcripts:
        log(f"\n[yellow]Failed to download {len(failed_transcripts)} transcript(s):[/yellow]")
        for name in failed_transcripts:
            log(f"  [dim]{name}[/dim]")
    log("\n[bold green]Download complete.[/bold green]")
