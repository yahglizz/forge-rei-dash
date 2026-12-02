"""brain_io.write_note must not create a stray vault tree when FORGE_VAULT is unset.

Run: cd "forge rei" && python3 test_brain_io_vault.py   (hermetic: temp dirs only, git absent in them).
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ["FORGE_UNDER_TEST"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parent))

import brain_io


class VaultFallbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.orig = (brain_io.VAULT, brain_io._warned_no_vault, os.environ.pop("FORGE_VAULT", None))
        brain_io._warned_no_vault = False

    def tearDown(self):
        brain_io.VAULT, brain_io._warned_no_vault = self.orig[0], self.orig[1]
        if self.orig[2] is not None:
            os.environ["FORGE_VAULT"] = self.orig[2]
        else:
            os.environ.pop("FORGE_VAULT", None)
        self.tmp.cleanup()

    def test_missing_default_vault_unset_env_skips(self):
        brain_io.VAULT = Path(self.tmp.name) / "Desktop" / "Agentic-OS" / "vault"
        with self.assertLogs("brain_io", "WARNING") as cm:
            res = brain_io.write_note("Briefs/x.md", "hi")
            brain_io.write_note("Briefs/y.md", "hi")   # second call: no second log line
        self.assertEqual(len(cm.output), 1)
        self.assertIn("FORGE_VAULT is unset", cm.output[0])
        self.assertFalse(res["ok"])
        self.assertFalse(res["committed"])
        self.assertFalse((Path(self.tmp.name) / "Desktop").exists())
        self.assertEqual(brain_io.read_playbook(), "")

    def test_present_default_vault_writes(self):
        brain_io.VAULT = Path(self.tmp.name)
        res = brain_io.write_note("Briefs/x.md", "hi")
        self.assertTrue(res["ok"])
        self.assertEqual((brain_io.VAULT / "Briefs" / "x.md").read_text(), "hi")

    def test_forge_vault_set_creates_missing_dir(self):
        brain_io.VAULT = Path(self.tmp.name) / "newvault"
        os.environ["FORGE_VAULT"] = str(brain_io.VAULT)
        res = brain_io.write_note("Briefs/x.md", "hi")
        self.assertTrue(res["ok"])
        self.assertTrue((brain_io.VAULT / "Briefs" / "x.md").is_file())


if __name__ == "__main__":
    unittest.main()
