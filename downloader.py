import multiprocessing

if __name__ == "__main__":
    multiprocessing.freeze_support()

import base64
from contextlib import contextmanager
import os
import time
import sys
import tempfile
import functools
import importlib.metadata
import json
import re
import threading
import shutil
import subprocess
import urllib.error
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps
from packaging.version import Version

from download_engine import metadata as engine_metadata, start_engine

APP_ID = "AweDevMediaDownloader"
# Importing the provider registry also imports yt-dlp, so select the engine first.
# Spawned transfers inherit the parent's engine paths, including pending-restart cases.
if __name__ != "__mp_main__" and multiprocessing.parent_process() is None:
    engine_store = start_engine(APP_ID)

import webview
import yt_dlp
from media_downloader import (
    AdapterRegistry,
    DownloadCancelled,
    DownloadOptions,
    MediaDownloadService,
    Provider,
)
from media_downloader.adapters import (
    FacebookAdapter,
    InstagramAdapter,
    TikTokAdapter,
    YtDlpVideoAdapter,
)
from media_downloader.health import (
    MODE_DEFINITIONS,
    PROVIDER_LABELS,
    PROVIDER_SUMMARIES,
    UNSUPPORTED_MODES,
    assess_mode_health,
    provider_health,
)
from media_downloader.url_feedback import user_facing_media_error
from media_downloader.storage import SpaceMonitor, check_space, estimate, readable
from media_downloader.worker import isolated_download
from media_downloader.files import apply_file_times
from media_downloader.ocr_component import (
    OcrComponentCancelled,
    OcrComponentManager,
)
from media_downloader.ocr_postprocess import extract_visible_text
from media_downloader.transcription_component import (
    TranscriptionComponentCancelled,
    TranscriptionComponentManager,
)
from media_downloader.transcription_postprocess import create_transcripts

APP_NAME = "AweDev Media Downloader"
SUPPORT_URL = "https://ko-fi.com/awedev"
PROJECT_URL = "https://github.com/AweGuider/AweDev-Media-Downloader"
LINKTREE_URL = "https://linktr.ee/awedev"
TEST_URL = "https://www.youtube.com/watch?v=QDia3e12czc"
DEFAULT_RESOLUTION = "1080p"
DEFAULT_AUDIO_FORMAT = "MP3"
RESOLUTION_OPTIONS = ("Highest Available", "1080p", "720p", "480p", "360p")
AUDIO_FORMATS = ("MP3", "WAV", "AAC", "FLAC")
PREVIEW_IMAGE_SIZE = (480, 270)
MAX_THUMBNAIL_BYTES = 4 * 1024 * 1024

default_output_folder = os.path.join(os.path.expanduser("~"), "Downloads", "AweDev-Media-Downloads")
os.makedirs(default_output_folder, exist_ok=True)

def settings_path():
    settings_root = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(settings_root, APP_ID, "settings.json")

def load_settings():
    try:
        with open(settings_path(), "r", encoding="utf-8") as settings_file:
            data = json.load(settings_file)
    except (OSError, json.JSONDecodeError):
        return {}

    return data if isinstance(data, dict) else {}

saved_settings = load_settings()

# Use this as the initial output directory
saved_output_directory = saved_settings.get("output_directory")
output_directory = saved_output_directory if isinstance(saved_output_directory, str) and saved_output_directory else default_output_folder
try:
    os.makedirs(output_directory, exist_ok=True)
except OSError:
    output_directory = default_output_folder
    os.makedirs(output_directory, exist_ok=True)

APP_VERSION = "2.1.1"
STALE_MEI_AGE_SECONDS = 24 * 60 * 60
JS_RUNTIME_CANDIDATES = (
    ("deno", "deno", (2, 3, 0), True),
    ("node", "node", (22, 0, 0), False),
    ("bun", "bun", (1, 2, 11), True),
    ("quickjs", "qjs", (2023, 12, 9), False),
)

def app_runtime_dir():
    """Returns the PyInstaller extraction folder when frozen, otherwise the source folder."""
    return getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))

def app_resource_path(*parts):
    return os.path.join(app_runtime_dir(), *parts)

def ocr_component_manifest_path():
    configured_path = os.environ.get("AWEDEV_OCR_COMPONENT_MANIFEST")
    if configured_path:
        return configured_path
    release_manifest = app_resource_path("assets", "ocr-component.json")
    if os.path.isfile(release_manifest):
        return release_manifest
    return app_resource_path("assets", "ocr-component.unavailable.json")

def transcription_component_manifest_path():
    configured_path = os.environ.get("AWEDEV_TRANSCRIPTION_COMPONENT_MANIFEST")
    if configured_path:
        return configured_path
    release_manifest = app_resource_path("assets", "transcription-component.json")
    if os.path.isfile(release_manifest):
        return release_manifest
    return app_resource_path("assets", "transcription-component.unavailable.json")

ocr_component_manager = OcrComponentManager.from_manifest_path(
    Path(ocr_component_manifest_path()),
    APP_ID,
)
transcription_component_manager = TranscriptionComponentManager.from_manifest_path(
    Path(transcription_component_manifest_path()),
    APP_ID,
)


