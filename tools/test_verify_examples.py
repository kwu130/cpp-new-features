"""Regression checks for feature-gated examples and toolchain compatibility."""

import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
from threading import Event
from unittest.mock import patch

import verify_examples as verifier


class RunnerTests(unittest.TestCase):
    def setUp(self):
        verifier.compiler_family.cache_clear()
        self.addCleanup(verifier.compiler_family.cache_clear)
        self.example = verifier.Example(
            identifier="demo", standard="c++20", kind="single",
            compilers="all", source=Path("demo.md"), line=8,
            files={"main.cpp": "int main() {}\n"}, output="ok",
        )
        self.success = subprocess.CompletedProcess([], 0, "ok\n", "")

    def test_compiler_identity_is_cached_and_apple_alias_is_clang(self):
        version = subprocess.CompletedProcess([], 0, "Apple clang version 21", "")
        with patch.object(verifier, "run_command", return_value=version) as run:
            self.example.compilers = "gcc"
            with redirect_stdout(StringIO()) as log:
                verifier.verify_examples([self.example] * 3, "g++", 2)
            run.assert_called_once_with(["g++", "--version"], None, timeout=10)
            self.assertIn("0 passed, 3 skipped", log.getvalue())

    def test_failed_or_unknown_compiler_is_not_assumed_to_be_gcc(self):
        for code, banner in ((1, "g++"), (0, "unrecognized tool")):
            with self.subTest(code=code), patch.object(
                verifier, "run_command", return_value=subprocess.CompletedProcess([], code, banner, "")
            ), self.assertRaises(verifier.VerificationError):
                verifier.compiler_family("c++")

    def test_gcc_module_interface_is_built_before_linking_and_execution(self):
        self.example.kind = "modules"
        self.example.files["math.cppm"] = "export module math;\n"
        banner = subprocess.CompletedProcess([], 0, "g++ (Ubuntu) 14", "")
        with patch.object(verifier, "run_command", side_effect=[banner] + [self.success] * 3) as run:
            self.assertEqual(verifier.verify_one(self.example, "g++"), "passed")
        _, interface, link, execute = run.call_args_list
        self.assertIn("-fmodules-ts", interface.args[0])
        self.assertEqual(interface.args[0][-4:], ["-c", "math.cppm", "-o", "math.o"])
        self.assertIn("math.o", link.args[0])
        self.assertEqual(link.args[0][-1], execute.args[0][0])
        self.assertEqual(execute.kwargs["timeout"], 10)

    def test_clang_builds_and_imports_pcm_before_running_module_example(self):
        self.example.kind = "modules"
        self.example.files["math.cppm"] = "export module math;\n"
        with patch.object(verifier, "compiler_family", return_value="clang"), \
                patch.object(verifier, "run_command", return_value=self.success) as run:
            self.assertEqual(verifier.verify_one(self.example, "clang++"), "passed")
        interface, link, execute = run.call_args_list
        self.assertIn("-fmodule-output=math.pcm", interface.args[0])
        self.assertIn("-fmodule-file=math=math.pcm", link.args[0])
        for command in (interface, link):
            self.assertIn("-fcxx-modules", command.args[0])
            self.assertNotIn("-fmodules-ts", command.args[0])
            self.assertIn("math.o", command.args[0])
        self.assertEqual(link.args[0][-1], execute.args[0][0])

    def test_serial_mode_stops_at_first_failure(self):
        with patch.object(verifier, "verify_one", side_effect=verifier.VerificationError("bad output")) as verify, \
                self.assertRaisesRegex(verifier.VerificationError, "bad output"):
            verifier.verify_examples([self.example] * 3, "c++", 1)
        self.assertEqual(verify.call_count, 1)

    def test_module_build_stops_at_failed_interface_and_shows_command(self):
        self.example.kind = "modules"
        self.example.files["math.cppm"] = "export module math;\n"
        failure = subprocess.CompletedProcess([], 1, "", "bad interface")
        with patch.object(verifier, "compiler_family", return_value="gcc"), \
                patch.object(verifier, "run_command", return_value=failure) as run, \
                self.assertRaisesRegex(verifier.VerificationError, "math.cppm -o math.o") as raised:
            verifier.verify_one(self.example, "g++")
        self.assertEqual(run.call_count, 1)
        self.assertIn("bad interface", str(raised.exception))

    def test_timeouts_include_example_location_and_command(self):
        for stage, seconds in (("compile", 30), ("execute", 10)):
            results = [subprocess.TimeoutExpired("cmd", seconds)]
            if stage == "execute":
                results.insert(0, self.success)
            with self.subTest(stage=stage), patch.object(verifier, "compiler_family", return_value="clang"), \
                    patch.object(subprocess, "run", side_effect=results), \
                    self.assertRaisesRegex(verifier.VerificationError, f"demo.md:8: demo timed out after {seconds}s"):
                verifier.verify_one(self.example, "clang++")

    def test_parallel_results_follow_input_order_even_if_second_finishes_first(self):
        ready = Event()

        def check(example, compiler):
            if example.identifier == "demo":
                self.assertTrue(ready.wait(5))
                return "passed"
            ready.set()
            return "skipped (requires gcc)"

        examples = [self.example, replace(self.example, identifier="second")]
        with patch.object(verifier, "compiler_family", return_value="clang"), \
                patch.object(verifier, "verify_one", side_effect=check), redirect_stdout(StringIO()) as log:
            verifier.verify_examples(examples, "clang++", 2)
        self.assertEqual(log.getvalue().splitlines(), [
            "PASS demo", "SKIP second (requires gcc)", "verified with clang++: 1 passed, 1 skipped",
        ])

    def test_parallel_output_mismatch_is_not_a_skip(self):
        failure = subprocess.CompletedProcess([], 0, "ok \n", "")
        with patch.object(verifier, "compiler_family", return_value="clang"), \
                patch.object(verifier, "run_command", side_effect=[self.success, failure]), \
                self.assertRaisesRegex(verifier.VerificationError, "demo.md:8: demo output mismatch"):
            verifier.verify_examples([self.example], "clang++", 2)

    def test_invalid_parallelism_rejected_before_collection(self):
        with patch("sys.argv", ["verify_examples.py", "-j", "0"]), redirect_stderr(StringIO()) as log, \
                self.assertRaises(SystemExit) as raised:
            verifier.main()
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("--jobs", log.getvalue())


