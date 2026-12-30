import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from media_downloader import AdapterRegistry, MediaBundle, MediaItem, MediaType, Provider, UnsupportedUrlError
from media_downloader.adapters.facebook import FacebookAdapter
from media_downloader.adapters.ytdlp_video import YtDlpVideoAdapter
from media_downloader.adapters.instagram import InstagramAdapter
from media_downloader.adapters.tiktok import TikTokAdapter
from media_downloader.files import (
    finalize_downloads,
    valid_timestamp,
    move_downloads,
    media_output_stem,
    sanitize_filename,
    unique_destination_path,
    write_description_sidecar,
)


class OptionsFactory:
    def __call__(self, overrides=None):
        return dict(overrides or {})


class FakeInstagramLoader:
    def __init__(self):
        self.context = object()
        self.downloaded_urls = []

    def download_pic(self, filename, url, _mtime):
        self.downloaded_urls.append(url)
        suffix = ".mp4" if url.endswith(".mp4") else ".jpg"
        Path(f"{filename}{suffix}").write_bytes(b"test media")


class MediaCoreTests(unittest.TestCase):
    def test_file_times_use_one_instant_for_all_files(self):
        uploaded = datetime(2023, 8, 30, 17, 42, 13, tzinfo=timezone.utc).timestamp()
        completed = uploaded + 1000000
        with tempfile.TemporaryDirectory() as root:
            files = tuple(Path(root) / name for name in ("song.wav", "description.txt"))
            for path in files:
                path.touch()
            for preserve, source, expected in ((True, uploaded, uploaded), (False, uploaded, completed),
                                                (True, None, completed)):
                with self.subTest(preserve=preserve, source=source), patch("media_downloader.files.time.time", return_value=completed):
                    stamp, warnings = finalize_downloads(
                        files, SimpleNamespace(upload_timestamp=source, upload_date="20230830"),
                        SimpleNamespace(preserve_upload_date=preserve))
                    self.assertEqual(warnings, ())
                    self.assertEqual(stamp, expected)
                    for path in files:
                        stat = path.stat()
                        self.assertEqual(stat.st_mtime, expected)
                        if hasattr(stat, "st_birthtime") and sys.platform == "win32":
                            self.assertEqual(stat.st_birthtime, expected)

    def test_bad_timestamps_are_unavailable(self):
        for value in (None, "", 0, "bad", float("nan"), 1e40):
            self.assertIsNone(valid_timestamp(value))

    def setUp(self):
        self.youtube = YtDlpVideoAdapter(
            Provider.YOUTUBE,
            ("youtube.com", "youtu.be", "youtube-nocookie.com"),
            OptionsFactory(),
            "YouTube",
        )

    def test_adapter_matches_supported_subdomains_only(self):
        self.assertTrue(self.youtube.supports("https://www.youtube.com/watch?v=abc"))
        self.assertTrue(self.youtube.supports("https://youtu.be/abc"))
        self.assertFalse(self.youtube.supports("https://youtube.com.example.org/watch?v=abc"))
        self.assertFalse(self.youtube.supports("not-a-url"))

    def test_registry_resolves_or_rejects_url(self):
        instagram = InstagramAdapter(OptionsFactory())
        registry = AdapterRegistry([self.youtube, instagram])
        self.assertEqual(registry.providers, (Provider.YOUTUBE, Provider.INSTAGRAM))
        self.assertIs(registry.resolve("https://music.youtube.com/watch?v=abc"), self.youtube)
        self.assertIs(registry.resolve("https://www.instagram.com/reel/example/"), instagram)
        self.assertIs(registry.resolve("https://www.instagram.com/p/example/"), instagram)
        with self.assertRaises(UnsupportedUrlError):
            registry.resolve("https://www.instagram.com/stories/example/123/")

    def test_instagram_adapter_claims_reels_and_posts(self):
        instagram = InstagramAdapter(OptionsFactory())
        self.assertTrue(instagram.supports("https://www.instagram.com/reel/ABC123/"))
        self.assertTrue(instagram.supports("https://instagram.com/user/reels/ABC123/?share=1"))
        self.assertTrue(instagram.supports("https://www.instagram.com/p/ABC123/"))
        self.assertFalse(instagram.supports("https://www.instagram.com/reels/audio/123/"))
        self.assertFalse(instagram.supports("https://example.com/reel/ABC123/"))

    def test_instagram_carousel_inspection_and_download(self):
        fake_loader = FakeInstagramLoader()
        fake_post = SimpleNamespace(
            typename="GraphSidecar",
            owner_username="creator",
            date_utc=datetime(2026, 9, 8, 15, 23, 45),
            caption="First line\nEmoji: 🎉 #launch @creator",
            get_sidecar_nodes=lambda: (
                SimpleNamespace(
                    is_video=False,
                    display_url="https://cdn.example/first.jpg",
                    video_url=None,
                ),
                SimpleNamespace(
                    is_video=True,
                    display_url="https://cdn.example/second.jpg",
                    video_url="https://cdn.example/second.mp4",
                ),
            ),
        )
        instagram = InstagramAdapter(
            OptionsFactory(),
            loader_factory=lambda: fake_loader,
            post_factory=lambda _context, _shortcode: fake_post,
            fallback_info_factory=lambda _url: (_ for _ in ()).throw(RuntimeError("yt-dlp unavailable")),
        )

        bundle = instagram.inspect("https://www.instagram.com/p/ABC123/")

        self.assertEqual(bundle.media_type, MediaType.MIXED)
        self.assertEqual(len(bundle.items), 2)
        self.assertEqual(bundle.creator, "creator")
        self.assertEqual(bundle.upload_date, "20260908")
        self.assertEqual(bundle.description, "First line\nEmoji: 🎉 #launch @creator")
        self.assertEqual(bundle.upload_timestamp, fake_post.date_utc.replace(tzinfo=timezone.utc).timestamp())
        with tempfile.TemporaryDirectory() as temp_directory:
            result = instagram.download(
                bundle,
                options=SimpleNamespace(
                    output_directory=Path(temp_directory),
                    audio_only=False,
                    preserve_upload_date=True,
                    cleanup_enabled=True,
                    group_multi_item=True,
                ),
                cancel_event=threading.Event(),
            )
            self.assertEqual([path.suffix for path in result.files], [".jpg", ".mp4", ".txt"])
            self.assertTrue(all(path.exists() for path in result.files))
            self.assertTrue(all(path.stat().st_mtime == bundle.upload_timestamp for path in result.files))
            self.assertEqual({path.parent.name for path in result.files}, {"Instagram post by creator [ABC123]"})
            self.assertEqual(
                next(path for path in result.files if path.suffix == ".txt").read_text(encoding="utf-8"),
                fake_post.caption,
            )

        self.assertEqual(
            fake_loader.downloaded_urls,
            ["https://cdn.example/first.jpg", "https://cdn.example/second.mp4"],
        )

        fake_loader.downloaded_urls.clear()
        with tempfile.TemporaryDirectory() as temp_directory:
            result = instagram.download(
                bundle,
                options=SimpleNamespace(
                    output_directory=Path(temp_directory),
                    audio_only=False,
                    preserve_upload_date=False,
                    cleanup_enabled=True,
                    group_multi_item=False,
                ),
                cancel_event=threading.Event(),
            )
            self.assertEqual({path.parent for path in result.files}, {Path(temp_directory)})

        self.assertEqual(
            fake_loader.downloaded_urls,
            ["https://cdn.example/first.jpg", "https://cdn.example/second.mp4"],
        )

    def test_instagram_post_uses_raw_ytdlp_carousel_metadata(self):
        fake_loader = FakeInstagramLoader()
        fallback_info = {
            "title": "Post by creator",
            "uploader": "creator",
            "description": "Public carousel caption",
            "timestamp": datetime(2026, 9, 8, tzinfo=timezone.utc).timestamp(),
            "entries": [
                {
                    "id": "image-item",
                    "title": "Image item",
                    "formats": [],
                    "thumbnails": [
                        {"url": "https://cdn.example/image-small.jpg", "width": 320, "height": 320},
                        {"url": "https://cdn.example/image.jpg", "width": 1080, "height": 1080},
                    ],
                },
                {
                    "id": "video-item",
                    "title": "Video item",
                    "formats": [
                        {
                            "url": "https://cdn.example/video.mp4",
                            "vcodec": "h264",
                            "acodec": "aac",
                            "height": 1080,
                        },
                    ],
                    "thumbnails": [{"url": "https://cdn.example/video.jpg", "width": 1080, "height": 1080}],
                },
            ],
        }
        instagram = InstagramAdapter(
            OptionsFactory(),
            loader_factory=lambda: fake_loader,
            post_factory=lambda _context, _shortcode: (_ for _ in ()).throw(RuntimeError("GraphQL unavailable")),
            fallback_info_factory=lambda _url: fallback_info,
        )

        bundle = instagram.inspect("https://www.instagram.com/p/ABC123/")

        self.assertEqual(bundle.media_type, MediaType.MIXED)
        self.assertEqual(len(bundle.items), 2)
        self.assertEqual(bundle.creator, "creator")
        self.assertEqual(bundle.upload_date, "20260908")
        self.assertEqual(bundle.description, "Public carousel caption")
        self.assertEqual(bundle.upload_timestamp, fallback_info["timestamp"])
        with tempfile.TemporaryDirectory() as temp_directory:
            result = instagram.download(
                bundle,
                options=SimpleNamespace(
                    output_directory=Path(temp_directory),
                    audio_only=False,
                    preserve_upload_date=False,
                    cleanup_enabled=True,
                    group_multi_item=True,
                ),
                cancel_event=threading.Event(),
            )

        self.assertEqual([path.suffix for path in result.files], [".jpg", ".mp4", ".txt"])
        self.assertEqual(
            fake_loader.downloaded_urls,
            ["https://cdn.example/image.jpg", "https://cdn.example/video.mp4"],
        )

    def test_duplicate_provider_registration_is_rejected(self):
        registry = AdapterRegistry([self.youtube])
        with self.assertRaises(ValueError):
            registry.register(self.youtube)

    def test_facebook_adapter_claims_only_known_video_urls(self):
        facebook = FacebookAdapter(OptionsFactory())
        supported_urls = (
            "https://www.facebook.com/reel/123456789/",
            "https://www.facebook.com/watch/?v=123456789",
            "https://www.facebook.com/creator/videos/123456789/",
            "https://www.facebook.com/share/v/abc123/",
            "https://fb.watch/abc123/",
        )
        for url in supported_urls:
            with self.subTest(url=url):
                self.assertTrue(facebook.supports(url))

        unsupported_urls = (
            "https://www.facebook.com/creator/posts/123456789/",
            "https://www.facebook.com/photo/?fbid=123456789",
            "https://example.com/reel/123456789/",
        )
        for url in unsupported_urls:
            with self.subTest(url=url):
                self.assertFalse(facebook.supports(url))

    def test_tiktok_adapter_claims_only_video_urls(self):
        tiktok = TikTokAdapter(OptionsFactory())
        supported_urls = (
            "https://www.tiktok.com/@creator/video/123456789",
            "https://vm.tiktok.com/ZMexample/",
            "https://vt.tiktok.com/ZSexample/",
            "https://www.tiktok.com/t/ZMexample/",
            "https://www.tiktok.com/embed/123456789",
            "https://www.tiktok.com/share/video/123456789",
            "https://www.tiktokv.com/share/video/123456789/",
        )
        for url in supported_urls:
            with self.subTest(url=url):
                self.assertTrue(tiktok.supports(url))

        unsupported_urls = (
            "https://www.tiktok.com/@creator/photo/123456789",
            "https://www.tiktok.com/@creator",
            "https://example.com/@creator/video/123456789",
        )
        for url in unsupported_urls:
            with self.subTest(url=url):
                self.assertFalse(tiktok.supports(url))

    def test_tiktok_adapter_normalizes_ytdlp_metadata(self):
        class FakeYoutubeDL:
            def __init__(self, _options):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

            def extract_info(self, _url, download=False):
                if download:
                    raise AssertionError("Metadata inspection unexpectedly downloaded media")
                return {
                    "id": "123456789",
                    "title": "Test TikTok",
                    "description": "TikTok caption #test",
                    "uploader": "creator",
                    "upload_date": "20260909",
                    "timestamp": 1788939001,
                    "duration": 12,
                    "formats": [{"height": 720}],
                }

        tiktok = TikTokAdapter(OptionsFactory())
        with patch("media_downloader.adapters.ytdlp_video.yt_dlp.YoutubeDL", FakeYoutubeDL):
            bundle = tiktok.inspect("https://www.tiktok.com/@creator/video/123456789")

        self.assertEqual(bundle.provider, Provider.TIKTOK)
        self.assertEqual(bundle.title, "Test TikTok")
        self.assertEqual(bundle.upload_timestamp, 1788939001)
        self.assertEqual(bundle.description, "TikTok caption #test")
        self.assertEqual(bundle.creator, "creator")
        self.assertEqual(bundle.items[0].resolutions, ("720p",))
        self.assertTrue(bundle.capabilities.audio_extraction)

    def test_ytdlp_download_writes_description_sidecar(self):
        class FakeYoutubeDL:
            def __init__(self, options):
                self.options = options

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

            def download(self, _urls):
                output_path = self.options["outtmpl"].replace("%%", "%").replace("%(ext)s", "mp4")
                Path(output_path).write_bytes(b"test media")

        bundle = MediaBundle(
            provider=Provider.YOUTUBE,
            source_url="https://youtu.be/example",
            title="Test 100% video",
            description="YouTube description\nSecond line",
            items=(MediaItem(media_id="abc123", media_type=MediaType.VIDEO, title="Test 100% video"),),
        )
        with tempfile.TemporaryDirectory() as temp_directory:
            with patch("media_downloader.adapters.ytdlp_video.yt_dlp.YoutubeDL", FakeYoutubeDL):
                result = self.youtube.download(
                    bundle,
                    options=SimpleNamespace(
                        output_directory=Path(temp_directory),
                        resolution="Highest Available",
                        audio_only=False,
                        audio_format="mp3",
                        preserve_upload_date=False,
                        cleanup_enabled=True,
                        group_multi_item=True,
                    ),
                    cancel_event=threading.Event(),
                )

            self.assertEqual(
                [path.name for path in result.files],
                ["Test 100% video [abc123].mp4", "Test 100% video [abc123].txt"],
            )
            self.assertEqual(result.files[1].read_text(encoding="utf-8"), bundle.description)

    def test_ytdlp_transcript_download_requests_source_subtitles(self):
        captured_options = {}

        class FakeYoutubeDL:
            def __init__(self, options):
                captured_options.update(options)

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                pass

            def download(self, _urls):
                output_path = captured_options["outtmpl"].replace("%%", "%").replace("%(ext)s", "mp4")
                Path(output_path).write_bytes(b"test media")

        bundle = MediaBundle(
            provider=Provider.YOUTUBE,
            source_url="https://youtu.be/example",
            title="Captioned video",
            subtitle_language="de",
            items=(MediaItem(media_id="abc123", media_type=MediaType.VIDEO, title="Captioned video"),),
        )
        with tempfile.TemporaryDirectory() as temp_directory:
            with patch("media_downloader.adapters.ytdlp_video.yt_dlp.YoutubeDL", FakeYoutubeDL):
                self.youtube.download(
                    bundle,
                    options=SimpleNamespace(
                        output_directory=Path(temp_directory),
                        resolution="Highest Available",
                        audio_only=False,
                        audio_format="mp3",
                        preserve_upload_date=False,
                        cleanup_enabled=True,
                        group_multi_item=True,
                        create_transcript=True,
                    ),
                    cancel_event=threading.Event(),
                )

        self.assertTrue(captured_options["writesubtitles"])
        self.assertTrue(captured_options["writeautomaticsub"])
        self.assertEqual(captured_options["subtitleslangs"], ["de"])

    def test_media_output_stem_preserves_unique_id_for_long_titles(self):
        stem = media_output_stem("A" * 180, "unique-id")

        self.assertEqual(len(stem), 180)
        self.assertTrue(stem.endswith(" [unique-id]"))
        self.assertEqual(media_output_stem("Existing [abc123]", "abc123"), "Existing [abc123]")
        self.assertNotEqual(
            media_output_stem("Video by creator", "first-id"),
            media_output_stem("Video by creator", "second-id"),
        )

    def test_grouped_downloads_use_unique_folders(self):
        with tempfile.TemporaryDirectory() as temp_directory:
            root = Path(temp_directory)
            output_directory = root / "output"

            first_staging = root / "first"
            first_staging.mkdir()
            (first_staging / "post 01.jpg").write_bytes(b"first")
            (first_staging / "post 02.mp4").write_bytes(b"second")
            first_result = move_downloads(first_staging, output_directory, "Post")

            second_staging = root / "second"
            second_staging.mkdir()
            (second_staging / "post 01.jpg").write_bytes(b"first")
            (second_staging / "post 02.mp4").write_bytes(b"second")
            second_result = move_downloads(second_staging, output_directory, "Post")

            self.assertEqual({path.parent.name for path in first_result}, {"Post"})
            self.assertEqual({path.parent.name for path in second_result}, {"Post (1)"})

    def test_flat_downloads_remain_in_output_directory(self):
        with tempfile.TemporaryDirectory() as temp_directory:
            root = Path(temp_directory)
            staging_directory = root / "staging"
            output_directory = root / "output"
            staging_directory.mkdir()
            (staging_directory / "post 01.jpg").write_bytes(b"first")
            (staging_directory / "post 02.mp4").write_bytes(b"second")

            result = move_downloads(staging_directory, output_directory)

            self.assertEqual({path.parent for path in result}, {output_directory})

    def test_media_bundle_type_defaults_to_video(self):
        bundle = MediaBundle(provider=Provider.YOUTUBE, source_url="https://youtu.be/a", title="A")
        self.assertEqual(bundle.media_type, MediaType.VIDEO)

    def test_windows_filename_sanitization_and_unique_destination(self):
        self.assertEqual(sanitize_filename('A <video>: "test".'), "A _video__ _test_")
        with tempfile.TemporaryDirectory() as temp_directory:
            directory = Path(temp_directory)
            (directory / "video.mp4").touch()
            self.assertEqual(unique_destination_path(directory, "video.mp4").name, "video (1).mp4")

    def test_description_sidecar_preserves_text_and_skips_empty_values(self):
        with tempfile.TemporaryDirectory() as temp_directory:
            directory = Path(temp_directory)
            description = "First line\n\nEmoji: 🎉 #launch @creator"

            sidecar = write_description_sidecar(directory, 'A <post>: "test"', description)

            self.assertEqual(sidecar.name, "A _post__ _test_.txt")
            self.assertEqual(sidecar.read_bytes(), description.encode("utf-8"))
            self.assertIsNone(write_description_sidecar(directory, "empty", "  \n"))


if __name__ == "__main__":
    unittest.main()