def binary_name(name):
    if os.name == "nt" and not name.lower().endswith(".exe"):
        return f"{name}.exe"
    return name

def bundled_binary_path(name):
    executable = binary_name(name)
    bundled_path = os.path.join(app_runtime_dir(), executable)
    if os.path.exists(bundled_path):
        return bundled_path
    return None

def resolve_windows_command(executable):
    if os.name != "nt":
        return None

    try:
        result = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                f"$cmd = Get-Command -Name '{executable}' -ErrorAction SilentlyContinue; if ($cmd) {{ $cmd.Source }}",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        return None

    candidate = result.stdout.strip().splitlines()[0] if result.stdout.strip() else None
    if candidate and os.path.exists(candidate):
        return candidate
    return None

@functools.lru_cache(maxsize=None)
def system_binary_path(name):
    executable = binary_name(name)
    return shutil.which(executable) or resolve_windows_command(executable)

def runtime_binary_path(name):
    return bundled_binary_path(name) or system_binary_path(name)

def runtime_binary_dir(*required_names):
    runtime_dir = app_runtime_dir()
    if all(os.path.exists(os.path.join(runtime_dir, binary_name(name))) for name in required_names):
        return runtime_dir

    resolved = [runtime_binary_path(name) for name in required_names]
    if all(resolved):
        directories = {os.path.dirname(path) for path in resolved}
        if len(directories) == 1:
            return directories.pop()

    return None

def prepend_runtime_tools_to_path():
    runtime_dir = app_runtime_dir()
    current_path = os.environ.get("PATH", "")
    if runtime_dir and runtime_dir not in current_path.split(os.pathsep):
        os.environ["PATH"] = runtime_dir + os.pathsep + current_path

def iter_js_runtime_candidates():
    for source, resolver in (("bundled", bundled_binary_path), ("system", system_binary_path)):
        for runtime_name, executable_name, min_version, needs_remote_components in JS_RUNTIME_CANDIDATES:
            runtime_path = resolver(executable_name)
            if runtime_path:
                yield {
                    "name": runtime_name,
                    "executable": executable_name,
                    "path": runtime_path,
                    "min_version": min_version,
                    "needs_remote_components": needs_remote_components,
                    "source": source,
                }

@functools.lru_cache(maxsize=1)
def selected_js_runtime():
    for runtime in iter_js_runtime_candidates():
        is_usable, version_line, _ = probe_js_runtime(runtime)
        if is_usable:
            runtime["version_line"] = version_line
            return runtime
    return None

def create_ytdlp_options(overrides=None):
    options = {"quiet": True}

    ffmpeg_dir = runtime_binary_dir("ffmpeg", "ffprobe")
    if ffmpeg_dir:
        options["ffmpeg_location"] = ffmpeg_dir

    runtime = selected_js_runtime()
    if runtime:
        options["js_runtimes"] = {runtime["name"]: {"path": runtime["path"]}}
        if runtime["needs_remote_components"]:
            options["remote_components"] = ["ejs:npm"]

    if overrides:
        options.update(overrides)

    return options

prepend_runtime_tools_to_path()

adapter_registry = AdapterRegistry([
    YtDlpVideoAdapter(
        provider=Provider.YOUTUBE,
        supported_hosts=("youtube.com", "youtu.be", "youtube-nocookie.com"),
        options_factory=create_ytdlp_options,
        display_name="YouTube",
    ),
    InstagramAdapter(create_ytdlp_options),
    FacebookAdapter(create_ytdlp_options),
    TikTokAdapter(create_ytdlp_options),
])
media_service = MediaDownloadService(adapter_registry)

def diagnostic(status, label, detail):
    return {"status": status, "label": label, "detail": detail}

def package_version(package_name):
    try:
        return importlib.metadata.version(package_name)
    except importlib.metadata.PackageNotFoundError:
        return None

def first_output_line(text):
    for line in text.splitlines():
        if line.strip():
            return clean_text(line.strip())
    return ""

def compact_version_line(line):
    words = line.split()
    if len(words) >= 3 and words[1].lower() == "version":
        return f"{words[0]} {words[2]}"
    return line[:120]

def js_runtime_version_arg(runtime_name):
    return "--help" if runtime_name == "quickjs" else "--version"

def run_command(args, timeout=5):
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

def parse_version_tuple(text):
    numbers = re.findall(r"\d+", text)
    return tuple(int(number) for number in numbers[:3])

def compare_versions(left, right):
    left_parts = parse_version_tuple(left)
    right_parts = parse_version_tuple(right)
    length = max(len(left_parts), len(right_parts))
    left_parts += (0,) * (length - len(left_parts))
    right_parts += (0,) * (length - len(right_parts))
    return (left_parts > right_parts) - (left_parts < right_parts)

