"""Require every example to pass independently on both CI compilers."""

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


def summarize(reports, all_ids):
    labels = {"gcc": "GCC", "clang": "Clang"}
    skipped = set()
    print("## 示例覆盖情况\n")
    print("| 工具链 | 通过 / 总数 | 跳过 |")
    print("| --- | ---: | ---: |")
    for key, label in labels.items():
        results = reports.get(key)
        if not isinstance(results, dict) or not results or results.keys() != all_ids:
            raise ValueError(f"{label} 示例清单不完整或与文档不一致")
        missing = {name for name, status in results.items() if status != "passed"}
        skipped.update(missing)
        print(f"| {label} | {len(results) - len(missing)} / {len(results)} | {len(missing)} |")

    if skipped:
        print("\n以下示例未在两套工具链上分别通过。\n")
        print("| 示例 | GCC | Clang |")
        print("| --- | --- | --- |")
        for name in sorted(skipped):
            cells = [status_cell(reports[key][name]) for key in labels]
            print(f"| `{name}` | " + " | ".join(cells) + " |")
    return skipped


def main():
    root = Path(__file__).resolve().parents[1]
    examples = collect_examples(root, None)
    all_ids = {example.identifier for example in examples}
    try:
        reports = {key: json.loads(value) for key, value in json.loads(os.environ["REPORTS"]).items()}
        return int(bool(summarize(reports, all_ids)))
    except (KeyError, ValueError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
