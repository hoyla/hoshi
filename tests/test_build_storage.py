"""Exercise the build Mac's disk and retention policy with disposable bundles."""
import contextlib
import datetime
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import build_storage as storage


@unittest.skipUnless(sys.platform == "darwin", "the bundle builder runs on macOS")
class BuildStorageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.work = self.root / "work"
        self.work.mkdir()
        self.cache = self.root / ".cache"
        self.cache.mkdir()
        self.day = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d")
        self.args = SimpleNamespace(work=self.work, out="", targets="mac", models="translategemma:12b",
                                    langs="", desktop="1", lt_version="v1", docker_build="123", ollama="v3", policy="ask")
        # No dependence on the real machine having 23 GB available.
        usage = patch.object(shutil, "disk_usage", return_value=SimpleNamespace(free=100 * storage.GB))
        self.free = usage.start()
        self.addCleanup(usage.stop)
        self.stdout = io.StringIO()
        stdout = contextlib.redirect_stdout(self.stdout)
        stdout.__enter__()
        self.addCleanup(stdout.__exit__, None, None, None)

    def generated(self, out):
        (out / storage.MARKER).write_text("A build into this folder started at 12:00")
        (out / "MANIFEST.txt").write_text("Offline translation bundle\n")
        (out / "bundle.env").write_text("BUNDLE_BUILT_UTC=2026-12-05T12:00:00Z\n")
        (out / "payload").write_text("fixture")

    def bundle(self):
        out = storage.output_folder(self.root, None, self.day)
        self.generated(out)
        storage.publish_checksums(out)
        return out

    def plan(self, tty=True, answer=False):
        with patch.object(sys.stdin, "isatty", return_value=tty), patch.object(storage, "yes", return_value=answer) as yes:
            storage.prepare(self.root, self.args)
        return yes

    def output(self):
        return Path((self.work / "output").read_text())

    def test_same_day_build_archives_after_success_and_resumes(self):
        previous = self.bundle()
        records = {name: (previous / name).read_bytes() for name in storage.RECORDS}
        stale = self.cache / "Ollama-darwin-v2.zip"
        stale.touch()
        current = self.cache / "Ollama-darwin-v3.zip"
        current.touch()
        self.assertEqual(self.plan(answer=True).call_count, 1)
        out = self.output()
        self.assertNotEqual(out, previous)
        self.assertTrue(stale.exists())
        self.assertTrue(previous.is_dir())
        self.generated(out)
        (out / "MANIFEST.txt").unlink()
        with self.assertRaisesRegex(ValueError, "missing build record"):
            storage.finish(self.root, self.work)
        self.assertTrue(previous.exists())
        self.generated(out)
        self.assertEqual(storage.output_folder(self.root, None, self.day), out)
        with patch("subprocess.run", side_effect=subprocess.CalledProcessError(1, "shasum")):
            with self.assertRaises(subprocess.CalledProcessError):
                storage.finish(self.root, self.work)
        self.assertTrue((out / storage.MARKER).is_file())
        self.assertFalse((out / "SHA256SUMS").exists())
        self.assertTrue(previous.is_dir())
        storage.finish(self.root, self.work)
        subprocess.run(["shasum", "-a", "256", "--quiet", "-c", "SHA256SUMS"], cwd=out, check=True)
        self.assertFalse(previous.exists())
        self.assertFalse(stale.exists())
        self.assertTrue(current.is_file())
        for name, data in records.items():
            self.assertEqual((self.root / "build-records" / previous.name / name).read_bytes(), data)
        self.assertEqual(list((self.root / "dist").iterdir()), [out])
        with self.assertRaisesRegex(ValueError, "fresh"):
            storage.output_folder(self.root, str(out), self.day)

    def test_changed_build_options_start_in_a_fresh_folder(self):
        self.plan()
        first = self.output()
        self.generated(first)
        profile = (self.work / "profile").read_text()
        with (first / storage.MARKER).open("a") as handle:
            handle.write("\n" + profile)
        self.plan()
        self.assertEqual(self.output(), first)
        self.args.targets = "windows"
        self.plan()
        self.assertNotEqual(self.output(), first)
        self.args.out = str(first)
        with self.assertRaisesRegex(ValueError, "fresh"):
            self.plan()

    def test_noninteractive_even_with_prune_flag(self):
        old = self.bundle()
        self.args.policy = "prune"
        self.plan(tty=False).assert_not_called()
        self.assertIn("Manual removal:", self.stdout.getvalue())
        self.assertEqual(json.loads((self.work / "prune.json").read_text()), [])
        self.generated(self.output())
        storage.finish(self.root, self.work)
        self.assertTrue(old.exists())

    def test_only_remove_recognized_and_unchanged_items(self):
        old = self.bundle()
        alias = old.with_name(old.name + "-link")
        alias.symlink_to(old, target_is_directory=True)
        self.assertFalse(storage.inventory(self.root, old / "nested-output", []))
        self.plan(answer=True)
        self.generated(self.output())
        (old / "extra-notes").touch()
        with self.assertRaisesRegex(ValueError, "inventory"):
            storage.finish(self.root, self.work)
        self.assertTrue((old / "extra-notes").is_file())

    def test_only_archived_records_enter_git(self):
        subprocess.run(["git", "init", "--quiet", str(self.root)], check=True)
        old = self.bundle()
        self.plan(answer=True)
        self.generated(self.output())
        storage.finish(self.root, self.work)
        tracked = subprocess.check_output(["git", "ls-files"], cwd=self.root, text=True).splitlines()
        self.assertEqual(set(tracked), {f"build-records/{old.name}/{name}" for name in storage.RECORDS})
        status = subprocess.check_output(["git", "status", "--porcelain", "--", "build-records",
                                         ":(exclude)build-records/"], cwd=self.root, text=True)
        self.assertEqual(status, "")

    def test_failed_archive_keeps_the_old_bundle(self):
        old = self.bundle()
        self.args.policy = "prune"
        self.plan().assert_not_called()
        self.generated(self.output())
        with patch.object(shutil, "copyfile", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(ValueError, "disk full"):
                storage.finish(self.root, self.work)
        self.assertTrue(old.exists())
        self.assertFalse((self.root / "build-records" / old.name).exists())

    def test_space_shortfall_requires_separate_consent_and_recheck(self):
        old = self.bundle()
        self.args.policy = "prune"
        with patch.object(storage, "shortages", return_value={old.stat().st_dev: 1}):
            with self.assertRaisesRegex(ValueError, "insufficient"):
                self.plan(answer=False)
            self.assertTrue(old.exists())
            with self.assertRaisesRegex(ValueError, "insufficient"):
                self.plan(tty=False, answer=True)
            self.assertTrue(old.exists())
        with patch.object(storage, "shortages", side_effect=[{old.stat().st_dev: 1}, {}]):
            self.plan(answer=True).assert_called_once()
        self.assertFalse(old.exists())

    def test_group_writes_on_shared_volume(self):
        self.free.return_value.free = 100
        required = [(self.work, 70, "output"), (self.cache, 40, "downloads")]
        self.assertEqual(storage.shortages(required), {self.work.stat().st_dev: 10})

    def test_another_process_cannot_prune_during_a_build(self):
        program = Path(storage.__file__).resolve()
        with (self.cache / "build.lock").open("a") as handle:
            # Like the builder shell, acquire in a child and retain the descriptor in its parent.
            code = "import build_storage,sys; build_storage.lock(int(sys.argv[1]))"
            subprocess.run([sys.executable, "-c", code, str(handle.fileno())],
                           cwd=program.parent, pass_fds=(handle.fileno(),), check=True)
            with (self.cache / "build.lock").open("a") as other:
                with self.assertRaisesRegex(ValueError, "already|another"):
                    storage.lock(other)
