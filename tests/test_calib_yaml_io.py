"""Atomic YAML session writes and retrying transient reads."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from common.lib import calib_yaml_io


class CalibrationYamlIoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "calib_session.yml"

    def test_atomic_write_replaces_complete_yaml_and_preserves_mode(self):
        self.path.write_text("run: 1\n", encoding="utf-8")
        self.path.chmod(0o640)

        calib_yaml_io.write_yaml_atomic(self.path, {"run": 2171, "steps": ["dc_ch_resi"]})

        self.assertEqual(
            yaml.safe_load(self.path.read_text(encoding="utf-8")),
            {"run": 2171, "steps": ["dc_ch_resi"]},
        )
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o640)
        self.assertEqual(list(self.path.parent.glob(".calib_session.yml.*")), [])

    def test_atomic_text_write_replaces_complete_content_and_preserves_mode(self):
        self.path.write_text("old content\n", encoding="utf-8")
        self.path.chmod(0o640)

        calib_yaml_io.write_text_atomic(self.path, "complete new content\n")

        self.assertEqual(self.path.read_text(encoding="utf-8"), "complete new content\n")
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o640)
        self.assertEqual(list(self.path.parent.glob(".calib_session.yml.*")), [])

    def test_failed_atomic_text_publication_keeps_previous_file(self):
        self.path.write_text("old content\n", encoding="utf-8")
        with mock.patch.object(calib_yaml_io.os, "replace", side_effect=OSError("publish failed")):
            with self.assertRaises(OSError):
                calib_yaml_io.write_text_atomic(self.path, "new content\n")

        self.assertEqual(self.path.read_text(encoding="utf-8"), "old content\n")
        self.assertEqual(list(self.path.parent.glob(".calib_session.yml.*")), [])

    def test_failed_serialization_keeps_previous_file(self):
        self.path.write_text("run: 1\n", encoding="utf-8")
        with mock.patch.object(calib_yaml_io.yaml, "safe_dump", side_effect=ValueError("bad")):
            with self.assertRaises(ValueError):
                calib_yaml_io.write_yaml_atomic(self.path, {"run": 2})

        self.assertEqual(self.path.read_text(encoding="utf-8"), "run: 1\n")
        self.assertEqual(list(self.path.parent.glob(".calib_session.yml.*")), [])

    def test_empty_transient_read_retries_until_mapping_is_available(self):
        self.path.write_text("", encoding="utf-8")
        with mock.patch.object(
            calib_yaml_io.yaml, "safe_load", side_effect=[None, {"run": 2171}],
        ) as safe_load, mock.patch.object(calib_yaml_io.time, "sleep") as sleep:
            document = calib_yaml_io.read_yaml_retry(
                self.path, require_mapping=True, attempts=3, delay_s=0.01,
            )

        self.assertEqual(document, {"run": 2171})
        self.assertEqual(safe_load.call_count, 2)
        sleep.assert_called_once_with(0.01)

    def test_mapping_read_returns_none_after_retry_exhaustion(self):
        self.path.write_text("", encoding="utf-8")
        with mock.patch.object(calib_yaml_io.time, "sleep"):
            document = calib_yaml_io.read_yaml_retry(
                self.path, require_mapping=True, attempts=2, delay_s=0,
            )
        self.assertIsNone(document)


if __name__ == "__main__":
    unittest.main()
