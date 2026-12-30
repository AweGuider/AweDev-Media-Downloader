import threading
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from media_downloader.errors import DownloadCancelled
from media_downloader.models import MediaBundle, MediaItem, MediaType, Provider
from media_downloader.storage import RESERVE, Estimate, SpaceMonitor, check_move, check_space, estimate


class StorageTests(unittest.TestCase):
    def setUp(self):
        item = MediaItem("1", MediaType.VIDEO, "Song", duration=10, formats=(
            dict(vcodec="none", acodec="opus", filesize=150000, asr=44100, audio_channels=2),
            dict(vcodec="vp9", acodec="none", height=720, filesize=1000000),
            dict(vcodec="vp9", acodec="none", height=1080, filesize_approx=2000000),
        ))
        self.bundle = MediaBundle(Provider.YOUTUBE, "https://example.com/song", "Song", items=(item,))

    def test_audio_outputs_and_peak(self):
        self.assertEqual(estimate(self.bundle, "720p", "wav"), Estimate(1764000, 1914000))
        for fmt in ("mp3", "aac"):
            self.assertEqual(estimate(self.bundle, "720p", fmt), Estimate(240000, 390000))
        self.assertLess(estimate(self.bundle, "720p", "flac").output, 1764000)

    def test_resolution_and_muxing(self):
        self.assertEqual(estimate(self.bundle, "720p"), Estimate(1240000, 2390000))
        self.assertEqual(estimate(self.bundle, "1080p"), Estimate(2240000, 4390000))

    def test_combined_stream_fallback_and_live(self):
        item = replace(self.bundle.items[0], formats=(dict(tbr=800, height=360),))
        bundle = replace(self.bundle, items=(item,))
        self.assertEqual(estimate(bundle, "720p"), Estimate(1000000, 1000000))
        self.assertEqual(estimate(replace(bundle, live_status="is_live"), "720p"), Estimate())

    def test_carousel_requires_all_sizes(self):
        pic = MediaItem("1", MediaType.IMAGE, "Pic", original_size=500)
        bundle = replace(self.bundle, items=(pic, pic))
        self.assertEqual(estimate(bundle, "Original"), Estimate(1000, 1000, True))
        partial = replace(bundle, items=(pic, replace(pic, original_size=None)))
        self.assertEqual(estimate(partial, "Original"), Estimate(None, 500))

    @patch("media_downloader.storage.tempfile.gettempdir", return_value="temp")
    @patch("media_downloader.storage.shutil.disk_usage")
    def test_separate_and_shared_drives(self, usage, _temp):
        usage.return_value = SimpleNamespace(free=RESERVE + 250)
        with patch.object(Path, "stat", return_value=SimpleNamespace(st_dev=1)):
            self.assertFalse(check_space("out", Estimate(200, 250))[1])
            self.assertTrue(check_space("out", Estimate(200, 251))[1])
        with patch.object(Path, "stat", autospec=True, side_effect=lambda p: SimpleNamespace(st_dev=str(p))):
            self.assertIn("temporary", check_space("out", Estimate(200, 251))[1])
            self.assertIn("destination", check_space("out", Estimate(251, 300))[1])
            file = SimpleNamespace(stat=lambda: SimpleNamespace(st_size=251))
            with self.assertRaises(DownloadCancelled):
                check_move(Path("temp"), Path("out"), [file])

    def test_monitor_requests_cancellation_for_unknown_size(self):
        cancel = threading.Event()
        with patch("media_downloader.storage.shutil.disk_usage", return_value=SimpleNamespace(free=1)):
            with SpaceMonitor(".", cancel) as monitor:
                self.assertTrue(cancel.wait(3))
                self.assertIn("Not enough space", monitor.issue)
