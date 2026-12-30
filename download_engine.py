"""Per-user, restart-only yt-dlp updates. Wheels stay intact for offline verification."""
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import urllib.request
from urllib.parse import urlsplit
from zipfile import ZipFile

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import Version


PACKAGES = ("yt-dlp", "yt-dlp-ejs", "certifi")
MAX_WHEEL = 16 * 1024 * 1024
TEST_FLAG = "--test-download-engine"


def stable(value):
    version = Version(value)
    if version.is_prerelease or version.local or str(version) != value:
        raise ValueError("Only official stable releases are supported.")
    return version


def metadata(package, version=None):
    if package not in PACKAGES:
        raise ValueError("Unexpected engine package.")
    suffix = f"/{stable(version)}" if version else ""
    url = f"https://pypi.org/pypi/{package}{suffix}/json"
    with urllib.request.urlopen(url, timeout=5) as response:
        if response.url != url:
            raise ValueError("Unexpected PyPI redirect.")
        data = json.loads(response.read(8 * 1024 * 1024))
    info = data["info"]
    if canonicalize_name(info["name"]) != package or info.get("yanked"):
        raise ValueError(f"Invalid or withdrawn {package} release.")
    found = stable(info["version"])
    if version and found != Version(version):
        raise ValueError(f"Unexpected {package} version.")
    return data


def requirements(info):
    for line in info.get("requires_dist") or ():
        req = Requirement(line)
        if not req.marker or any(req.marker.evaluate({"extra": extra})
                                 for extra in ("", "default", "curl-cffi")):
            yield req


def resolve(target, current):
    if stable(target) <= Version(current):
        raise ValueError("The engine update must be newer than the running version.")
    engine = metadata("yt-dlp", target)
    pins = [s for req in requirements(engine["info"])
            if canonicalize_name(req.name) == "yt-dlp-ejs" for s in req.specifier
            if s.operator == "=="]
    if len(pins) != 1:
        raise ValueError("No compatible EJS version was specified. Check for an app release.")
    releases = [engine, metadata("yt-dlp-ejs", pins[0].version), metadata("certifi")]
    versions = {name: data["info"]["version"] for name, data in zip(PACKAGES, releases)}
    for data in releases:
        info = data["info"]
        for req in requirements(info):
            name = canonicalize_name(req.name)
            try:
                version = versions.get(name) or importlib.metadata.version(name)
            except importlib.metadata.PackageNotFoundError:
                version = None
            if req.url or not version or version not in req.specifier:
                raise ValueError(f"This engine needs {req}. Check for a newer app release.")
    return [select_wheel(data) for data in releases]


def select_wheel(data):
    info = data["info"]
    expected = canonicalize_name(info["name"]).replace("-", "_") + "-" + info["version"] + "-py3-none-any.whl"
    for item in data["urls"]:
        if item.get("yanked") or item["filename"] != expected:
            continue
        path = urlsplit(item["url"])
        python = item.get("requires_python") or info.get("requires_python") or ""
        if (path.scheme == "https" and path.netloc == "files.pythonhosted.org"
                and path.path.endswith("/" + item["filename"])
                and 0 < item["size"] <= MAX_WHEEL
                and ".".join(map(str, sys.version_info[:3])) in SpecifierSet(python)):
            return item
    raise ValueError(f"No compatible {info['name']} package. Check for a newer app release.")


def verify(directory, record):
    paths = []
    for package in PACKAGES:
        filename, digest = record[package]
        module = package.replace("-", "_")
        if not re.fullmatch(module + r"-[0-9.]+(?:post\d+)?-py3-none-any\.whl", filename):
            raise ValueError("Invalid engine filename.")
        path = directory / filename
        if path.stat().st_size > MAX_WHEEL or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError(f"{package} failed SHA-256 verification.")
        with ZipFile(path) as wheel:
            files = wheel.infolist()
            if sum(item.file_size for item in files) > 80 * 1024 * 1024:
                raise ValueError("Engine package exceeds the unpacked size limit.")
            stem = filename.removesuffix("-py3-none-any.whl")
            for item in files:
                if not item.filename.startswith((module + "/", stem + ".dist-info/", stem + ".data/data/share/")):
                    raise ValueError(f"Unexpected file in {package}.")
        paths.append(str(path))
    return paths


