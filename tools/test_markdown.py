"""Checks for Markdown extraction and validation without a C++ compiler."""

import tempfile
import unittest
from pathlib import Path

import verify_examples as verifier


META = 'id="demo" std="c++20" file="main.cpp" kind="single" compilers="all"'


def block(metadata=META):
    return f"```cpp example {metadata}\nint main() {{}}\n```\n"


class MarkdownTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.page = self.root / "demo.md"

    def collect(self, content, selection=None):
        self.page.write_text(content, encoding="utf-8")
        return verifier.collect_examples(self.root, selection)

    def test_fences_and_inline_code_do_not_create_links_or_examples(self):
        content = (
            "````text\n```cpp\n[ignored](missing.md)\n```\n````\n"
            "Use `[ignored](missing.md)`.\n"
            "~~~cpp example " + META + '\nint main() {}\n~~~\n'
        )
        example, = self.collect(content)
        self.assertEqual(example.files, {"main.cpp": "int main() {}\n"})
        self.assertEqual(example.line, 7)

    def test_unclosed_fence_points_to_opening_line(self):
        with self.assertRaisesRegex(verifier.VerificationError, "demo.md:2: unclosed"):
            self.collect("# Title\n````text\n```\n")

    def test_legacy_comment_and_conflicting_inline_metadata(self):
        comment = f"<!-- example {META} -->\n\n"
        example, = self.collect(comment + "```cpp\nint main() {}\n```\n")
        self.assertEqual(example.line, 1)
        with self.assertRaisesRegex(verifier.VerificationError, "both comment and inline"):
            self.collect(comment + block())

    def test_invalid_metadata_fails_during_collection(self):
        for metadata, reason in (
            (META + ' ouput="42"', "unknown metadata"),
            (META + ' requires="broken"', "feature macro"),
            (META + ' id="twice"', "duplicate metadata"),
            (META.replace("single", "typo"), "unknown kind"),
            (META.replace("single", "modules").replace("all", "clang"), "clang only"),
            (META.replace("main.cpp", "../main.cpp"), "invalid filename"),
            (META.replace("demo", "../demo"), "invalid example ID"),
            (META.replace("c++20", "c++99"), "unsupported standard"),
        ):
            with self.subTest(metadata=metadata), self.assertRaisesRegex(verifier.VerificationError, reason):
                self.collect(block(metadata))

    def test_module_files_and_output_must_agree_even_when_skipped(self):
        main = META.replace("single", "modules").replace("all", "gcc") + ' output="42"'
        interface = main.replace("main.cpp", "math.cppm")
        example, = self.collect(block(interface) + block(main))
        self.assertEqual(set(example.files), {"main.cpp", "math.cppm"})
        for content, reason in (
            (block(main), "missing files: math.cppm"),
            (block(main) * 2, "duplicate file"),
            (block(interface) + block(main.replace("42", "41")), "inconsistent"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(verifier.VerificationError, reason):
                self.collect(content)

    def test_local_and_cross_page_anchors_with_selected_path(self):
        target = self.root / "other page.md"
        target.write_text("## 多参数 `operator[]`：用法\n", encoding="utf-8")
        content = (
            "# 入口\n## RAII\n## RAII\n"
            "[重复](#raii-1) [其他](other%20page.md#多参数-operator用法)\n" + block()
        )
        self.assertEqual(len(self.collect(content, "./demo.md")), 1)
        target.write_text("~~~text\n## 多参数 operator：用法\n~~~\n", encoding="utf-8")
        with self.assertRaisesRegex(verifier.VerificationError, "demo.md:4: broken heading link"):
            self.collect(content, "demo.md")

    def test_broken_links_report_location_and_destination(self):
        for target in ("#absent", "missing.md", "../outside.md", "%2e%2e/outside.md"):
            with self.subTest(target=target), self.assertRaises(verifier.VerificationError) as raised:
                self.collect(f"# Intro\n[link]({target})\n" + block())
            self.assertIn("demo.md:2:", str(raised.exception))
            self.assertIn(target, str(raised.exception))

    def test_selection_cannot_load_examples_outside_repository(self):
        with self.assertRaisesRegex(verifier.VerificationError, "path escapes repository"):
            verifier.collect_examples(self.root, "../outside.md")
        with tempfile.TemporaryDirectory() as directory:
            outside = Path(directory) / "outside.md"
            outside.write_text(block(), encoding="utf-8")
            try:
                self.page.symlink_to(outside)
            except OSError as error:
                self.skipTest(f"symlinks unavailable: {error}")
            with self.assertRaisesRegex(verifier.VerificationError, "path escapes repository"):
                verifier.collect_examples(self.root, None)

    def test_directory_selection_is_exact_and_short_queries_still_work(self):
        directory = self.root / "docs"
        directory.mkdir()
        (directory / "topic.md").write_text(block(), encoding="utf-8")
        (self.root / "docs-old.md").write_text(block(), encoding="utf-8")
        for query in ("docs", "topic", "docs/topic.md"):
            with self.subTest(query=query):
                example, = verifier.collect_examples(self.root, query)
                self.assertEqual(example.source, directory / "topic.md")
        with self.assertRaisesRegex(verifier.VerificationError, "cross-document duplicate"):
            verifier.collect_examples(self.root, None)