def probe_js_runtime(runtime):
    try:
        result = run_command([runtime["path"], js_runtime_version_arg(runtime["name"])])
    except Exception as e:
        return False, "", f"{runtime['name']} found but could not run: {e}"

    if result.returncode != 0 and runtime["name"] != "quickjs":
        return False, "", f"{runtime['name']} returned {result.returncode}"

    version_line = first_output_line(result.stdout or result.stderr) or runtime["name"]
    return True, version_line, None

def check_binary_version(name):
    binary_path = runtime_binary_path(name)
    if not binary_path:
        return diagnostic("fail", name, "missing")

    try:
        result = run_command([binary_path, "-version"])
    except Exception as e:
        return diagnostic("fail", name, f"found but could not run: {e}")

    if result.returncode != 0:
        return diagnostic("fail", name, f"found but returned {result.returncode}")

    version_line = compact_version_line(first_output_line(result.stdout or result.stderr))
    source = "bundled" if bundled_binary_path(name) else "system"
    return diagnostic("pass", name, f"{version_line} ({source})")

def check_js_runtime():
    runtime = selected_js_runtime()
    if not runtime:
        failures = []
        for candidate in iter_js_runtime_candidates():
            _, _, error = probe_js_runtime(candidate)
            if error:
                failures.append(error)

        if failures:
            return diagnostic("fail", "JS runtime", "; ".join(failures[:2]))
        return diagnostic("fail", "JS runtime", "missing Deno, Node, Bun, or QuickJS")

    version_line = runtime.get("version_line") or runtime["name"]
    version_text = " ".join(re.findall(r"\d+(?:\.\d+)*", version_line)[:1])
    if version_text and runtime["min_version"]:
        min_text = ".".join(str(part) for part in runtime["min_version"])
        if compare_versions(version_text, min_text) < 0:
            return diagnostic("warn", "JS runtime", f"{version_line}; recommended >= {min_text}")

    return diagnostic("pass", "JS runtime", f"{version_line} ({runtime['source']})")

def check_package_latest(package_name, label, local_version):
    try:
        if package_name == "yt-dlp":
            data = engine_metadata(package_name)
        else:
            with urllib.request.urlopen(f"https://pypi.org/pypi/{package_name}/json", timeout=5) as response:
                data = json.loads(response.read().decode("utf-8"))
        latest_version = data["info"]["version"]
        if Version(local_version) < Version(latest_version):
            result = diagnostic("info", f"{label} update", f"local {local_version}, latest {latest_version}")
            result["latest"] = latest_version
            return result
    except Exception as e:
        return diagnostic("info", f"{label} update", f"could not check latest version: {e}")

    return diagnostic("pass", f"{label} update", f"local {local_version} is current")

def check_network():
    try:
        with urllib.request.urlopen("https://www.youtube.com/generate_204", timeout=5) as response:
            status_code = getattr(response, "status", response.getcode())
    except Exception as e:
        return diagnostic("warn", "YouTube network", f"reachability check failed: {e}")

    if 200 <= status_code < 400:
        return diagnostic("pass", "YouTube network", "reachable")
    return diagnostic("warn", "YouTube network", f"returned HTTP {status_code}")

def check_pyinstaller_temp_leftovers():
    temp_root = tempfile.gettempdir()
    current_runtime = os.path.realpath(app_runtime_dir())
    stale_count = 0

    try:
        entries = os.listdir(temp_root)
    except OSError as e:
        return diagnostic("warn", "Temp cleanup", f"could not inspect Temp: {e}")

    now = time.time()
    for entry in entries:
        if not entry.startswith("_MEI"):
            continue

        path = os.path.realpath(os.path.join(temp_root, entry))
        if path == current_runtime or not os.path.isdir(path):
            continue

        try:
            age = now - os.path.getmtime(path)
        except OSError:
            continue

        if age >= STALE_MEI_AGE_SECONDS:
            stale_count += 1

    if stale_count:
        return diagnostic("warn", "Temp cleanup", f"{stale_count} old PyInstaller temp folder(s) found")
    return diagnostic("pass", "Temp cleanup", "no old PyInstaller temp folders found")

