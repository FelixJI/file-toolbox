"""Isolated synthetic #188 benchmark; creates a new temp directory, never uses real data."""

import argparse
import json
import re
import tracemalloc
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from file_toolbox.core.document_batch import (
    NamingRule,
    NamingRules,
    ReviewProgress,
    ReviewSession,
    RootMap,
    ScanCancelled,
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=1000)
    parser.add_argument("--cancel-after", type=int, default=250)
    parser.add_argument(
        "--characters", type=int, default=0, help="additional repeated body characters per file"
    )
    args = parser.parse_args()
    if not 1 <= args.cancel_after <= args.count or not 0 <= args.characters <= 30_000:
        parser.error("require 1 <= cancel-after <= count and 0 <= characters <= 30000")
    with TemporaryDirectory(prefix="ft188-benchmark-") as temporary:
        result = benchmark(Path(temporary), args.count, args.cancel_after, args.characters)
    print(json.dumps(result, indent=2))


def benchmark(directory: Path, count: int, cancel_after: int, characters: int) -> dict[str, object]:
    extra = "条" * characters
    for index in range(count):
        (directory / f"F{index // 2:05}_V{index % 2 + 1}.txt").write_text(
            f"Synthetic template agreement {index // 2}; deliver within {24 if index % 2 == 0 else 2} hours. {extra}",
            encoding="utf-8",
        )
    roots = RootMap({"synthetic": directory})
    rules = NamingRules((NamingRule("number", "filename", re.compile(r"^(?P<document_id>F\d+)_")),))
    stopped = False

    def progress(event: ReviewProgress) -> None:
        nonlocal stopped
        if event.phase == "extract" and event.completed == cancel_after:
            stopped = True

    session = ReviewSession()
    tracemalloc.start()
    start = perf_counter()
    try:
        session.build(roots, rules=rules, progress=progress, cancel_check=lambda: stopped)
    except ScanCancelled:
        cancel_seconds = perf_counter() - start
    else:
        raise RuntimeError("requested cancellation was not observed")
    start = perf_counter()
    report = session.build(roots, rules=rules)
    resume_seconds = perf_counter() - start
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return {
        "files": len(report.documents),
        "cancel_seconds": round(cancel_seconds, 3),
        "resume_seconds": round(resume_seconds, 3),
        "python_peak_bytes": peak,
        **asdict(report.stats),
    }


if __name__ == "__main__":
    main()
