"""Estimate final media separately from the space needed during conversion."""
import math
import shutil
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

from .errors import DownloadCancelled

RESERVE = 64_000_000


@dataclass(frozen=True)
class Estimate:
    output: int | None = None
    staging: int = 0
    exact: bool = False


def _positive(value):
    return value if isinstance(value, (int, float)) and math.isfinite(value) and value > 0 else 0


def _bytes(stream, duration):
    rate = _positive(stream.get("tbr")) or _positive(stream.get("abr"))
    return int(_positive(stream.get("filesize")) or _positive(stream.get("filesize_approx"))
               or rate * 125 * duration)


def _item_size(item, duration, resolution, audio_format):
    if not item.formats and not audio_format:
        size = _positive(item.original_size)
        return Estimate(size or None, size, bool(size))

    # yt-dlp returns streams in ascending preference order. Mirror the adapter's
    # separate video + audio selection and its combined-stream fallback.
    streams = list(reversed(item.formats))
    audio = next((f for f in streams if f.get("vcodec") == "none" and f.get("acodec") != "none"), None)
    combined = [f for f in streams if "none" not in (f.get("vcodec"), f.get("acodec"))]
    if audio_format:
        source = audio or next(iter(combined), {})
        raw = _bytes(source, duration)
        if not duration:
            return Estimate(None, raw)
        if audio_format in ("wav", "flac"):
            rate = _positive(source.get("asr")) or 48000
            channels = _positive(source.get("audio_channels")) or 2
            pcm = int(rate * channels * 2 * duration)
            # FLAC compression varies with the signal. Show a typical size.
            output = pcm if audio_format == "wav" else int(pcm * .65)
        else:
            output = int(192000 / 8 * duration)
        return Estimate(output, raw + output)

    limit = int(resolution[:-1]) if resolution.endswith("p") and resolution[:-1].isdigit() else math.inf
    video = next((f for f in streams if f.get("vcodec") != "none"
                  and (f.get("acodec") == "none" or limit == math.inf)
                  and 0 < _positive(f.get("height")) <= limit), None)
    if video and video.get("acodec") == "none" and audio:
        picture = _bytes(video, duration)
        sound = _bytes(audio, duration)
        converted = int(duration * 24000) or sound
        output = picture + converted if picture and converted else None
        return Estimate(output, picture + sound + (output or 0))
    stream = next((f for f in combined if _positive(f.get("height")) <= limit), next(iter(combined), {}))
    size = _bytes(stream, duration)
    return Estimate(size or None, size, bool(_positive(stream.get("filesize"))))


def estimate(bundle, resolution, audio_format=None):
    if not bundle.items or bundle.live_status == "is_live":
        return Estimate()
    duration = bundle.duration if len(bundle.items) == 1 else None
    parts = [_item_size(item, _positive(item.duration or duration), resolution, audio_format)
             for item in bundle.items]
    total = sum(part.output for part in parts) if all(part.output for part in parts) else None
    return Estimate(total, sum(part.staging for part in parts), all(part.exact for part in parts))


def readable(size):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1000 or unit == "TB":
            return f"{size:.3g} {unit}" if size < 100 else f"{size:.0f} {unit}"
        size /= 1000


def space_issue(path, label, needed, free):
    if free >= needed + RESERVE:
        return ""
    drive = path.anchor or str(path)
    action = "Free space on this drive." if label != "Destination" else "Free space or choose another folder."
    return (f"Not enough space on {drive} for {label.lower()} files. "
            f"Need {readable(needed + RESERVE)} including a {readable(RESERVE)} reserve, "
            f"with {readable(free)} free. {action}")


def check_space(destination, size):
    temp = Path(tempfile.gettempdir())
    destination = Path(destination)
    try:
        available = shutil.disk_usage(destination).free
        shared = temp.stat().st_dev == destination.stat().st_dev
        scratch = available if shared else shutil.disk_usage(temp).free
    except OSError:
        return None, "Could not check storage. Verify the destination and temporary folders, then retry."
    if shared:
        needed = max(size.output or 0, size.staging)
        return available, space_issue(destination, "Download and temporary", needed, available)
    issue = space_issue(destination, "Destination", size.output or 0, available)
    if not issue:
        issue = space_issue(temp, "Temporary", size.staging, scratch)
    return available, issue


def check_move(staging, destination, files):
    shared = staging.stat().st_dev == destination.stat().st_dev
    needed = 0 if shared else sum(file.stat().st_size for file in files)
    issue = space_issue(destination, "Destination", needed, shutil.disk_usage(destination).free)
    if issue:
        raise DownloadCancelled(issue)


class SpaceMonitor:
    """Watch both volumes even during phases without download progress events."""

    def __init__(self, destination, cancel):
        self.destination = destination
        self.cancel = cancel
        self.issue = ""
        self.done = threading.Event()
        self.worker = threading.Thread(target=self._watch, daemon=True)

    def _watch(self):
        while not self.done.wait(.5) and not self.cancel.is_set():
            _, self.issue = check_space(self.destination, Estimate())
            if self.issue:
                self.cancel.set()
                return

    def __enter__(self):
        self.worker.start()
        return self

    def __exit__(self, *exc):
        self.done.set()
        self.worker.join()
