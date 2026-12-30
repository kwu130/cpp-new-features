"""Regression tests for per-example reporting and independent CI coverage."""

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
            "gcc": {"modules": "passed", "mdspan": "passed"},
            "clang": {"modules": "passed", "mdspan": "passed"},
        }
        self.output = StringIO()

    def summarize(self):
        with redirect_stdout(self.output):
            return check_coverage.summarize(self.reports, {"modules", "mdspan"})

    def test_every_example_passes_on_both_compilers(self):
        self.assertEqual(self.summarize(), set())
        self.assertEqual(self.output.getvalue().count("2 / 2"), 2)

    def test_skip_on_either_compiler_fails_coverage(self):
        for key in self.reports:
            with self.subTest(key=key), patch.dict(self.reports[key], {"mdspan": SKIP}):
                self.assertEqual(self.summarize(), {"mdspan"})
                self.assertIn("__cpp_lib_mdspan>=202207", self.output.getvalue())

    def test_complementary_passes_do_not_count_as_full_coverage(self):
        self.reports["clang"]["modules"] = "skipped (requires gcc)"
        self.reports["gcc"]["mdspan"] = SKIP
        self.assertEqual(self.summarize(), {"modules", "mdspan"})

    def test_invalid_or_incomplete_reports_fail(self):
        for replacement in (
            {"modules": "passed"}, {}, None,
            {"modules": "passed", "mdspan": "failed"},
            {"modules": "passed", "another": "passed"},
        ):
            with self.subTest(report=replacement), patch.dict(self.reports, {"clang": replacement}), \
                    self.assertRaises(ValueError):
                self.summarize()

    def test_cli_writes_one_line_of_json_with_skip_reasons(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "results.json"
            argv = ["verify_examples.py", "--path", "docs/cpp17/parallel-algorithms.md", "--report", str(path)]
            with patch("sys.argv", argv), patch.object(verify_examples, "compiler_family", return_value="clang"), \
                    patch.object(verify_examples, "supports_feature", return_value=False), \
                    redirect_stdout(self.output):
                self.assertEqual(verify_examples.main(), 0)
            data = path.read_text(encoding="utf-8")
            self.assertEqual(len(data.splitlines()), 1)
            self.assertEqual(json.loads(data), {
                "cpp17-execution-policies": "skipped (requires __cpp_lib_parallel_algorithm>=201603)"
            })
