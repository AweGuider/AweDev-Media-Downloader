import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import download_engine as engine


def release(name, version, requires=()):
    filename = f"{name.replace('-', '_')}-{version}-py3-none-any.whl"
    buf = io.BytesIO()
    with ZipFile(buf, "w") as archive:
        archive.writestr(name.replace("-", "_") + "/__init__.py", "")
    body = buf.getvalue()
    return {
        "info": {"name": name, "version": version, "requires_dist": requires},
        "urls": [{
            "filename": filename, "url": "https://files.pythonhosted.org/" + filename,
            "size": len(body), "digests": {"sha256": hashlib.sha256(body).hexdigest()},
            "body": body,
        }],
    }


class EngineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = engine.EngineStore(Path(tmp.name))
        self.releases = [
            release("yt-dlp", "2026.12.12", ['yt-dlp-ejs==0.9.0; extra == "default"', "certifi>=2026.10"]),
            release("yt-dlp-ejs", "0.9.0"),
            release("certifi", "2026.11.20"),
        ]

    def resolve(self):
        with patch.object(engine, "metadata", side_effect=self.releases) as fetch:
            wheels = engine.resolve("2026.12.12", "2026.08.19")
            self.assertEqual(fetch.call_args_list[1].args, ("yt-dlp-ejs", "0.9.0"))
            return wheels

    def test_incompatible_dependency(self):
        self.releases[0]["info"]["requires_dist"].append("certifi>=2099")
        with self.assertRaisesRegex(ValueError, "certifi"):
            self.resolve()

    def test_rejects_nonstable_or_older_version_before_network(self):
        for version in ("2026.8.19", "2025.1.1", "2027.1.1rc1", "2027.2.1.dev0", "../other"):
            with self.subTest(version=version), self.assertRaises(ValueError):
                engine.resolve(version, "2026.08.19")

    def test_untrusted_or_incompatible_wheel(self):
        for override in ({"url": "https://files.pythonhosted.org.example/f.whl"},
                         {"filename": "../yt_dlp-2026.12.12-py3-none-any.whl"},
                         {"yanked": True}, {"requires_python": ">=99"}, {"size": 0}):
            data = release("yt-dlp", "2026.12.12")
            data["urls"][0].update(override)
            with self.subTest(override=override), self.assertRaises(ValueError):
                engine.select_wheel(data)

    def install(self, wheels, returncode=0):
        def download(url, timeout):
            response = io.BytesIO(next(w["body"] for w in wheels if w["url"] == url))
            response.url = url
            return response

        with patch.object(engine, "resolve", return_value=wheels), \
                patch.object(engine.urllib.request, "urlopen", side_effect=download), \
                patch.object(engine.subprocess, "run") as test:
            test.return_value.returncode = returncode
            self.store.install("2026.12.12", "2026.08.19", lambda text: None)
            test.assert_called_once()

    def test_failed_install_keeps_previous_selection(self):
        self.store.pointer.write_text("previous")
        wheels = self.resolve()
        with self.assertRaisesRegex(ValueError, "self-test"):
            self.install(wheels, 1)
        wheels[0]["digests"]["sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            self.install(wheels)
        wheels[0]["body"] = b"partial"
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            self.install(wheels)
        self.assertEqual(self.store.pointer.read_text(), "previous")
        self.assertEqual(list(self.store.root.iterdir()), [self.store.pointer])

    def test_activation_rechecks_integrity_and_rollback(self):
        self.install(self.resolve())
        record = json.loads(self.store.pointer.read_text())
        self.store.base = "2026.08.19"
        self.assertFalse(self.store.active)
        directory = self.store.root / record["folder"]
        (directory / record["certifi"][0]).write_bytes(b"corrupted")
        self.store.activate()
        self.assertFalse(self.store.active)
        self.assertIn("SHA-256", self.store.notice)
        self.store.rollback()
        self.assertEqual(json.loads(self.store.pointer.read_text()), {})

    def test_broken_pointer_falls_back(self):
        self.store.pointer.write_text("invalid")
        self.store.activate()
        self.assertFalse(self.store.active)
        self.assertIn("original", self.store.notice)

    def test_application_upgrade_supersedes_older_overlay(self):
        self.install(self.resolve())
        self.store.base = "2027.1.1"
        with patch.object(engine, "load") as load:
            self.store.activate()
            load.assert_not_called()
        self.assertFalse(self.store.active)

    def test_import_failure_keeps_original_available(self):
        self.install(self.resolve())
        self.store.base = "2026.8.19"
        with patch.object(engine, "load", side_effect=ImportError("missing dependency")):
            self.store.activate()
        self.assertFalse(self.store.active)
        self.assertIn("missing dependency", self.store.notice)