def run_startup_diagnostics():
    results = [
        diagnostic("pass", "App", f"{APP_VERSION} ({'EXE' if getattr(sys, 'frozen', False) else 'source'})")
    ]

    registered_providers = set(adapter_registry.providers)
    for provider in Provider:
        provider_label = PROVIDER_LABELS[provider]
        status = "pass" if provider in registered_providers else "fail"
        detail = "registered" if status == "pass" else "missing"
        results.append(diagnostic(status, f"{provider_label} adapter", detail))

    ytdlp_version = getattr(yt_dlp.version, "__version__", None) or package_version("yt-dlp")
    if ytdlp_version:
        results.append(diagnostic("pass", "yt-dlp", ytdlp_version))
        results.append(check_package_latest("yt-dlp", "yt-dlp", ytdlp_version))
    else:
        results.append(diagnostic("fail", "yt-dlp", "version unknown"))

    ejs_version = package_version("yt-dlp-ejs")
    if ejs_version:
        results.append(diagnostic("pass", "yt-dlp-ejs", ejs_version))
    else:
        results.append(diagnostic("fail", "yt-dlp-ejs", "missing"))

    instaloader_version = package_version("instaloader")
    if instaloader_version:
        results.append(diagnostic("pass", "Instaloader", instaloader_version))
        results.append(check_package_latest("instaloader", "Instaloader", instaloader_version))
    else:
        results.append(diagnostic("fail", "Instaloader", "missing; Instagram posts are unavailable"))
        results.append(diagnostic("unknown", "Instaloader update", "installed version unavailable"))

    curl_cffi_version = package_version("curl-cffi")
    if curl_cffi_version:
        results.append(diagnostic("pass", "curl-cffi", curl_cffi_version))
    else:
        results.append(diagnostic("fail", "curl-cffi", "missing; TikTok downloads may be unavailable"))

    results.append(check_binary_version("ffmpeg"))
    results.append(check_binary_version("ffprobe"))
    results.append(check_js_runtime())
    results.append(check_network())
    results.append(check_pyinstaller_temp_leftovers())
    ocr_status = ocr_component_manager.status_text()
    ocr_state = (
        "warn"
        if ocr_component_manager.manifest.available
        and ocr_component_manager.install_directory.exists()
        and not ocr_component_manager.is_installed()
        else "pass"
    )
    results.append(diagnostic(ocr_state, "Optional OCR component", ocr_status))
    transcription_status = transcription_component_manager.status_text()
    transcription_state = (
        "warn"
        if transcription_component_manager.manifest.available
        and transcription_component_manager.install_directory.exists()
        and not transcription_component_manager.is_installed()
        else "pass"
    )
    results.append(diagnostic(
        transcription_state,
        "Optional transcription component",
        transcription_status,
    ))
    return results

def format_diagnostics(results, media_health=()):
    counts = {"pass": 0, "warn": 0, "fail": 0, "unknown": 0}
    for result in results:
        counts[result["status"]] = counts.get(result["status"], 0) + 1

    summary = f"Diagnostics: {counts['pass']} OK, {counts['warn']} warning(s), {counts['fail']} failure(s)"
    if counts["unknown"]:
        summary += f", {counts['unknown']} unknown"
    lines = [summary]
    labels = {"pass": "OK", "warn": "WARN", "fail": "FAIL", "unknown": "UNKNOWN", "info": "INFO"}
    for result in results:
        lines.append(f"[{labels[result['status']]}] {result['label']}: {result['detail']}")
    if media_health:
        lines.extend(("", "Media support:"))
        state_labels = {
            "pass": "READY",
            "warn": "LIMITED",
            "fail": "UNAVAILABLE",
            "checking": "CHECKING",
            "unknown": "UNKNOWN",
        }
        for mode in media_health:
            provider_label = PROVIDER_LABELS[mode.definition.provider]
            lines.append(
                f"[{state_labels[mode.status]}] {provider_label} — {mode.definition.label}: {mode.detail}"
            )
    return "\n".join(lines)


def run_provider_health_probe(definition):
    try:
        bundle = media_service.inspect(definition.probe_url)
        if bundle.provider != definition.provider or not bundle.items:
            raise ValueError("Representative media metadata was incomplete")
        return diagnostic("pass", definition.probe_check, "representative media inspected")
    except Exception as error:
        message = clean_text(user_facing_media_error(definition.probe_url, error)) or error.__class__.__name__
        status = "unknown" if probe_error_is_network_unknown(error, message) else "fail"
        return diagnostic(status, definition.probe_check, message)

def probe_error_is_network_unknown(error, message):
    lowered = message.lower()
    network_markers = (
        "failed to resolve",
        "name resolution",
        "network is unreachable",
        "no connection",
        "connection timed out",
        "connection aborted",
        "temporary failure in name resolution",
        "getaddrinfo failed",
    )
    if any(marker in lowered for marker in network_markers):
        return True
    for current in exception_chain(error):
        if isinstance(current, (TimeoutError, ConnectionError, urllib.error.URLError)):
            return True
        error_name = current.__class__.__name__.lower()
        if any(marker in error_name for marker in ("connectionerror", "timeout", "networkerror", "transporterror")):
            return True
    return False

def exception_chain(error):
    current = error
    seen = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def provider_display_status(provider, mode_health_results):
    if not mode_health_results:
        return "checking", "Checking..."

    status = provider_health(provider, mode_health_results)
    return status, {
        "pass": "Ready",
        "warn": "Limited",
        "fail": "Unavailable",
        "checking": "Checking...",
        "unknown": "Unknown",
    }[status]

def provider_detail_text(provider, mode_health_results):
    state_labels = {
        "pass": "Ready",
        "warn": "Limited",
        "fail": "Unavailable",
        "checking": "Checking...",
        "unknown": "Unknown",
    }
    lines = []
    matching_health = [mode for mode in mode_health_results if mode.definition.provider == provider]
    if matching_health:
        for mode in matching_health:
            line = f"{mode.definition.label}: {state_labels[mode.status]}"
            if mode.status != "pass":
                line += f" — {mode.detail}"
            lines.append(line)
    else:
        lines.extend(
            f"{mode.label}: Checking..."
            for mode in MODE_DEFINITIONS
            if mode.provider == provider
        )

    lines.extend(
        f"{label}: {detail}"
        for mode_provider, label, detail in UNSUPPORTED_MODES
        if mode_provider == provider
    )
    return "\n".join(lines)


