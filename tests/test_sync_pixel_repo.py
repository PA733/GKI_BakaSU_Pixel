import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.sync_pixel_repo import copy_git_file, sync


class PixelRepoTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.manifest = self.root / "manifest.xml"
        self.manifest.write_text("<manifest/>")
        self.commands = []

    def run_repo(self, cmd, cwd, check):
        self.assertTrue(check)
        self.commands.append((cwd, cmd))
        if cmd[1] == "init":
            (cwd / ".repo/manifests").mkdir(parents=True, exist_ok=True)
        if "-n" in cmd:
            pack = cwd / ".repo/objects/pack"
            pack.mkdir(parents=True)
            (pack / "test.pack").write_bytes(b"data")
            (cwd / ".repo/shallow").write_text("pin")
            (cwd / ".repo/link").symlink_to("objects")

    def checkout(self, cache=None):
        workspace = self.root / "workspace"
        workspace.mkdir()
        with patch.dict(os.environ, REPO="repo"), patch("subprocess.run", self.run_repo), \
                patch("subprocess.check_output", return_value="2"):
            sync(workspace, self.manifest, cache)
        return workspace

    def test_cached_checkout_is_private(self):
        cache = self.root / "cache"
        workspace = self.checkout(cache)
        self.assertEqual(self.commands[-2][0], cache)
        self.assertIn("--optimized-fetch", self.commands[-2][1])
        self.assertEqual(self.commands[-1][0], workspace)
        self.assertIn("-l", self.commands[-1][1])
        self.assertIn("-d", self.commands[-1][1])
        pack = ".repo/objects/pack/test.pack"
        self.assertTrue((workspace / pack).samefile(cache / pack))
        self.assertEqual((workspace / ".repo/link").resolve(), workspace / ".repo/objects")
        (workspace / ".repo/shallow").write_text("changed")
        self.assertEqual((cache / ".repo/shallow").read_text(), "pin")

    def test_cross_device_pack_copy(self):
        pack = self.root / "pack"
        pack.mkdir()
        src = pack / "test.pack"
        src.write_bytes(b"data")
        dst = self.root / "copy"
        with patch("os.link", side_effect=OSError):
            copy_git_file(str(src), str(dst))
        self.assertEqual(dst.read_bytes(), b"data")
        self.assertFalse(dst.samefile(src))

    def test_direct_sync(self):
        workspace = self.checkout()
        self.assertEqual(self.commands[-1][0], workspace)
        self.assertIn("-d", self.commands[-1][1])
        self.assertNotIn("-n", self.commands[-1][1])
        self.assertNotIn("-l", self.commands[-1][1])
