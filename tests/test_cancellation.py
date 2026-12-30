import ctypes
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from media_downloader import DownloadCancelled, DownloadOptions, DownloadResult, MediaBundle, Provider, worker


def blocked_transfer(bundle, options, report):
    (options.output_directory / "example.mp4").write_bytes(b"unfinished copy")
    with (Path(tempfile.gettempdir()) / "example.part").open("wb") as stream:
        stream.write(b"unfinished download")
        report("blocked")
        time.sleep(10)


def local_media(bundle, options, report):
    import yt_dlp
    from yt_dlp.utils import Popen
    from downloader import adapter_registry

    root = Path(bundle.creator)
    adapter = adapter_registry.resolve(bundle.source_url)
    original = adapter._options_factory
    start = Popen.__init__

    def configure(settings):
        settings["enable_file_urls"] = True
        settings["noprogress"] = True
        if bundle.title == "Transfer":
            settings["ratelimit"] = 16000
        if bundle.title == "Slow":
            settings["postprocessor_args"] = {"extractaudio+ffmpeg_i": ["-re"], "merger+ffmpeg_i": ["-re"]}
        return original(settings)

    def download(ydl, urls):
        ydl.process_ie_result(dict(id="1", title=bundle.title, extractor="test", extractor_key="Test",
            formats=[
                dict(url=(root / "audio.m4a").as_uri(), format_id="a", acodec="aac", vcodec="none"),
                dict(url=(root / "video.mp4").as_uri(), format_id="v", vcodec="mpeg4", acodec="none", height=64),
            ]))

    def observe(process, args, *rest, **kwargs):
        start(process, args, *rest, **kwargs)
        if "-re" in args:
            output = Path(args[-1].removeprefix("file:"))
            for _ in range(100):
                if output.exists() and process.poll() is None:
                    report(f"ffmpeg {process.pid}")
                    break
                time.sleep(.02)

    with patch.object(adapter, "_options_factory", configure), \
            patch.object(yt_dlp.YoutubeDL, "download", download), patch.object(Popen, "__init__", observe):
        return worker._transfer(bundle, options, report)


class CancellationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.output = self.root / "output"
        self.output.mkdir()
        self.existing = self.output / "example.mp4"
        self.existing.write_bytes(b"original")
        self.cancel = threading.Event()
        self.options = DownloadOptions(self.output, cleanup_enabled=False)
        self.url = "https://www.youtube.com/watch?v=example"
        self.bundle = MediaBundle(Provider.YOUTUBE, self.url, "Slow", creator=temp.name)

    def test_blocked_transfer_removes_only_job_files_even_with_cleanup_off(self):
        with patch.object(tempfile, "tempdir", str(self.root)), patch.object(worker, "_transfer", blocked_transfer):
            with self.assertRaisesRegex(DownloadCancelled, "Download cancelled"):
                worker.isolated_download(self.bundle, self.options, self.cancel, lambda _: self.cancel.set())
        self.assertEqual(list(self.root.iterdir()), [self.output])
        self.assertEqual(list(self.output.iterdir()), [self.existing])
        self.assertEqual(self.existing.read_bytes(), b"original")

    def test_grouped_download_preserves_existing_folder(self):
        def finish(scratch, bundle, options, cancel, report):
            folder = options.output_directory / "Group"
            folder.mkdir()
            files = (folder / "a.jpg", folder / "b.jpg")
            for path in files:
                path.touch()
            return DownloadResult(files)

        (self.output / "Group").mkdir()
        with patch.object(worker, "_supervise", finish):
            result = worker.isolated_download(self.bundle, self.options, self.cancel, lambda _: None)
        self.assertEqual(list((self.output / "Group").iterdir()), [])
        self.assertEqual(result.files, tuple(sorted((self.output / "Group (1)").iterdir())))

    def test_component_child_uses_request_scratch_and_stops(self):
        real_popen = subprocess.Popen
        script = """import subprocess, sys
subprocess.run([sys.executable, '-c', '''
import tempfile, time
from pathlib import Path
with (Path(tempfile.gettempdir()) / "frames.tmp").open("w") as file:
    time.sleep(8)
'''])
"""
        def launch(args, **kwargs):
            if args[0] == "test-component":
                args = [sys.executable, "-c", script]
            return real_popen(args, **kwargs)

        with tempfile.TemporaryDirectory(dir=self.root) as scratch:
            marker = Path(scratch) / "frames.tmp"
            with patch.object(subprocess, "Popen", launch), patch.object(self.cancel, "is_set", marker.exists):
                start = time.monotonic()
                with self.assertRaises(DownloadCancelled):
                    worker.run_component("test-component", Path(scratch) / "request.json", self.cancel, DownloadCancelled)
                self.assertLess(time.monotonic() - start, 6)
                self.assertTrue(marker.exists())

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg and ffprobe")
    def test_real_conversion_merge_and_retry(self):
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "sine=duration=12",
                        "-f", "lavfi", "-i", "color=size=64x64:duration=12", "-map", "0:a", "-c:a", "aac",
                        str(self.root / "audio.m4a"), "-map", "1:v", "-c:v", "mpeg4", str(self.root / "video.mp4")],
                       check=True, timeout=15)
        env = dict.fromkeys(("APPDATA", "LOCALAPPDATA", "USERPROFILE", "HOME"), str(self.root))
        with patch.dict(os.environ, env), patch.object(worker, "_transfer", local_media), \
                patch.object(tempfile, "tempdir", str(self.root)):
            transfer = MediaBundle(Provider.YOUTUBE, self.url, "Transfer", creator=str(self.root))

            def cancel_partial(message):
                if message.startswith("Progress:") and any(self.root.glob("awedev-job-*/*/*.part")):
                    self.cancel.set()

            with self.assertRaises(DownloadCancelled):
                worker.isolated_download(transfer, self.options, self.cancel, cancel_partial)
            self.assertEqual(list(self.root.glob("awedev-job-*")), [])
            self.assertEqual(list(self.output.iterdir()), [self.existing])

            for audio, phase in [(True, "Converting audio"), (False, "Merging video and audio")]:
                with self.subTest(phase=phase):
                    self.cancel.clear()
                    messages = []

                    def report(message):
                        messages.append(message)
                        if message.startswith("ffmpeg "):
                            self.cancel_time = time.monotonic()
                            self.cancel.set()

                    options = DownloadOptions(self.output, audio_only=audio, audio_format="wav")
                    with self.assertRaises(DownloadCancelled):
                        worker.isolated_download(self.bundle, options, self.cancel, report)
                    self.assertLess(time.monotonic() - self.cancel_time, 3)
                    self.assertTrue(any(m.startswith(phase) for m in messages), messages)
                    self.assertEqual(list(self.root.glob("awedev-job-*")), [])
                    self.assertEqual(list(self.output.iterdir()), [self.existing])
                    if os.name == "nt":
                        pid = int(messages[-1].split()[1])
                        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
                        kernel.OpenProcess.restype = ctypes.c_void_p
                        handle = ctypes.c_void_p(kernel.OpenProcess(0x100000, False, pid))
                        if handle:
                            try:
                                self.assertEqual(kernel.WaitForSingleObject(handle, 1000), 0)
                            finally:
                                kernel.CloseHandle(handle)

            bundle = MediaBundle(Provider.YOUTUBE, self.url, "Retry", creator=str(self.root), upload_timestamp=1616645667)
            self.cancel.clear()
            result = worker.isolated_download(bundle, options, self.cancel, lambda _: None)
            self.assertEqual(result.files, (self.output / "Retry.mp4",))
            self.assertEqual(result.files[0].stat().st_mtime, bundle.upload_timestamp)
            streams = subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type",
                                               "-of", "csv=p=0", str(result.files[0])], text=True, timeout=5)
            self.assertEqual(set(streams.split()), {"audio", "video"})
