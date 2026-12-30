"""Regression tests for per-example reporting and combined CI coverage."""

import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import check_coverage
import verify_examples


SKIP = "skipped (requires __cpp_lib_mdspan>=202207)"


class CoverageTests(unittest.TestCase):
    def setUp(self):
        self.reports = {
            "gcc": {"modules": "passed", "mdspan": SKIP},
            "clang": {"modules": "skipped (requires gcc)", "mdspan": SKIP},
            "gcc16": {"mdspan": "passed"},
        }
        self.output = StringIO()

    def summarize(self):
        with redirect_stdout(self.output):
            return check_coverage.summarize(self.reports, {"modules", "mdspan"}, {"mdspan"})

    def test_supplement_covers_shared_skip(self):
        self.assertEqual(self.summarize(), set())
        summary = self.output.getvalue()
        self.assertIn("共同跳过 **1**", summary)
        self.assertIn("**2/2**", summary)
        self.assertIn("__cpp_lib_mdspan>=202207", summary)
        self.assertIn("范围外", summary)

    def test_uncovered_example_is_reported_even_outside_supplement(self):
        self.reports["gcc16"]["mdspan"] = SKIP
        self.reports["gcc"]["modules"] = "skipped (requires gcc)"
        self.assertEqual(self.summarize(), {"modules", "mdspan"})
        self.assertIn("**0/2**", self.output.getvalue())

    def test_one_baseline_pass_is_enough(self):
        self.reports["gcc16"]["mdspan"] = SKIP
        self.reports["clang"]["mdspan"] = "passed"
        self.assertEqual(self.summarize(), set())

    def test_invalid_or_incomplete_reports_fail(self):
        for key, replacement in (
            ("gcc", {"modules": "passed"}),
            ("clang", {}),
            ("gcc16", {"mdspan": "failed"}),
            ("gcc16", {"another": "passed"}),
        ):
            with self.subTest(key=key), patch.dict(self.reports, {key: replacement}), self.assertRaises(ValueError):
                self.summarize()

    def test_cli_writes_one_line_of_json_with_skip_reasons(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "results.json"
            argv = ["verify_examples.py", "--path", "docs/cpp20/modules.md", "--report", str(path)]
            with patch("sys.argv", argv), patch.object(verify_examples, "compiler_family", return_value="clang"), \
                    redirect_stdout(self.output):
                self.assertEqual(verify_examples.main(), 0)
            data = path.read_text(encoding="utf-8")
            self.assertEqual(len(data.splitlines()), 1)
            self.assertEqual(json.loads(data), {"cpp20-modules": "skipped (requires gcc)"})
