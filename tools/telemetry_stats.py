"""Summarize Bellis JSONL durations using nearest-rank percentiles."""

import argparse
import json
import math
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import cast


@dataclass
class Samples:
    durations: list[float] = field(default_factory=list[float])
    ok_count: int = 0

    def summarize(self) -> dict[str, float | int]:
        values = sorted(self.durations)
        count = len(values)

        def percentile(p: int) -> float:
            return values[(count * p + 99) // 100 - 1]

        return {
            "count": count,
            "ok_count": self.ok_count,
            "ok_rate": self.ok_count / count,
            "p50_ms": percentile(50),
            "p95_ms": percentile(95),
            "p99_ms": percentile(99),
            "max_ms": values[-1],
        }


@dataclass
class Report:
    spans: dict[str, dict[str, float | int]]
    cross_process_traces: int
    skipped_lines: int


def summarize(paths: Iterable[Path]) -> Report:
    files = {
        file.resolve()
        for path in paths
        for file in (path.glob("*.jsonl") if path.is_dir() else (path,))
        if not file.is_dir()
    }
    groups = defaultdict[str, Samples](Samples)
    host: set[str] = set()
    game: set[str] = set()
    skipped = 0
    for file in sorted(files):
        with file.open("rb") as stream:
            for line in stream:
                try:
                    raw: object = json.loads(line)
                    if not isinstance(raw, dict):
                        raise ValueError
                    row = cast(dict[str, object], raw)
                    span, duration, ok = row.get("span"), row.get("dur_ms"), row.get("ok")
                    if not isinstance(span, str) or not span or type(ok) is not bool:
                        raise ValueError
                    if isinstance(duration, bool) or not isinstance(duration, int | float):
                        raise ValueError
                    if not math.isfinite(duration) or duration < 0:
                        raise ValueError
                except (ValueError, OverflowError, RecursionError):
                    skipped += 1
                    continue
                group = groups[span]
                group.durations.append(duration)
                group.ok_count += int(ok)
                tid = row.get("trace_id")
                if isinstance(tid, str) and tid:
                    if span.startswith(("director.", "speech.", "tts.")) or span == "game.dispatch":
                        host.add(tid)
                    elif span.startswith(("loop.", "vlm.")) or span == "game.first_action":
                        game.add(tid)
    return Report(
        {name: group.summarize() for name, group in sorted(groups.items())},
        len(host & game),
        skipped,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", type=Path, nargs="+", help="JSONL files or directories")
    parser.add_argument("--json", action="store_true", help="print a machine-readable report")
    args = parser.parse_args(argv)
    try:
        report = summarize(args.paths)
    except OSError as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")
    if args.json:
        print(json.dumps(asdict(report), allow_nan=False))
    else:
        width = max((len(span) + 2 for span in report.spans), default=4)
        print(
            f"{'span':<{width}}  count    ok  ok_rate     p50_ms     p95_ms     p99_ms     max_ms"
        )
        for span, s in report.spans.items():
            label = ("* " if span in {"speech.first_audio", "game.first_action"} else "  ") + span
            print(
                f"{label:<{width}} {s['count']:6d} {s['ok_count']:5d} {s['ok_rate']:7.1%}"
                f" {s['p50_ms']:10.3f} {s['p95_ms']:10.3f} {s['p99_ms']:10.3f} {s['max_ms']:10.3f}"
            )
        print(
            f"Cross-process traces: {report.cross_process_traces}   "
            f"Skipped lines: {report.skipped_lines}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