class StacktraceLinkTests(unittest.TestCase):
    def setUp(self):
        verifier.stacktrace_link_flags.cache_clear()
        self.example = verifier.Example(
            identifier="stacktrace-test", standard="c++23", kind="single",
            compilers="all", source=Path("example.md"), line=1,
            files={"main.cpp": "int main() {}\n"},
            requires="__cpp_lib_stacktrace>=202011",
        )

    def result(self, stdout="", code=0):
        return subprocess.CompletedProcess([], code, stdout, "")

    def test_clang_with_libstdcxx_links_archive_after_source(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "libstdc++exp.a"
            archive.touch()
            with patch.object(verifier, "compiler_family", return_value="clang"), \
                    patch.object(verifier, "supports_feature", return_value=True), \
                    patch.object(verifier, "run_command", side_effect=[
                        self.result("CPP_DOC_LIBSTDCXX\n"),
                        self.result(str(archive) + "\n"),
                        self.result(), self.result(),
                    ]) as run:
                self.assertEqual(verifier.verify_one(self.example, "clang++"), "passed")
                command = run.call_args_list[2].args[0]
                self.assertGreater(command.index(str(archive)), command.index("main.cpp"))
                self.assertIn("-std=c++23", command)
                self.assertIn("-pedantic", command)

    def test_older_libstdcxx_uses_backtrace_archive(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "libstdc++_libbacktrace.a"
            archive.touch()
            with patch.object(verifier, "run_command", side_effect=[
                self.result("CPP_DOC_LIBSTDCXX\n"), self.result("libstdc++exp.a\n"),
                self.result(str(archive) + "\n"),
            ]):
                self.assertEqual(verifier.stacktrace_link_flags("g++", "c++23"), (str(archive),))

    def test_libcxx_does_not_link_gnu_support_libraries(self):
        with patch.object(verifier, "run_command", return_value=self.result()) as run:
            self.assertEqual(verifier.stacktrace_link_flags("clang++", "c++23"), ())
            self.assertEqual(run.call_count, 1)

    def test_missing_support_library_fails_instead_of_skipping(self):
        with patch.object(verifier, "run_command", side_effect=[
            self.result("CPP_DOC_LIBSTDCXX\n"), self.result("libstdc++exp.a\n"),
            self.result("libstdc++_libbacktrace.a\n"),
        ]):
            with self.assertRaisesRegex(verifier.VerificationError, "support library was not found"):
                verifier.stacktrace_link_flags("clang++", "c++23")

    def test_probe_failure_is_not_treated_as_another_standard_library(self):
        with patch.object(verifier, "run_command", return_value=self.result(code=1)):
            with self.assertRaisesRegex(verifier.VerificationError, "probe failed"):
                verifier.stacktrace_link_flags("clang++", "c++23")

    def test_unsupported_feature_skips_before_library_lookup(self):
        with patch.object(verifier, "compiler_family", return_value="clang"), \
                patch.object(verifier, "supports_feature", return_value=False), \
                patch.object(verifier, "stacktrace_link_flags") as flags:
            self.assertTrue(verifier.verify_one(self.example, "clang++").startswith("skipped"))
            flags.assert_not_called()

    def test_supported_feature_compile_error_still_fails(self):
        with patch.object(verifier, "compiler_family", return_value="clang"), \
                patch.object(verifier, "supports_feature", return_value=True), \
                patch.object(verifier, "stacktrace_link_flags", return_value=()), \
                patch.object(verifier, "run_command", return_value=self.result(code=1)):
            with self.assertRaisesRegex(verifier.VerificationError, "failed to compile"):
                verifier.verify_one(self.example, "clang++")


class ForwardLikeCompatibilityTests(unittest.TestCase):
    def test_clang_uses_library_definition_only_for_forward_like_examples(self):
        for family, requirement, expected in (
            ("clang", "__cpp_lib_forward_like>=202207", True),
            ("gcc", "__cpp_lib_forward_like>=202207", False),
            ("clang", None, False),
        ):
            with self.subTest(family=family, requirement=requirement):
                example = verifier.Example(
                    identifier="compatibility-test", standard="c++23", kind="single",
                    compilers="all", source=Path("example.md"), line=1,
                    files={"main.cpp": "int main() {}\n"}, requires=requirement,
                )
                result = subprocess.CompletedProcess([], 0, "", "")
                with patch.object(verifier, "compiler_family", return_value=family), \
                        patch.object(verifier, "supports_feature", return_value=True), \
                        patch.object(verifier, "run_command", return_value=result) as run:
                    self.assertEqual(verifier.verify_one(example, "c++"), "passed")
                    command = run.call_args_list[0].args[0]
                    self.assertEqual("-fno-builtin-std-forward_like" in command, expected)
                    self.assertIn("-std=c++23", command)
                    self.assertIn("-pedantic", command)


if __name__ == "__main__":
    unittest.main()
