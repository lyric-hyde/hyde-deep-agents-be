import os
import tempfile
import unittest
from pathlib import Path

from hyde_deep_agent.data_sources import active_data_sources
from hyde_deep_agent.defaults import default_control_plane
from hyde_deep_agent.scanner import scan_data_root


class ScannerHardeningTests(unittest.TestCase):
    def test_scan_rejects_roots_outside_allowed_roots(self) -> None:
        with tempfile.TemporaryDirectory() as allowed, tempfile.TemporaryDirectory() as outside:
            Path(outside, "secret.txt").write_text("secret", encoding="utf-8")
            with self.assertRaises(ValueError):
                scan_data_root(outside, allowed_roots=[allowed])

    def test_scan_skips_symlink_escape_and_sanitizes_paths(self) -> None:
        with tempfile.TemporaryDirectory() as allowed, tempfile.TemporaryDirectory() as outside:
            allowed_root = Path(allowed)
            outside_file = Path(outside, "secret.txt")
            outside_file.write_text("secret", encoding="utf-8")
            Path(allowed_root, "visible.txt").write_text("visible", encoding="utf-8")
            os.symlink(outside_file, Path(allowed_root, "escaped.txt"))

            manifest = scan_data_root(allowed, allowed_roots=[allowed])

        paths = [item.path for item in manifest.files]
        self.assertEqual(paths, ["visible.txt"])
        self.assertFalse(Path(manifest.data_root).is_absolute())
        self.assertTrue(all(not Path(path).is_absolute() for path in paths))
        self.assertTrue(all(item.relative_path == item.path for item in manifest.files))

    def test_scan_limit_is_applied_to_returned_files(self) -> None:
        with tempfile.TemporaryDirectory() as allowed:
            for idx in range(3):
                Path(allowed, "file-%s.txt" % idx).write_text("content", encoding="utf-8")

            manifest = scan_data_root(allowed, limit=1, allowed_roots=[allowed])

        self.assertEqual(len(manifest.files), 1)

    def test_relative_scan_root_is_anchored_to_allowed_root(self) -> None:
        with tempfile.TemporaryDirectory() as allowed:
            nested = Path(allowed, "nested")
            nested.mkdir()
            Path(nested, "file.txt").write_text("content", encoding="utf-8")

            manifest = scan_data_root("nested", allowed_roots=[allowed])

        self.assertEqual([item.path for item in manifest.files], ["file.txt"])

    def test_scan_rejects_parent_directory_segments(self) -> None:
        with tempfile.TemporaryDirectory() as allowed:
            with self.assertRaises(ValueError):
                scan_data_root("../outside", allowed_roots=[allowed])

    def test_unknown_data_source_id_does_not_fall_back_to_default_local(self) -> None:
        control_plane = default_control_plane()

        with self.assertRaises(ValueError):
            active_data_sources(control_plane, ["missing-source"])


if __name__ == "__main__":
    unittest.main()
