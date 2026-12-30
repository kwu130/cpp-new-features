"""Summarize the CI matrix and fail if any example has no successful run."""

import json
import os
import sys
from pathlib import Path

from verify_examples import collect_examples


def status_cell(status):
    if status == "passed":
        return "通过"
    prefix = "skipped (requires "
    if isinstance(status, str) and status.startswith(prefix) and status.endswith(")"):
        reason = status.removeprefix(prefix).removesuffix(")")
        return f"跳过，需 `{reason}`"
    raise ValueError(f"invalid verification status: {status!r}")


def summarize(reports, all_ids, cpp23_ids):
    labels = {"gcc": "GCC", "clang": "Clang", "gcc16": "GCC 16 (C++23)"}
    passed = {}
    print("## 示例覆盖情况\n")
    print("| 工具链 | 通过 | 跳过 |")
    print("| --- | ---: | ---: |")
    for key, label in labels.items():
        results = reports.get(key, {})
        expected = cpp23_ids if key == "gcc16" else all_ids
        if not isinstance(results, dict) or not results or results.keys() != expected:
            raise ValueError(f"{label} 示例清单不完整或与文档不一致")
        passed[key] = {name for name, status in results.items() if status == "passed"}
        print(f"| {label} | {len(passed[key])} | {len(results) - len(passed[key])} |")

    shared = all_ids - passed["gcc"] - passed["clang"]
    uncovered = shared - passed["gcc16"]
    print(f"\n默认 GCC 和 Clang 共同跳过 **{len(shared)}** 组，"
          f"补测后覆盖 **{len(all_ids) - len(uncovered)}/{len(all_ids)}** 组。")
    skipped = all_ids - (passed["gcc"] & passed["clang"])
    skipped |= cpp23_ids - passed["gcc16"]
    if skipped:
        print("\n| 示例 | GCC | Clang | GCC 16 (C++23) |")
        print("| --- | --- | --- | --- |")
        for name in sorted(skipped):
            cells = [
                status_cell(reports[key][name]) if name in reports[key] else "范围外"
                for key in labels
            ]
            print(f"| `{name}` | " + " | ".join(cells) + " |")
    if uncovered:
        print("\n**未覆盖** " + "、".join(f"`{name}`" for name in sorted(uncovered)))
    return uncovered


def main():
    root = Path(__file__).resolve().parents[1]
    examples = collect_examples(root, None)
    all_ids = {example.identifier for example in examples}
    cpp23_ids = {e.identifier for e in examples if (root / "docs/cpp23") in e.source.parents}
    try:
        reports = {key: json.loads(value) for key, value in json.loads(os.environ["REPORTS"]).items()}
        return int(bool(summarize(reports, all_ids, cpp23_ids)))
    except (KeyError, ValueError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