def clean_text(text):
    """ Removes unwanted ANSI escape codes from yt-dlp output. """
    ansi_escape = re.compile(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])')
    return ansi_escape.sub('', text)

def format_duration(duration_seconds):
    if duration_seconds is None:
        return "Length: Unknown"

    try:
        total_seconds = int(duration_seconds)
    except (TypeError, ValueError):
        return "Length: Unknown"

    if total_seconds < 0:
        return "Length: Unknown"

    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)

    if hours:
        duration_parts = [f"{hours} hr"]
        if minutes or seconds:
            duration_parts.append(f"{minutes} min")
        if seconds:
            duration_parts.append(f"{seconds} sec")
    elif minutes:
        duration_parts = [f"{minutes} min"]
        if seconds:
            duration_parts.append(f"{seconds} sec")
    else:
        duration_parts = [f"{seconds} sec"]

    return f"Length: {' '.join(duration_parts)}"

def format_upload_date(upload_date, timestamp=None):
    if timestamp is not None:
        local = datetime.fromtimestamp(timestamp).astimezone()
        offset = local.strftime("%z")
        return f"{local:%Y-%m-%d, %H:%M:%S} (UTC{offset[:3]}:{offset[3:]})"
    if not upload_date:
        return ""

    try:
        return datetime.strptime(upload_date, "%Y%m%d").strftime("%Y-%m-%d")
    except ValueError:
        return ""

def clean_metadata_value(value):
    if not value:
        return ""
    return clean_text(str(value)).strip()

def format_live_status(info_dict):
    if info_dict.get("is_live"):
        return "Status: Live"

    live_status = info_dict.get("live_status")
    status_labels = {
        "is_live": "Status: Live",
        "is_upcoming": "Status: Upcoming",
        "was_live": "Status: Past live stream",
    }
    return status_labels.get(live_status, "")

def format_preview_details(media_info):
    details = []

    provider_labels = {
        "youtube": "YouTube",
        "instagram": "Instagram",
        "facebook": "Facebook",
        "tiktok": "TikTok",
    }
    provider = provider_labels.get(media_info.get("provider"))
    if provider:
        details.append(f"Source: {provider}")

    channel = media_info.get("channel")
    if channel:
        details.append(f"Creator: {channel}")

    upload_date_text = media_info.get("upload_date_text")
    if upload_date_text:
        details.append(f"Uploaded: {upload_date_text}")

    status_text = media_info.get("status_text")
    if status_text:
        details.append(status_text)

    return " | ".join(details)

def download_thumbnail_bytes(thumbnail_url):
    if not thumbnail_url:
        return None

    try:
        with urllib.request.urlopen(thumbnail_url, timeout=5) as response:
            thumbnail_bytes = response.read(MAX_THUMBNAIL_BYTES + 1)
    except Exception as e:
        print(f"Could not load preview thumbnail: {e}")
        return None

    if len(thumbnail_bytes) > MAX_THUMBNAIL_BYTES:
        print("Could not load preview thumbnail: image too large")
        return None

    return thumbnail_bytes

def build_media_info(bundle):
    title = clean_text(bundle.title or "Untitled media")
    thumbnail_url = bundle.thumbnail_url
    upload_date = bundle.upload_date
    resolutions = {
        resolution
        for item in bundle.items
        for resolution in item.resolutions
    }
    item_count = len(bundle.items)
    if bundle.media_type.value == "image":
        media_summary = f"Contents: {item_count} image{'s' if item_count != 1 else ''}"
    elif bundle.media_type.value == "mixed":
        media_summary = f"Contents: {item_count} media items"
    else:
        media_summary = format_duration(bundle.duration)

    return {
        "url": bundle.source_url,
        "title": title,
        "channel": clean_metadata_value(bundle.creator),
        "duration": bundle.duration,
        "duration_text": media_summary,
        "thumbnail_url": thumbnail_url,
        "thumbnail_bytes": download_thumbnail_bytes(thumbnail_url),
        "resolutions": sorted(
            resolutions,
            key=lambda value: int(value.replace("p", "")),
            reverse=True,
        ) or (["Highest Available"] if bundle.capabilities.quality_selection else ["Original"]),
        "upload_date": upload_date,
        "upload_date_text": format_upload_date(upload_date, bundle.upload_timestamp),
        "status_text": format_live_status({"live_status": bundle.live_status}),
        "provider": bundle.provider.value,
        "media_type": bundle.media_type.value,
        "item_count": item_count,
        "capabilities": bundle.capabilities,
        "bundle": bundle,
    }


