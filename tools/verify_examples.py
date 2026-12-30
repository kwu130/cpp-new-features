#!/usr/bin/env python3
"""Extract, compile, and run every verified C++ block in the Markdown tree."""

from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import lru_cache, partial
from pathlib import Path
from urllib.parse import unquote


META_RE = re.compile(r'^\s*<!--\s*example\s+(.+?)\s*-->\s*$')
FENCE_RE = re.compile(r'^ {0,3}(`{3,}|~{3,})(.*)$')
HEADING_RE = re.compile(r"^ {0,3}#{1,6}\s+(.+)$")
INLINE_CODE_RE = re.compile(r"(`+)[^`]+?\1")
LINK_RE = re.compile(r'(?<!!)\[([^\]]+)\]\(([^)]+)\)')
EXAMPLE_FILES = {"single": {"main.cpp"}, "modules": {"math.cppm", "main.cpp"}}
VALID_STANDARDS = {"c++11", "c++14", "c++17", "c++20", "c++23"}
REQUIREMENT_RE = re.compile(r"(__cpp(?:_lib)?_[a-z0-9_]+)>=(\d+)L?")


@dataclass
class Example:
    identifier: str
    standard: str
    kind: str
    compilers: str
    source: Path
    line: int
    output: str | None = None
    files: dict[str, str] = field(default_factory=dict)
    requires: str | None = None


class VerificationError(RuntimeError):
    pass


def parse_metadata(raw: str, source: Path, line: int) -> dict[str, str]:
    try:
        tokens = shlex.split(raw)
    except ValueError as error:
        raise VerificationError(f"{source}:{line}: invalid metadata: {error}") from error
    values: dict[str, str] = {}
    for token in tokens:
        if "=" not in token:
            raise VerificationError(f"{source}:{line}: invalid metadata token {token!r}")
        key, value = token.split("=", 1)
        if key in values:
            raise VerificationError(f"{source}:{line}: duplicate metadata key {key!r}")
        values[key] = value
    return values


def markdown_files(root: Path, selected: str | None) -> list[Path]:
    target = (root / selected).resolve() if selected else root
    if not target.is_relative_to(root):
        raise VerificationError(f"path escapes repository: {selected}")
    if target.is_file() and target.suffix == ".md":
        return [target]
    if target.is_dir():
        candidates = target.rglob("*.md")
    else:
        # Retain substring selection for short queries such as "move-semantics".
        candidates = (p for p in root.rglob("*.md") if selected in str(p.relative_to(root)))
    files = []
    for path in candidates:
        if not path.resolve().is_relative_to(root):
            raise VerificationError(f"path escapes repository: {path}")
        if path.is_file():
            files.append(path)
    return sorted(files)


@dataclass
class CodeBlock:
    line: int
    info: str
    body: str
    comment: tuple[int, str] | None


@dataclass
class Document:
    blocks: list[CodeBlock] = field(default_factory=list)
    anchors: set[str] = field(default_factory=set)
    links: list[tuple[int, str]] = field(default_factory=list)


def scan_document(path: Path) -> Document:
    """Index the repository's ATX headings, inline links and fenced code in one pass."""
    document = Document()
    lines = iter(enumerate(path.read_text(encoding="utf-8").splitlines(), 1))
    comment = None
    for number, line in lines:
        fence = FENCE_RE.match(line)
        if fence:
            marker, info = fence.groups()
            # Only a matching marker at least as long can close a fenced block.
            closing = re.compile(r"^ {0,3}" + marker + marker[0] + r"*\s*$")
            body = []
            for _, content in lines:
                if closing.match(content):
                    break
                body.append(content)
            else:
                raise VerificationError(f"{path}:{number}: unclosed code fence")
            fields = info.split(maxsplit=1)
            if fields and fields[0] == "cpp":
                metadata = fields[1].strip() if len(fields) > 1 else ""
                document.blocks.append(CodeBlock(number, metadata, "\n".join(body) + "\n", comment))
            comment = None
            continue
        meta = META_RE.match(line)
        if meta:
            comment = (number, meta.group(1))
            continue
        if not line.strip():
            continue
        comment = None
        heading = HEADING_RE.match(line)
        if heading:
            title = re.sub(r"\s+#+$", "", heading.group(1).strip())
            title = LINK_RE.sub(lambda match: match.group(1), title)
            base = re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-")
            anchor = base
            suffix = 0
            while anchor in document.anchors:
                suffix += 1
                anchor = f"{base}-{suffix}"
            document.anchors.add(anchor)
        for match in LINK_RE.finditer(INLINE_CODE_RE.sub("code", line)):
            destination = match.group(2).strip()
            if not destination.startswith(("https://", "http://", "mailto:")):
                document.links.append((number, destination))
    return document


