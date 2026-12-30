import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from media_downloader.models import DownloadCapabilities, MediaBundle, MediaItem, MediaType, Provider


class DesktopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        profile = tempfile.TemporaryDirectory()
        cls.addClassCleanup(profile.cleanup)
        env = patch.dict(os.environ, dict.fromkeys(("APPDATA", "LOCALAPPDATA", "USERPROFILE", "HOME"), profile.name))
        env.start()
        cls.addClassCleanup(env.stop)
        import downloader
        cls.app = downloader

    def setUp(self):
        self.api = self.app.Desktop()
        self.video = MediaBundle(
            Provider.YOUTUBE, "https://example.com/song", "Song",
            items=(MediaItem("1", MediaType.VIDEO, "Song", duration=10, resolutions=("1080p", "720p")),),
            capabilities=DownloadCapabilities(audio_extraction=True, quality_selection=True, transcription=True),
        )

    def test_audio_job_progress_and_cancel(self):
        def fake_download(job, cancel, report):
            self.assertTrue(job["is_audio_only"])
            self.assertEqual(job["audio_format"], "wav")
            self.assertFalse(job["extract_visible_text"])
            hook = self.app.make_progress_hook(cancel, report)
            hook({"status": "downloading", "_percent_str": "23.5%"})
            self.assertIn("23.5%", self.api.progress())
            self.api.cancel()
            with self.assertRaises(self.app.DownloadCancelled):
                hook({"status": "downloading"})
            return False, "Download cancelled", None, None

        with patch.object(self.app.media_service, "inspect", return_value=self.video), \
                patch.object(self.app, "download_video", fake_download), \
                patch.object(self.app.ocr_component_manager, "is_installed", return_value=True):
            self.api.inspect(self.video.source_url, 1)
            result = self.api.download(1, dict(audio_only=True, audio_format="WAV", extract_visible_text=True))
            self.assertEqual(result["error"], "Download cancelled")
            self.assertEqual(self.app.load_settings()["audio_format"], "WAV")
            self.assertIsNone(self.api._job)

    def test_early_cancel_does_not_cancel_next_download(self):
        self.api.cancel(1)
        self.assertEqual(self.api.download(1, {}, 1)["error"], "Download cancelled")
        with self.api._operation("download", 2):
            self.api.cancel(1)
            self.assertFalse(self.api._cancel.is_set())
            self.api.cancel(2)
            self.assertTrue(self.api._cancel.is_set())

    def test_close_waits_for_cancelled_job(self):
        with patch.object(self.api, "_window", create=True) as window:
            with self.api._operation("download", 1):
                self.assertFalse(self.api._on_close())
                self.assertTrue(self.api._cancel.is_set())
                window.destroy.assert_not_called()
            window.destroy.assert_called_once()

    def test_space_rechecked_before_start(self):
        with patch.object(self.app.media_service, "inspect", return_value=self.video), \
                patch.object(self.app, "download_video") as job:
            self.api.inspect(self.video.source_url, 1)
            self.assertEqual(self.api.storage(1, "720p", "wav")["size"], "1.92 MB")
            with patch.object(self.app, "check_space", return_value=(0, "Not enough space")):
                self.assertEqual(self.api.download(1, {})["error"], "Not enough space")
            job.assert_not_called()

    def test_generated_sidecars_follow_media_timestamp(self):
        with tempfile.TemporaryDirectory() as root:
            media, ocr, transcript = (Path(root) / name for name in ("film.mp4", "film.ocr.txt", "film.transcript.txt"))
            for path in (media, ocr, transcript):
                path.touch()
            stamp = 1616645667
            result = SimpleNamespace(files=(media,), file_timestamp=stamp, timestamp_warnings=(), transcript_sources=())
            text = SimpleNamespace(outputs=(transcript,), warnings=())
            with patch.object(self.app.media_service, "inspect", return_value=self.video), \
                    patch.object(self.app, "isolated_download", return_value=result), \
                    patch.object(self.app.ocr_component_manager, "is_installed", return_value=True), \
                    patch.object(self.app.transcription_component_manager, "is_installed", return_value=True), \
                    patch.object(self.app, "extract_visible_text", return_value=(ocr,)), \
                    patch.object(self.app, "create_transcripts", return_value=text):
                self.api.inspect(self.video.source_url, 1)
                response = self.api.download(1, dict(create_transcript=True, extract_visible_text=True))
                self.assertTrue(response["success"], response)
                self.assertIsNone(response["warning"])
                self.assertEqual([p.stat().st_mtime for p in (ocr, transcript)], [stamp, stamp])

    def test_cancel_ocr_keeps_media_removes_captions_and_skips_transcription(self):
        with tempfile.TemporaryDirectory() as root:
            media, captions = Path(root) / "film.mp4", Path(root) / "film.en.vtt"
            media.touch()
            captions.touch()
            result = SimpleNamespace(files=(media,), file_timestamp=None, timestamp_warnings=(), transcript_sources=(captions,))
            with patch.object(self.app.media_service, "inspect", return_value=self.video), \
                    patch.object(self.app, "isolated_download", return_value=result), \
                    patch.object(self.app.ocr_component_manager, "is_installed", return_value=True), \
                    patch.object(self.app.transcription_component_manager, "is_installed", return_value=True), \
                    patch.object(self.app, "extract_visible_text", side_effect=self.app.OcrComponentCancelled), \
                    patch.object(self.app, "create_transcripts") as transcribe:
                self.api.inspect(self.video.source_url, 1)
                response = self.api.download(1, dict(audio_only=False, create_transcript=True, extract_visible_text=True))
                self.assertTrue(response["stopped"], response)
                self.assertEqual(response["paths"], (str(media),))
                self.assertEqual(list(Path(root).iterdir()), [media])
                transcribe.assert_not_called()

    def test_carousel_and_stale_checks(self):
        bundle = MediaBundle(Provider.INSTAGRAM, "https://example.com/post", "Post",
                             items=tuple(MediaItem(str(i), MediaType.IMAGE, "Photo") for i in range(3)),
                             capabilities=DownloadCapabilities(multi_item=True))
        with patch.object(self.app.media_service, "inspect", return_value=bundle):
            info = self.api.inspect(bundle.source_url, 2)
            self.assertFalse(info["audio"])
            self.assertFalse(info["transcript"])
            self.assertEqual(info["count"], 3)
            self.assertIsNone(self.api.inspect(self.video.source_url, 1))
            with self.assertRaises(ValueError):
                self.api.download(1, {})

    def test_engine_update_and_restore(self):
        with patch.object(self.app, "engine_store") as store:
            store.base = "2026.1.1"
            target = "2099.1.1"
            self.api._results = [dict(status="info", label="yt-dlp update", latest=target, detail="available")]
            with self.assertRaises(ValueError):
                self.api.engine("2099.2.1")
            self.api.engine(target)
            store.install.assert_called_once()
            self.assertEqual(self.api.health()["pending"], target)
            self.api.engine("original")
            store.rollback.assert_called_once()
            self.assertEqual(self.api.health()["pending"], "original")

    def test_component_install_remove_and_busy_state(self):
        manager = self.app.ocr_component_manager
        with patch.object(manager, "install") as install, patch.object(manager, "remove") as remove, \
                patch.object(manager, "is_installed", return_value=True):
            with self.api._operation("download"):
                with self.assertRaises(RuntimeError):
                    self.api.component("ocr", True)
            self.api.component("ocr", False)
            install.assert_called_once()
            self.assertTrue(self.app.load_settings()["extract_visible_text"])
            self.api.component("ocr", True)
            remove.assert_called_once()
            self.assertFalse(self.app.load_settings()["extract_visible_text"])

    @unittest.skipUnless(sys.platform == "win32", "Windows WebView2 integration")
    def test_rendered_desktop(self):
        app = self.app
        window = app.create_desktop(self.api)
        errors = []
        evaluate = window.evaluate_js
        release = threading.Event()

        def delayed_cleanup(job, cancel, report):
            report("Converting audio…")
            if not cancel.wait(5):
                raise AssertionError("Cancel did not reach the download")
            report("Late progress")
            release.wait(5)
            return False, "Download cancelled", None, None

        def wait_for(expression):
            for _ in range(60):
                if evaluate(expression):
                    return
                time.sleep(.1)
            self.fail(expression)

        def verify():
            try:
                self.assertTrue(window.events.loaded.wait(10))
                wait_for("document.querySelector('#folder')?.value && !document.querySelector('#retry').disabled")
                self.assertEqual(evaluate("document.querySelector('#download').innerText.trim()"), "Download")
                evaluate("document.querySelector('#sample').click()")
                wait_for("!document.querySelector('#preview').hidden")
                self.assertFalse(evaluate("document.querySelector('#timeFallback').hidden"))
                evaluate("document.querySelector('#preserve_upload_date').click()")
                self.assertTrue(evaluate("document.querySelector('#timeFallback').hidden"))
                rects = "['video','audio','format','download'].map(k=>{const b=document.getElementById(k);return [b.offsetLeft,b.offsetWidth]})"
                video = evaluate(rects)
                evaluate("document.querySelector('#audio').click()")
                self.assertEqual(evaluate(rects), video)
                self.assertTrue(evaluate("document.querySelector('#ocrlabel').hidden"))
                wait_for("document.querySelector('#size').textContent.includes('KB')")
                with patch.object(app, "check_space", return_value=(1, "Not enough space")):
                    evaluate("document.querySelector('#video').click()")
                    wait_for("!document.querySelector('#spaceWarning').hidden && document.querySelector('#download').disabled")
                evaluate("document.querySelector('#recheck').click()")
                wait_for("!document.querySelector('#download').disabled")
                evaluate("document.querySelector('#video').click();document.querySelector('#audio').click()")
                wait_for("!document.querySelector('.seg').getAnimations({subtree:true}).length")
                self.assertEqual(evaluate(rects), video)
                self.assertTrue(evaluate("document.querySelector('#audio').matches('[aria-pressed=true]')"))
                with patch.object(app, "download_video", delayed_cleanup):
                    wait_for("!document.querySelector('#download').disabled")
                    evaluate("document.querySelector('#download').click()")
                    wait_for("document.querySelector('#summary').textContent.includes('Converting')")
                    evaluate("document.querySelector('#download').click()")
                    wait_for("document.querySelector('#download:disabled')?.innerText.includes('Cancelling')")
                    time.sleep(.35)
                    self.assertIn("cleaning up", evaluate("document.querySelector('#summary').textContent"))
                    self.assertEqual(evaluate("getComputedStyle(document.querySelector('#download')).color"), "rgb(255, 255, 255)")
                    release.set()
                    wait_for("document.querySelector('#summary').textContent === 'Download cancelled'")
                    wait_for("!document.querySelector('#download').disabled")
                    self.assertFalse(evaluate("document.querySelector('#notice').open"))
                evaluate("document.querySelector('#updates').click()")
                self.assertTrue(evaluate("document.querySelector('#overlay').open"))
                self.assertFalse(evaluate("document.querySelector('#install').hidden"))
                evaluate("document.querySelector('#install').click()")
                self.assertTrue(evaluate("document.querySelector('#notice').open"))
                evaluate("document.querySelector('#accept').click()")
                wait_for("document.querySelector('#engineState').textContent === 'Restart required'")
                evaluate("document.querySelector('#restore').click();document.querySelector('#accept').click()")
                wait_for("document.querySelector('#restore').hidden")
                self.assertEqual(self.api._pending, "original")
                evaluate("document.querySelector('#done').click();document.querySelector('#diag').click()")
                wait_for("!document.querySelector('#panel').getAnimations().length")
                before = evaluate("document.querySelector('#log').offsetHeight")
                evaluate("document.querySelector('#expand').click()")
                wait_for(f"document.querySelector('#log').offsetHeight > {before} && !document.querySelector('#log').getAnimations().length")
                self.assertTrue(evaluate("""(()=>{
                    const log = document.querySelector('#log'), page = scrollY;
                    log.dispatchEvent(new WheelEvent('wheel',{deltaY:120,bubbles:true,cancelable:true}));
                    return log.scrollTop > 0 && page === scrollY;
                })()"""))
            except BaseException as error:
                errors.append(error)
            finally:
                release.set()
                window.destroy()

        results = [app.diagnostic("pass", str(idx), "ready") for idx in range(40)]
        results.append(dict(status="info", label="yt-dlp update", latest="2099.1.1", detail="available"))
        with patch.object(app.engine_store, "install"), patch.object(app.engine_store, "rollback"), \
                patch.object(app, "run_startup_diagnostics", return_value=results), \
                patch.object(app, "run_provider_health_probe", side_effect=lambda mode: app.diagnostic("pass", mode.probe_check, "ok")), \
                patch.object(app.media_service, "inspect", return_value=self.video):
            app.webview.start(verify, gui="edgechromium", icon=app.app_resource_path("assets", "app.ico"),
                              storage_path=os.path.join(os.environ["LOCALAPPDATA"], "WebView"))
        if errors:
            raise errors[0]
