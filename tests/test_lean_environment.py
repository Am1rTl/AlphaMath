import os
import struct
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from lean_environment import EnvironmentMonitor, _Q_OVERFLOW


class TestEnvironmentMonitor(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.project = self.root / "project"
        self.toolchain = self.root / "toolchain"
        self.project.mkdir()
        (self.toolchain / "bin").mkdir(parents=True)
        (self.toolchain / "lib/lean/Init").mkdir(parents=True)
        (self.toolchain / "bin/lean").write_text("compiler")
        (self.project / "lean-toolchain").write_text("leanprover/lean4:v4.26.0-rc1")
        self.library = self.project / ".lake/packages/mathlib/.lake/build/lib/lean/Mathlib"
        self.library.mkdir(parents=True)
        self.artifact = self.library / "Example.olean"
        self.artifact.write_text("original")
        self.monitor = EnvironmentMonitor(self.project, self.toolchain)
        self.addCleanup(self.monitor.close)
        if not self.monitor.reusable:
            self.skipTest("Linux inotify watches are unavailable")

    def assert_changes_then_stable(self, mutation):
        before = self.monitor.token()
        mutation()
        after = self.monitor.token()
        self.assertNotEqual(before, after)
        self.assertTrue(self.monitor.reusable)
        self.assertEqual(after, self.monitor.token())

    def test_stable_queries_do_not_scan_again(self):
        first = self.monitor.token()
        with patch("lean_environment.os.scandir", side_effect=AssertionError("unexpected scan")):
            self.assertEqual(first, self.monitor.token())
            self.assertEqual(first, self.monitor.token())

    def test_in_place_compiled_file_update(self):
        # Same path and length: no reliance on file size or timestamp polling.
        self.assert_changes_then_stable(lambda: self.artifact.write_text("modified"))

    def test_configuration_and_toolchain_updates(self):
        for name in ("lake-manifest.json", "lakefile.lean", "lakefile.toml", "lean-toolchain"):
            with self.subTest(name=name):
                self.assert_changes_then_stable(lambda: (self.project / name).write_text("changed"))
        self.assert_changes_then_stable(lambda: (self.toolchain / "bin/lean").write_text("new compiler"))
        self.assert_changes_then_stable(lambda: (self.toolchain / "lib/lean/Init/Core.olean").write_text("new core"))

    def test_new_package_and_build_subdirectories_are_watched(self):
        new_library = self.project / ".lake/packages/new_dependency/.lake/build/lib/lean/New/Nested"
        self.assert_changes_then_stable(lambda: new_library.mkdir(parents=True))
        self.assert_changes_then_stable(lambda: (new_library / "New.olean").write_text("initial"))
        self.assert_changes_then_stable(lambda: (new_library / "New.olean").write_text("updated"))
        root_library = self.project / ".lake/build/lib/lean/Project"
        self.assert_changes_then_stable(lambda: root_library.mkdir(parents=True))
        self.assert_changes_then_stable(lambda: (root_library / "Basic.olean").write_text("project module"))

    def test_atomic_replacement_and_deletion(self):
        replacement = self.root / "replacement"
        replacement.write_text("new artifact")
        self.assert_changes_then_stable(lambda: replacement.replace(self.artifact))
        self.assert_changes_then_stable(self.artifact.unlink)

    def test_unrelated_documents_do_not_invalidate(self):
        first = self.monitor.token()
        (self.project / "README.md").write_text("documentation")
        (self.project / "notes").mkdir()
        (self.project / "notes/progress.md").write_text("research")
        self.assertEqual(first, self.monitor.token())

    def test_symbolic_compiled_directory_is_followed(self):
        shared = self.root / "shared_library"
        shared.mkdir()
        path = self.library / "Shared"
        self.assert_changes_then_stable(lambda: path.symlink_to(shared, target_is_directory=True))
        self.assert_changes_then_stable(lambda: (shared / "External.olean").write_text("new"))
        self.assert_changes_then_stable(lambda: (shared / "External.olean").write_text("changed"))

    def test_aliased_artifact_updates_are_observed(self):
        shared = self.root / "shared.olean"
        shared.write_text("old")
        alias = self.library / "Alias.olean"
        self.assert_changes_then_stable(lambda: alias.symlink_to(shared))
        self.assert_changes_then_stable(lambda: shared.write_text("new"))
        hardlink = self.library / "Hardlink.olean"
        self.assert_changes_then_stable(lambda: os.link(shared, hardlink))
        self.assert_changes_then_stable(lambda: shared.write_text("again"))

    def test_external_symlink_target_ancestor_replacement(self):
        external = self.root / "external"
        container = external / "container"
        target = container / "lib/Target.olean"
        target.parent.mkdir(parents=True)
        target.write_text("old")
        intermediate = self.root / "intermediate"
        intermediate.mkdir()
        (intermediate / "current").symlink_to(container, target_is_directory=True)
        alias = self.library / "Alias.olean"
        alias.symlink_to(intermediate / "current/lib/Target.olean")
        self.monitor.token()

        def replace_ancestor():
            container.rename(external / "retired")
            target.parent.mkdir(parents=True)
            target.write_text("replacement")

        self.assert_changes_then_stable(replace_ancestor)
        self.assert_changes_then_stable(lambda: target.write_text("changed after replacement"))

    def test_new_external_hardlink_cannot_bypass_invalidation(self):
        # The alias does not exist when watches are installed, and its parent
        # directory is outside the watched tree.
        alias = self.root / "external_alias.olean"
        self.assert_changes_then_stable(lambda: os.link(self.artifact, alias))
        self.assert_changes_then_stable(lambda: alias.write_text("changed through alias"))

    def test_closed_descriptor_failure_still_disables_reuse(self):
        first = self.monitor.token()
        os.close(self.monitor._fd)
        second = self.monitor.token()
        self.assertNotEqual(first, second)
        self.assertFalse(self.monitor.reusable)
        self.assertNotEqual(second, self.monitor.token())

    def test_concurrent_calls_share_one_current_generation(self):
        first = self.monitor.token()
        with ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(set(pool.map(lambda _: self.monitor.token(), range(32))), {first})
            self.artifact.write_text("concurrent update")
            tokens = set(pool.map(lambda _: self.monitor.token(), range(32)))
        self.assertEqual(len(tokens), 1)
        self.assertNotIn(first, tokens)

    def test_overflow_invalidates_and_reinstalls_watches(self):
        first = self.monitor.token()
        real_read = os.read
        pending = [struct.pack("iIII", -1, _Q_OVERFLOW, 0, 0)]

        def read(fd, size):
            return pending.pop() if pending else real_read(fd, size)

        with patch("lean_environment.os.read", side_effect=read):
            updated = self.monitor.token()
        self.assertNotEqual(first, updated)
        self.assertEqual(updated, self.monitor.token())
        self.assert_changes_then_stable(lambda: self.artifact.write_text("after overflow"))

    def test_watcher_failure_disables_reuse(self):
        first = self.monitor.token()
        with patch("lean_environment.os.read", side_effect=OSError("broken watcher")):
            second = self.monitor.token()
        self.assertNotEqual(first, second)
        self.assertFalse(self.monitor.reusable)
        self.assertNotEqual(second, self.monitor.token())

    def test_close_releases_descriptor_and_never_returns_old_token(self):
        first = self.monitor.token()
        fd = self.monitor._fd
        self.monitor.close()
        self.monitor.close()
        self.assertFalse(self.monitor.reusable)
        with self.assertRaises(OSError):
            os.fstat(fd)
        second = self.monitor.token()
        self.assertNotEqual(first, second)
        self.assertNotEqual(second, self.monitor.token())


class TestUnavailableEnvironmentMonitor(unittest.TestCase):
    def test_unavailable_watcher_never_permits_cached_reuse(self):
        with patch("lean_environment._inotify", side_effect=OSError("not supported")):
            monitor = EnvironmentMonitor("/unused/project", "/unused/toolchain")
        try:
            self.assertFalse(monitor.reusable)
            self.assertNotEqual(monitor.token(), monitor.token())
        finally:
            monitor.close()


if __name__ == "__main__":
    unittest.main()