def make_progress_hook(cancel_event, queue_status):
    """Creates a yt-dlp hook that reports progress to the desktop interface."""
    def hook(d):
        if cancel_event.is_set():
            raise DownloadCancelled("Download cancelled")

        if d["status"] == "downloading":
            percent = clean_text(d.get("_percent_str", "0%"))
            speed = clean_text(d.get("_speed_str", "N/A"))
            eta = clean_text(d.get("_eta_str", "Unknown"))
            queue_status(f"Progress: {percent}\nSpeed: {speed}\nETA: {eta}")
        elif d["status"] == "finished":
            queue_status("Processing downloaded file...")
        elif d["status"] == "converting":
            queue_status("Converting audio…")
        elif d["status"] == "merging":
            queue_status("Merging video and audio…")
        else:
            queue_status("Working...")

    return hook


def fetch_media_info(url):
    """Fetches normalized preview metadata for a supported URL."""
    try:
        bundle = media_service.inspect(url)
        return build_media_info(bundle), None
    except Exception as e:
        error_message = clean_text(user_facing_media_error(url, e)) or e.__class__.__name__
        print(f"❌ Error fetching media info: {error_message}")
        return None, error_message


def download_video(download_settings, cancel_event, queue_status):
    """Downloads inspected media through its registered provider adapter."""
    url = download_settings["url"]
    output_dir = download_settings["output_dir"]

    try:
        if cancel_event.is_set():
            raise DownloadCancelled("Download cancelled")
        bundle = download_settings.get("bundle") or media_service.inspect(url)
        options = DownloadOptions(
            output_directory=Path(output_dir),
            resolution=download_settings["resolution"],
            audio_only=download_settings["is_audio_only"],
            audio_format=download_settings["audio_format"],
            cleanup_enabled=download_settings["cleanup_enabled"],
            preserve_upload_date=download_settings["preserve_upload_date"],
            group_multi_item=download_settings["group_multi_item"],
            create_transcript=download_settings.get("create_transcript", False),
        )
        result = isolated_download(bundle, options, cancel_event, queue_status)
        output_files = tuple(result.files)
        warning_messages = list(result.timestamp_warnings)
        if download_settings.get("extract_visible_text"):
            queue_status("Extracting visible text...")
            try:
                ocr_files = extract_visible_text(
                    ocr_component_manager,
                    output_files,
                    cancel_event=cancel_event,
                    sample_fps=1.0,
                    max_frames=300,
                )
                output_files += ocr_files
            except OcrComponentCancelled:
                cancel_event.set()
            except Exception as error:
                warning_messages.append(
                    f"Visible-text extraction: {clean_text(str(error)) or error.__class__.__name__}"
                )
        if download_settings.get("create_transcript"):
            try:
                if cancel_event.is_set():
                    raise TranscriptionComponentCancelled("Download cancelled")
                queue_status("Creating speech transcript...")
                transcription_result = create_transcripts(
                    transcription_component_manager,
                    output_files,
                    source_files=result.transcript_sources,
                    cancel_event=cancel_event,
                )
                output_files += transcription_result.outputs
                warning_messages.extend(
                    f"Transcription: {warning}" for warning in transcription_result.warnings
                )
            except TranscriptionComponentCancelled:
                cancel_event.set()
            except Exception as error:
                warning_messages.append(
                    f"Transcription: {clean_text(str(error)) or error.__class__.__name__}"
                )
            finally:
                for source_path in result.transcript_sources:
                    try:
                        source_path.unlink(missing_ok=True)
                    except OSError as error:
                        warning_messages.append(f"Could not remove temporary captions: {error}")
        if cancel_event.is_set():
            warning_messages.append("Processing stopped. Downloaded media was kept.")
        if result.file_timestamp is not None:
            sidecars = output_files[len(result.files):]
            warning_messages.extend(apply_file_times(sidecars, result.file_timestamp))
        warning_message = "\n".join(warning_messages) or None
        return True, None, tuple(str(path) for path in output_files), warning_message

    except DownloadCancelled as e:
        print(f"Download cancelled: {e}")
        return False, str(e), None, None
    except Exception as e:
        error_message = clean_text(user_facing_media_error(url, e)) or e.__class__.__name__
        print(f"❌ Error downloading media: {error_message}")
        return False, error_message, None, None



COMPONENTS = {
    "ocr": (ocr_component_manager, "extract_visible_text"),
    "transcript": (transcription_component_manager, "create_transcript"),
}
DEFAULTS = {
    "selected_resolution": DEFAULT_RESOLUTION, "audio_format": DEFAULT_AUDIO_FORMAT,
    "audio_only": False, "delete_temp_files": True, "preserve_upload_date": True,
    "group_multi_item": True, "open_folder_after_download": False,
    "extract_visible_text": False, "create_transcript": False, "diagnostics_height": 151,
}


def thumbnail(data):
    if data:
        try:
            with Image.open(BytesIO(data)) as image:
                image.thumbnail(PREVIEW_IMAGE_SIZE)
                output = BytesIO()
                ImageOps.exif_transpose(image).convert("RGB").save(output, "JPEG", quality=90)
                return "data:image/jpeg;base64," + base64.b64encode(output.getvalue()).decode("ascii")
        except (OSError, ValueError, Image.DecompressionBombError):
            pass
    return ""


