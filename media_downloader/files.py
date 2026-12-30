import ctypes
import os
import time
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path

from .storage import check_move


def sanitize_filename(filename: str, fallback: str = "output") -> str:
    sanitized = re.sub(r'[<>:"/\\|?*]', "_", filename).strip().rstrip(".")
    return sanitized[:180] or fallback


def media_output_stem(title: str, media_id: str | None) -> str:
    safe_title = sanitize_filename(title)
    safe_id = sanitize_filename(str(media_id), fallback="")[:64] if media_id else ""
    identifier = f"[{safe_id}]" if safe_id else ""
    if not identifier or safe_title.endswith(identifier):
        return safe_title

    suffix = f" {identifier}"
    title_limit = max(1, 180 - len(suffix))
    return f"{safe_title[:title_limit].rstrip()}{suffix}"


def unique_destination_path(directory: Path, filename: str) -> Path:
    candidate = directory / filename
    stem = candidate.stem
    suffix = candidate.suffix
    counter = 1

    while candidate.exists():
        candidate = directory / f"{stem} ({counter}){suffix}"
        counter += 1

    return candidate


def unique_destination_directory(directory: Path, name: str) -> Path:
    name = sanitize_filename(name)
    candidate = directory / name
    counter = 1

    while candidate.exists():
        candidate = directory / f"{name} ({counter})"
        counter += 1

    return candidate


def write_description_sidecar(
    staging_directory: Path,
    base_name: str,
    description: str | None,
) -> Path | None:
    if not description or not description.strip():
        return None

    sidecar_path = unique_destination_path(
        staging_directory,
        f"{sanitize_filename(base_name)}.txt",
    )
    sidecar_path.write_text(description, encoding="utf-8", newline="")
    return sidecar_path


def move_downloads(
    staging_directory: Path,
    output_directory: Path,
    group_name: str | None = None,
) -> tuple[Path, ...]:
    output_directory.mkdir(parents=True, exist_ok=True)
    files = sorted(
        path for path in staging_directory.iterdir()
        if path.is_file() and path.suffix not in {".part", ".ytdl"}
    )
    if not files:
        raise FileNotFoundError("The downloader did not produce an output file")
    check_move(staging_directory, output_directory, files)

    destination_directory = output_directory
    if group_name:
        destination_directory = unique_destination_directory(output_directory, group_name)
        destination_directory.mkdir()

    destinations = []
    for source in files:
        destination = unique_destination_path(destination_directory, source.name)
        shutil.move(str(source), str(destination))
        destinations.append(destination)
    return tuple(destinations)


def valid_timestamp(value):
    try:
        seconds = float(value)
        datetime.fromtimestamp(seconds, timezone.utc)
    except (ValueError, TypeError, OverflowError, OSError):
        return None
    return seconds if seconds > 0 else None


def _set_creation_time(path, timestamp):
    # Use a pointer-sized Windows handle. Leave last access and last write alone.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = ctypes.c_void_p
    handle = kernel.CreateFileW(str(path), 0x100, 7, None, 3, 0, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    handle = ctypes.c_void_p(handle)
    try:
        ticks = ctypes.c_int64(round(timestamp * 10_000_000) + 116444736000000000)
        if not kernel.SetFileTime(handle, ctypes.byref(ticks), None, None):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.CloseHandle(handle)


def apply_file_times(paths, timestamp):
    warnings = []
    for path in paths:
        try:
            os.utime(path, ns=(path.stat().st_atime_ns, round(timestamp * 1_000_000_000)))
            if os.name == "nt":
                _set_creation_time(path, timestamp)
        except (OSError, OverflowError, ValueError) as error:
            warnings.append(f"Could not set file times for {path.name}: {error}")
    return tuple(warnings)


def finalize_downloads(paths, bundle, options):
    timestamp = bundle.upload_timestamp if options.preserve_upload_date else None
    if timestamp is None:
        timestamp = time.time()
    return timestamp, apply_file_times(paths, timestamp)
