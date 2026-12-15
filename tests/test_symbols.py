from pathlib import Path
import plistlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from rollout.symbols import upload, digest, verify

UUID = "11111111-2222-3333-4444-555555555555"


class Symbols(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.mapping = self.root / "app/build/outputs/mapping/release/mapping.txt"
        self.mapping.parent.mkdir(parents=True)
        self.mapping.write_bytes(b"Example -> a:")
        self.asset = self.root / "demo-mapping.txt"
        self.asset.write_bytes(self.mapping.read_bytes())
        self.plist = self.root / "demo.plist"
        self.plist.write_bytes(plistlib.dumps({"BUNDLE_ID": "org.example.demo"}))
        self.archive = self.root / "demo.zip"
        with ZipFile(self.archive, "w") as z:
            z.writestr("App.dSYM/Contents/Resources/DWARF/App", b"test")
        self.build = dict(
            schema_version=1,
            app_id="demo",
            git={"commit_sha": "abc"},
            version={"name": "1.2.0", "build_number": 42},
            android={"package_name": "org.example.demo"},
            ios={"bundle_id": "org.example.demo"},
        )
        self.release = dict(
            self.build,
            android=dict(
                self.build["android"],
                signing_verified=True,
                mapping_txt=dict(filename=self.asset.name, sha256=digest(self.asset)),
            ),
            ios=dict(
                self.build["ios"],
                signing_verified=True,
                dsym_uuids=[UUID],
                dsyms=dict(filename=self.archive.name, sha256=digest(self.archive)),
            ),
        )

    def test_android_command(self):
        script = self.root / "gradlew"
        script.write_text(
            '#!/bin/sh\ntest "$1" = ":app:uploadCrashlyticsMappingFileRelease"\n'
        )
        script.chmod(0o700)
        self.assertTrue(
            upload(self.build, self.release, "android", self.asset, self.root)[
                "uploaded"
            ]
        )
        script.write_text("#!/bin/sh\nexit 1\n")
        with self.assertRaises(subprocess.CalledProcessError):
            upload(self.build, self.release, "android", self.asset, self.root)

    def test_checksum(self):
        self.asset.write_bytes(b"changed")
        with self.assertRaises(ValueError):
            verify(self.build, self.release, "android", self.asset)

    def test_workspace(self):
        self.mapping.write_bytes(b"changed")
        with self.assertRaises(ValueError):
            upload(self.build, self.release, "android", self.asset, self.root)

    def test_build_mismatch(self):
        self.release["version"] = {"name": "1.2.0", "build_number": 43}
        with self.assertRaises(ValueError):
            verify(self.build, self.release, "android", self.asset)

    @patch("subprocess.run")
    @patch("subprocess.check_output", return_value="UUID: " + UUID)
    def test_ios(self, read, run):
        args = (
            self.build,
            self.release,
            "ios",
            self.archive,
            self.root,
            self.root / "upload-symbols",
            self.plist,
        )
        self.assertTrue(upload(*args)["uploaded"])
        run.assert_called_once()
        read.return_value = "UUID: 00000000-0000-0000-0000-000000000000"
        with self.assertRaises(ValueError):
            upload(*args)
        run.assert_called_once()