class Desktop:
    def __init__(self):
        self._lock = threading.RLock()
        self._settings = {**DEFAULTS, "output_directory": output_directory}
        self._apply(saved_settings)
        self._job = None
        self._download_id = None
        self._cancelled_id = None
        self._cancel = threading.Event()
        self._closing = False
        self._media = None
        self._request = 0
        self._results = []
        self._checking = False
        self._pending = None
        self._progress = ""

    def _apply(self, values):
        for key, default in DEFAULTS.items():
            value = values.get(key)
            if type(value) is not type(default):
                continue
            if key == "audio_format" and value not in AUDIO_FORMATS:
                continue
            if key == "diagnostics_height":
                value = max(80, min(value, 600))
            self._settings[key] = value
        for manager, key in COMPONENTS.values():
            if self._settings[key] and not manager.is_installed():
                self._settings[key] = False

    def save(self, values):
        with self._lock:
            self._apply(values)
            path = Path(settings_path())
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(self._settings, indent=2), encoding="utf-8")

    def initial(self):
        return dict(settings=self._settings.copy(), version=APP_VERSION, example=TEST_URL,
                    formats=AUDIO_FORMATS, resolutions=RESOLUTION_OPTIONS,
                    engine=yt_dlp.version.__version__, original=engine_store.base,
                    notice=engine_store.notice, active=bool(engine_store.active),
                    helper=package_version("yt-dlp-ejs"), certificates=package_version("certifi"),
                    components=self.components())

    def components(self):
        return {name: dict(installed=m.is_installed(), available=m.manifest.available,
                           status=m.status_text(), size=m.size_summary())
                for name, (m, _) in COMPONENTS.items()}

    def check(self):
        with self._lock:
            if self._checking:
                return
            self._checking = True
            self._results = []
        try:
            self._results = run_startup_diagnostics()
            with ThreadPoolExecutor(max_workers=len(MODE_DEFINITIONS)) as pool:
                probes = [pool.submit(run_provider_health_probe, mode) for mode in MODE_DEFINITIONS]
                for probe in as_completed(probes):
                    self._results.append(probe.result())
        finally:
            self._checking = False

    def _update(self):
        return next((r for r in self._results if r["label"] == "yt-dlp update"), {})

    def health(self):
        results = self._results.copy()
        modes = assess_mode_health(results) if results else ()
        providers = {}
        for provider in Provider:
            status, label = provider_display_status(provider, modes)
            providers[provider.value] = dict(status=status, label=label, summary=PROVIDER_SUMMARIES[provider],
                                             details=provider_detail_text(provider, modes))
        summary, _, log = format_diagnostics(results, modes).partition("\n")
        issues = any(r["status"] in ("warn", "fail", "unknown") for r in results)
        if not issues:
            summary = f"{sum(r['status'] == 'pass' for r in results)} checks passed"
        return dict(providers=providers, issues=issues, summary=summary.removeprefix("Diagnostics: "),
                    log=log, update=self._update(), checking=self._checking, pending=self._pending,
                    notices=[r["label"] + " · " + r["detail"] for r in results
                             if r.get("latest") and r["label"] != "yt-dlp update"])

    def inspect(self, url, request):
        with self._lock:
            if request <= self._request:
                return None
            self._request = request
            self._media = None
        info, error = fetch_media_info(url)
        with self._lock:
            if request != self._request:
                return None
            if not info:
                return {"error": error or "No media metadata returned."}
            self._media = info
        caps = info["capabilities"]
        return dict(title=info["title"], details=format_preview_details(info),
                    hasUploadTime=info["bundle"].upload_timestamp is not None,
                    duration=info["duration_text"].removeprefix("Length: "),
                    image=thumbnail(info["thumbnail_bytes"]), resolutions=info["resolutions"],
                    count=info["item_count"], audio=caps.audio_extraction, quality=caps.quality_selection,
                    transcript=caps.transcription, multi=caps.multi_item, kind=info["media_type"])

    def progress(self):
        return self._progress

    def _report(self, text):
        self._progress = text

    @contextmanager
    def _operation(self, name, download_id=None):
        with self._lock:
            if self._job or self._closing:
                raise RuntimeError("Wait for the current operation to finish.")
            self._job = name
            self._cancel = threading.Event()
            self._download_id = download_id
            if download_id is not None and download_id == self._cancelled_id:
                self._cancel.set()
            self._progress = "Preparing…"
        try:
            yield
        finally:
            with self._lock:
                self._job = None
                self._download_id = None
                close = self._closing
            if close:
                self._window.destroy()

    def cancel(self, download_id=None):
        with self._lock:
            # A click can arrive while the UI is still flushing settings.
            if download_id is not None:
                self._cancelled_id = download_id
                if download_id != self._download_id:
                    return
            self._cancel.set()

    def _on_close(self):
        with self._lock:
            if not self._job:
                self._closing = True
                return True
            if self._job != "engine":
                self._closing = True
                self.cancel()
            return False

    def engine(self, target):
        with self._operation("engine"):
            if target == "original":
                engine_store.rollback()
            else:
                if not engine_store.base or not target or target != self._update().get("latest") or self._pending:
                    raise ValueError("Check for updates again first.")
                engine_store.install(target, yt_dlp.version.__version__, self._report)
            self._pending = target

    def component(self, name, remove):
        manager, key = COMPONENTS[name]
        with self._operation(name):
            if remove:
                manager.remove()
            else:
                def progress(downloaded, total):
                    amount = f"{min(100, downloaded * 100 // total)}%" if total else f"{downloaded // 1048576} MB"
                    self._report(f"Downloading… {amount}")
                try:
                    manager.install(progress=progress, cancel_event=self._cancel)
                except (OcrComponentCancelled, TranscriptionComponentCancelled):
                    return False
            self.save({key: not remove})
            return True

    def storage(self, request, resolution, audio_format):
        with self._lock:
            if request != self._request or not self._media:
                return None
            bundle = self._media["bundle"]
            folder = self._settings["output_directory"]
        size = estimate(bundle, resolution, audio_format)
        free, issue = check_space(folder, size)
        return dict(size=readable(size.output) if size.output else None, exact=size.exact,
                    free=readable(free) if free is not None else None, issue=issue)

    def download(self, request, settings, download_id=None):
        with self._operation("download", download_id):
            if self._cancel.is_set():
                return dict(success=False, error="Download cancelled")
            with self._lock:
                info = self._media
                if request != self._request or not info:
                    raise ValueError("Check the link before downloading.")
                self.save(settings)
                options = self._settings.copy()
            caps = info["capabilities"]
            audio = options["audio_only"] and caps.audio_extraction
            job = dict(url=info["url"], bundle=info["bundle"], output_dir=options["output_directory"],
                       resolution=options["selected_resolution"], is_audio_only=audio,
                       audio_format=options["audio_format"].lower(), cleanup_enabled=options["delete_temp_files"],
                       preserve_upload_date=options["preserve_upload_date"], group_multi_item=options["group_multi_item"],
                       extract_visible_text=options["extract_visible_text"] and not audio,
                       create_transcript=options["create_transcript"] and caps.transcription)
            size = estimate(job["bundle"], job["resolution"], job["audio_format"] if audio else None)
            _, issue = check_space(job["output_dir"], size)
            if issue:
                return dict(success=False, error=issue)
            with SpaceMonitor(job["output_dir"], self._cancel) as monitor:
                success, error, paths, warning = download_video(job, self._cancel, self._report)
            if monitor.issue:
                if success:
                    warning = "\n".join(filter(None, (warning, monitor.issue)))
                else:
                    error = monitor.issue
            return dict(success=success, error=error, paths=paths, warning=warning,
                        stopped=success and self._cancel.is_set())

    def folder(self, action):
        folder = self._settings["output_directory"]
        if action == "open":
            if sys.platform == "win32":
                os.startfile(folder)
            else:
                subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", folder])
            return folder
        if action == "browse":
            selection = self._window.create_file_dialog(webview.FileDialog.FOLDER, directory=folder)
            if not selection:
                return folder
            folder = selection[0]
        elif action == "reset":
            folder = default_output_folder
        else:
            raise ValueError("Unknown folder operation")
        os.makedirs(folder, exist_ok=True)
        with self._lock:
            self._settings["output_directory"] = folder
            self.save({})
        return folder

    def external(self, name):
        link = {"project": PROJECT_URL, "issues": PROJECT_URL + "/issues", "author": LINKTREE_URL,
                "support": SUPPORT_URL}[name]
        try:
            if webbrowser.open(link, new=2):
                return None
        except webbrowser.Error:
            pass
        return link

    def paste(self):
        from System import Func, String
        from System.Windows.Forms import Clipboard
        return self._window.native.Invoke(Func[String](lambda: Clipboard.GetText()))


def configure_windows_host(window):
    from System.Windows.Forms import Screen
    form = window.native
    area = Screen.FromControl(form).WorkingArea
    form.Height = min(form.Height, area.Height)
    form.Width = min(form.Width, area.Width)

    def limit_navigation(sender, args):
        # Only the initial embedded document may use the Python bridge.
        if window.events.loaded.is_set():
            args.Cancel = True

    form.webview.NavigationStarting += limit_navigation


def desktop_html():
    assets = Path(app_resource_path("assets"))
    return (assets / "desktop.html").read_text(encoding="utf-8").replace(
        "/* desktop.js */", (assets / "desktop.js").read_text(encoding="utf-8"))


def create_desktop(api):
    webview.settings["ALLOW_FILE_URLS"] = False
    window = webview.create_window(APP_NAME, html=desktop_html(), js_api=api, width=860, height=830,
                                   min_size=(560, 420), text_select=True, background_color="#f3f6fa")
    api._window = window
    window.events.closing += api._on_close
    if sys.platform == "win32":
        window.events.before_show += configure_windows_host
    return window


if __name__ == "__main__":
    create_desktop(Desktop())
    webview.start(gui="edgechromium", icon=app_resource_path("assets", "app.ico"))