def validate_links(root: Path, documents: dict[Path, Document]) -> None:
    anchors = {path: doc.anchors for path, doc in documents.items()}
    for path, document in documents.items():
        for number, destination in document.links:
            relative, _, fragment = destination.partition("#")
            target = (path.parent / unquote(relative)).resolve() if relative else path
            if not target.is_relative_to(root):
                raise VerificationError(f"{path}:{number}: link escapes repository: {destination}")
            if not target.exists():
                raise VerificationError(f"{path}:{number}: broken relative link: {destination}")
            if fragment and target.suffix == ".md" and target.is_file():
                # A --path selection may link to a chapter outside the selected files.
                if target not in anchors:
                    anchors[target] = scan_document(target).anchors
                if unquote(fragment) not in anchors[target]:
                    raise VerificationError(f"{path}:{number}: broken heading link: {destination}")


def block_metadata(path: Path, block: CodeBlock) -> tuple[int, dict[str, str]]:
    if block.info:
        parts = block.info.split(maxsplit=1)
        if len(parts) != 2 or parts[0] != "example":
            raise VerificationError(f"{path}:{block.line}: invalid cpp fence info; expected 'example key=value ...'")
        if block.comment:
            raise VerificationError(f"{path}:{block.line}: cpp fence has both comment and inline metadata")
        line, raw = block.line, parts[1]
    elif block.comment:
        line, raw = block.comment
    else:
        raise VerificationError(f"{path}:{block.line}: cpp fence has no example metadata")

    metadata = parse_metadata(raw, path, line)
    required = {"id", "std", "file", "kind", "compilers"}
    missing = sorted(required - metadata.keys())
    if missing:
        raise VerificationError(f"{path}:{line}: missing metadata: {', '.join(missing)}")
    unknown = sorted(metadata.keys() - required - {"output", "requires"})
    if unknown:
        raise VerificationError(f"{path}:{line}: unknown metadata: {', '.join(unknown)}")
    if not metadata["id"].strip() or any(c in metadata["id"] for c in "/\\\0"):
        raise VerificationError(f"{path}:{line}: invalid example ID {metadata['id']!r}")
    if metadata["std"] not in VALID_STANDARDS:
        raise VerificationError(f"{path}:{line}: unsupported standard {metadata['std']!r}")
    if metadata["compilers"] not in {"all", "gcc", "clang"}:
        raise VerificationError(f"{path}:{line}: invalid compilers value")
    kind = metadata["kind"]
    if kind not in EXAMPLE_FILES:
        raise VerificationError(f"{path}:{line}: unknown kind {kind!r}")
    if metadata["file"] not in EXAMPLE_FILES[kind]:
        raise VerificationError(f"{path}:{line}: invalid filename {metadata['file']!r} for {kind}")
    if "requires" in metadata and not REQUIREMENT_RE.fullmatch(metadata["requires"]):
        raise VerificationError(
            f"{path}:{line}: requires must be a feature macro comparison, e.g. __cpp_lib_expected>=202202"
        )
    return line, metadata


def collect_examples(root: Path, selected: str | None) -> list[Example]:
    root = root.resolve()
    documents = {path: scan_document(path) for path in markdown_files(root, selected)}
    validate_links(root, documents)
    groups: dict[str, Example] = {}
    for path, document in documents.items():
        for block in document.blocks:
            meta_line, metadata = block_metadata(path, block)
            requirement = metadata.get("requires")
            identifier = metadata["id"]
            example = groups.get(identifier)
            if example is None:
                example = Example(
                    identifier=identifier,
                    standard=metadata["std"],
                    kind=metadata["kind"],
                    compilers=metadata["compilers"],
                    source=path,
                    line=meta_line,
                    output=metadata.get("output"),
                    requires=requirement,
                )
                groups[identifier] = example
            elif (
                example.standard != metadata["std"]
                or example.kind != metadata["kind"]
                or example.compilers != metadata["compilers"]
                or example.source != path
                or example.requires != requirement
                or example.output != metadata.get("output")
            ):
                raise VerificationError(
                    f"{path}:{meta_line}: inconsistent or cross-document duplicate ID {identifier!r} "
                    f"(first declared at {example.source}:{example.line})"
                )
            filename = metadata["file"]
            if filename in example.files:
                raise VerificationError(f"{path}:{meta_line}: duplicate file {filename!r} in {identifier!r}")
            example.files[filename] = block.body
    for example in groups.values():
        missing = EXAMPLE_FILES[example.kind] - example.files.keys()
        if missing:
            raise VerificationError(
                f"{example.source}:{example.line}: {example.identifier} missing files: {', '.join(sorted(missing))}"
            )
    if not groups:
        raise VerificationError("no examples matched the requested selection")
    return list(groups.values())


