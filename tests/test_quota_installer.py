"""Installer rollback and unknown-version refusal, using a synthetic package."""

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "integrations/opencodex/install.py"
SPEC = importlib.util.spec_from_file_location("quota_installer", SOURCE)
installer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(installer)


class QuotaInstallerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.package = Path(self.temporary.name)
        self.route = self.package / installer.ROUTE
        self.route.parent.mkdir(parents=True)
        self.original = ("// fixture\n" + installer.ANCHOR).encode()
        self.route.write_bytes(self.original)
        self.overview = self.package / installer.OVERVIEW_ROUTE
        self.overview_original = (installer.OVERVIEW_ANCHOR + installer.OVERVIEW_REPORTS).encode()
        self.overview.write_bytes(self.overview_original)
        self.manifest = self.package / "package.json"
        self.manifest.write_text(
            json.dumps({"name": "@bitkyc08/opencodex", "version": installer.VERSION})
        )
        patcher = patch.object(installer, "ORIGINAL_SHA256", installer.digest(self.original))
        patcher.start()
        self.addCleanup(patcher.stop)
        overview_patch = patch.object(
            installer, "OVERVIEW_SHA256", installer.digest(self.overview_original)
        )
        overview_patch.start()
        self.addCleanup(overview_patch.stop)

    def test_install_repeat_and_remove_restore_identical_source(self):
        installer.install(self.package)
        expected = self.route.read_bytes()
        self.assertIn(b"await linkedVibeQuota", expected)
        installer.install(self.package)
        self.assertEqual(self.route.read_bytes(), expected)
        self.assertEqual((self.package / installer.BACKUP).read_bytes(), self.original)
        installer.install(self.package, remove=True)
        self.assertEqual(self.route.read_bytes(), self.original)
        self.assertEqual(self.overview.read_bytes(), self.overview_original)
        self.assertFalse((self.package / installer.BACKUP).exists())
        for name in installer.MODULES.values():
            self.assertFalse((self.route.parent / name).exists())

    def test_unknown_version_and_source_are_refused_before_writes(self):
        self.manifest.write_text(json.dumps({"name": "@bitkyc08/opencodex", "version": "99.0.0"}))
        with self.assertRaises(ValueError):
            installer.install(self.package)
        self.assertEqual(self.route.read_bytes(), self.original)
        self.set_version()
        self.route.write_bytes(b"unrecognized upstream changes")
        with self.assertRaises(ValueError):
            installer.install(self.package)
        self.assertEqual(self.route.read_bytes(), b"unrecognized upstream changes")
        self.assertFalse((self.package / installer.BACKUP).exists())

    def set_version(self):
        self.manifest.write_text(
            json.dumps({"name": "@bitkyc08/opencodex", "version": installer.VERSION})
        )

    def test_modified_installed_source_cannot_be_overwritten_or_removed(self):
        installer.install(self.package)
        self.route.write_bytes(self.route.read_bytes() + b"\n// another local change")
        changed = self.route.read_bytes()
        for remove in (False, True):
            with self.assertRaises(ValueError):
                installer.install(self.package, remove=remove)
            self.assertEqual(self.route.read_bytes(), changed)

    def test_overview_mismatch_prevents_partial_install(self):
        self.overview.write_bytes(b"changed upstream overview")
        with self.assertRaises(ValueError):
            installer.install(self.package)
        self.assertEqual(self.route.read_bytes(), self.original)
        self.assertFalse((self.package / installer.BACKUP).exists())

    def test_changed_module_and_symlink_are_refused(self):
        module = self.route.parent / next(iter(installer.MODULES.values()))
        module.write_text("// another integration")
        with self.assertRaises(ValueError):
            installer.install(self.package)
        module.unlink()
        module.symlink_to(self.route)
        with self.assertRaises(ValueError):
            installer.install(self.package)
        self.assertEqual(self.route.read_bytes(), self.original)


if __name__ == "__main__":
    unittest.main()