def load(directory, record):
    paths = verify(directory, record)
    before = set(sys.modules)
    sys.path[:0] = paths
    try:
        import certifi
        import yt_dlp
        import yt_dlp_ejs.yt.solver

        for module, path in zip((yt_dlp, yt_dlp_ejs, certifi), paths):
            if not module.__file__.startswith(path + os.sep):
                raise ValueError("The updated engine could not be loaded in isolation.")
        if (Version(yt_dlp.version.__version__) != parse_wheel_filename(Path(paths[0]).name)[1]
                or Version(yt_dlp_ejs.version) != parse_wheel_filename(Path(paths[1]).name)[1]
                or not yt_dlp_ejs.yt.solver.core() or not yt_dlp_ejs.yt.solver.lib()
                or not Path(certifi.where()).is_file()):
            raise ValueError("The engine or its resources failed validation.")
        with yt_dlp.YoutubeDL({"quiet": True, "cachedir": False}) as ydl:
            ydl.get_info_extractor("Youtube")
    except (Exception, SystemExit):
        del sys.path[:len(paths)]
        for name in set(sys.modules) - before:
            if name.split(".")[0] in ("yt_dlp", "yt_dlp_ejs", "certifi"):
                sys.modules.pop(name, None)
        raise


class EngineStore:
    def __init__(self, root):
        self.root = Path(root)
        self.pointer = self.root / "active.json"
        try:
            self.base = importlib.metadata.version("yt-dlp")
        except importlib.metadata.PackageNotFoundError:
            self.base = None
        self.active = False
        self.notice = ""

    def activate(self):
        try:
            if not self.base:
                self.notice = "Missing original engine metadata. Reinstall the app to enable updates."
                return
            if not self.pointer.exists():
                return
            record = json.loads(self.pointer.read_text(encoding="utf-8"))
            if record == {}:
                return
            name = record["folder"]
            if not re.fullmatch(r"engine-[a-z0-9_]+", name):
                raise ValueError("Invalid engine directory.")
            if parse_wheel_filename(record["yt-dlp"][0])[1] <= Version(self.base):
                return
            load(self.root / name, record)
            self.active = True
        except (Exception, SystemExit) as exc:
            self.notice = f"Using the original engine. Update could not load ({exc})."

    def _select(self, record):
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            file = Path(tmp) / "active.json"
            file.write_text(json.dumps(record), encoding="utf-8")
            file.replace(self.pointer)

    def rollback(self):
        self._select({})

    def install(self, target, current, progress):
        progress("Checking compatibility…")
        wheels = resolve(target, current)
        self.root.mkdir(parents=True, exist_ok=True)
        total = sum(w["size"] for w in wheels)
        received = 0
        with tempfile.TemporaryDirectory(dir=self.root, prefix="stage-") as tmp:
            directory = Path(tmp)
            record = {"folder": "engine-" + directory.name.removeprefix("stage-")}
            for package, wheel in zip(PACKAGES, wheels):
                record[package] = [wheel["filename"], wheel["digests"]["sha256"]]
                with urllib.request.urlopen(wheel["url"], timeout=15) as response:
                    if response.url != wheel["url"]:
                        raise ValueError("Unexpected download redirect.")
                    with (directory / wheel["filename"]).open("xb") as out:
                        while chunk := response.read(128 * 1024):
                            if out.tell() + len(chunk) > wheel["size"]:
                                raise ValueError("Unexpected package size.")
                            out.write(chunk)
                            received += len(chunk)
                            progress(f"Downloading {package}  {received * 100 // total}%")
                        if out.tell() != wheel["size"]:
                            raise ValueError(f"Incomplete {package} download.")
            progress("Verifying packages and testing the engine…")
            verify(directory, record)
            command = [sys.executable]
            if not getattr(sys, "frozen", False):
                command.append(str(Path(__file__).with_name("downloader.py")))
            result = subprocess.run(
                [*command, TEST_FLAG, directory.name, json.dumps(record)], timeout=45,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if result.returncode:
                raise ValueError("Engine self-test failed. Check for a newer app release.")
            verify(directory, record)
            directory.rename(self.root / record["folder"])
            self._select(record)


def start_engine(app_id):
    root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share")
    store = EngineStore(root / app_id / "components" / "engine")
    if sys.argv[1:2] == [TEST_FLAG]:
        try:
            if not re.fullmatch(r"stage-[a-z0-9_]+", sys.argv[2]):
                raise ValueError("Invalid staging directory.")
            load(store.root / sys.argv[2], json.loads(sys.argv[3]))
        except (Exception, SystemExit) as exc:
            if sys.stderr:
                print(exc, file=sys.stderr)
            raise SystemExit(1)
        raise SystemExit(0)
    store.activate()
    return store