def run_command(command: list[str], cwd: Path | None, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(command, cwd=cwd, text=True, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as error:
        raise VerificationError(f"timed out after {timeout}s: {shlex.join(command)}") from error


@lru_cache(maxsize=None)
def compiler_family(compiler: str) -> str:
    result = run_command([compiler, "--version"], None, timeout=10)
    identity = (result.stdout + result.stderr).lower()
    if result.returncode != 0:
        raise VerificationError(f"{compiler} --version failed:\n{result.stdout}{result.stderr}")
    if "clang" in identity:
        return "clang"
    if any(marker in identity for marker in ("gcc", "g++", "free software foundation")):
        return "gcc"
    raise VerificationError(f"unrecognized compiler: {compiler}\n{result.stdout}{result.stderr}")


@lru_cache(maxsize=None)
def supports_feature(compiler: str, standard: str, requirement: str) -> bool:
    """Check the advertised feature, without treating a failed compiler as a skip."""
    match = REQUIREMENT_RE.fullmatch(requirement)
    assert match is not None
    macro, minimum = match.groups()
    with tempfile.TemporaryDirectory(prefix="cpp-doc-feature-") as directory:
        work = Path(directory)
        probe = work / "feature.cpp"
        probe.write_text(
            f"#include <version>\n#if defined({macro}) && {macro} >= {minimum}L\n"
            "CPP_DOC_FEATURE_AVAILABLE\n#endif\n", encoding="utf-8"
        )
        result = run_command([compiler, f"-std={standard}", "-E", "-P", str(probe)], work)
        if result.returncode != 0:
            raise VerificationError(
                f"feature probe failed for {compiler} ({standard}):\n{result.stdout}{result.stderr}"
            )
        return "CPP_DOC_FEATURE_AVAILABLE" in result.stdout.splitlines()


@lru_cache(maxsize=None)
def stacktrace_link_flags(compiler: str, standard: str) -> tuple[str, ...]:
    """Resolve libstdc++'s separate stacktrace runtime, also when using Clang."""
    with tempfile.TemporaryDirectory(prefix="cpp-doc-stacktrace-") as directory:
        work = Path(directory)
        probe = work / "library.cpp"
        probe.write_text(
            "#include <version>\n#ifdef __GLIBCXX__\nCPP_DOC_LIBSTDCXX\n#endif\n",
            encoding="utf-8",
        )
        result = run_command([compiler, f"-std={standard}", "-E", "-P", str(probe)], work)
        if result.returncode != 0:
            raise VerificationError(f"standard library probe failed:\n{result.stdout}{result.stderr}")
        if "CPP_DOC_LIBSTDCXX" not in result.stdout.splitlines():
            return ()
        # GCC 14+ uses stdc++exp; older GCC 13 installations use libbacktrace.
        for library in ("libstdc++exp.a", "libstdc++_libbacktrace.a"):
            result = run_command([compiler, f"-print-file-name={library}"], work)
            if result.returncode != 0:
                raise VerificationError(f"stacktrace library lookup failed:\n{result.stdout}{result.stderr}")
            path = Path(result.stdout.strip())
            if path.is_absolute() and path.is_file():
                return (str(path),)
        raise VerificationError(
            f"{compiler}: libstdc++ advertises stacktrace but its support library was not found; "
            "install the matching libstdc++ development package "
            "(libstdc++exp.a or libstdc++_libbacktrace.a)"
        )


def compile_example(example: Example, compiler: str, family: str, work: Path) -> Path:
    executable = work / "example"
    common = [compiler, f"-std={example.standard}", "-Wall", "-Wextra", "-pedantic"]
    requirement = example.requires or ""
    if family == "clang" and requirement.startswith("__cpp_lib_forward_like>="):
        # Clang's builtin can bypass return-type deduction in libstdc++ 14.
        # Use the actual library definition: llvm/llvm-project#64029.
        common.append("-fno-builtin-std-forward_like")
    link_flags = ()
    if requirement.startswith("__cpp_lib_stacktrace>="):
        link_flags = stacktrace_link_flags(compiler, example.standard)

    if example.kind == "modules":
        if family == "clang":
            common.append("-fcxx-modules")
            interface = ["-fmodule-output=math.pcm"]
            importer = ["-fmodule-file=math=math.pcm"]
        else:
            common.append("-fmodules-ts")
            interface = ["-x", "c++"]
            importer = []
        commands = [
            common + interface + ["-c", "math.cppm", "-o", "math.o"],
            common + importer + ["main.cpp", "math.o", *link_flags, "-o", str(executable)],
        ]
    else:
        commands = [common + ["main.cpp", "-pthread", *link_flags, "-o", str(executable)]]
    for command in commands:
        result = run_command(command, work)
        if result.returncode != 0:
            raise VerificationError(
                f"failed to compile\ncommand: {shlex.join(command)}\n{result.stdout}{result.stderr}"
            )
    return executable


def verify_one(example: Example, compiler: str) -> str:
    location = f"{example.source}:{example.line}: {example.identifier}"
    try:
        family = compiler_family(compiler)
        if example.compilers not in {"all", family}:
            return f"skipped (requires {example.compilers})"
        if example.requires and not supports_feature(compiler, example.standard, example.requires):
            return f"skipped (requires {example.requires})"

        with tempfile.TemporaryDirectory(prefix="cpp-doc-example-") as directory:
            work = Path(directory)
            for filename, content in example.files.items():
                (work / filename).write_text(content, encoding="utf-8")
            executable = compile_example(example, compiler, family, work)
            execution = run_command([str(executable)], work, timeout=10)
        if execution.returncode != 0:
            raise VerificationError(f"exited with {execution.returncode}\n{execution.stdout}{execution.stderr}")
        actual = execution.stdout.rstrip("\n")
        if example.output is not None and actual != example.output:
            raise VerificationError(f"output mismatch\nexpected: {example.output!r}\nactual: {actual!r}")
    except (VerificationError, OSError, UnicodeError) as error:
        raise VerificationError(f"{location} {error}") from error
    return "passed"


def verification_results(examples: list[Example], compiler: str, jobs: int) -> Iterator[str]:
    verify = partial(verify_one, compiler=compiler)
    if jobs == 1:
        yield from map(verify, examples)
        return
    # Probe once before starting workers. Pool.map preserves document order.
    compiler_family(compiler)
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        yield from pool.map(verify, examples)


def verify_examples(examples: list[Example], compiler: str, jobs: int) -> dict[str, str]:
    results = {}
    passed = skipped = 0
    for status, example in zip(verification_results(examples, compiler, jobs), examples):
        results[example.identifier] = status
        if status == "passed":
            passed += 1
            print(f"PASS {example.identifier}")
        else:
            skipped += 1
            reason = status.removeprefix("skipped")
            print(f"SKIP {example.identifier}{reason}")
    print(f"verified with {compiler}: {passed} passed, {skipped} skipped")
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compiler", default="c++", help="compiler executable")
    parser.add_argument("--path", help="Markdown file, directory or part of a repository path")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--report", type=Path, help="write per-example results to a JSON file after success")
    mode.add_argument("--list", action="store_true", help="list examples without compiling")
    parser.add_argument("-j", "--jobs", type=int, default=1, help="maximum concurrent examples (default: 1)")
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs must be a positive integer")
    root = Path(__file__).resolve().parents[1]
    try:
        examples = collect_examples(root, args.path)
        if args.list:
            for example in examples:
                requirement = f"\t{example.requires}" if example.requires else ""
                print(f"{example.identifier}\t{example.standard}\t{example.source.relative_to(root)}{requirement}")
            return 0
        results = verify_examples(examples, args.compiler, args.jobs)
        if args.report:
            args.report.write_text(json.dumps(results) + "\n", encoding="utf-8")
        return 0
    except (VerificationError, OSError, UnicodeError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
