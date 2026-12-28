"""Zero-dependency CLI for py-c8-cov."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from .analyzer import analyze_repository, load_coverage_artifact
from .formatters import (
    PACKAGE_VERSION,
    to_enaible_json,
    to_istanbul_json,
    to_istanbul_summary_json,
    to_lcov,
    to_text_summary,
)
from .merge import merge_reports
from .models import CoverageReport


def _add_format_flags(parser: argparse.ArgumentParser) -> None:
    fmt = parser.add_mutually_exclusive_group()
    fmt.add_argument(
        "--json",
        dest="output_format",
        action="store_const",
        const="enaible-json",
        help="Emit normalized py-c8-cov / Enaible JSON output",
    )
    fmt.add_argument(
        "--enaible-json",
        dest="output_format",
        action="store_const",
        const="enaible-json",
        help="Emit normalized Enaible JSON output",
    )
    fmt.add_argument(
        "--istanbul-summary",
        dest="output_format",
        action="store_const",
        const="istanbul-summary",
        help="Emit Istanbul coverage-summary.json output",
    )
    fmt.add_argument(
        "--istanbul-final",
        dest="output_format",
        action="store_const",
        const="istanbul-final",
        help="Emit Istanbul coverage-final.json output",
    )
    fmt.add_argument(
        "--lcov",
        dest="output_format",
        action="store_const",
        const="lcov",
        help="Emit LCOV output",
    )
    fmt.add_argument(
        "--text-summary",
        dest="output_format",
        action="store_const",
        const="text-summary",
        help="Emit human-readable text summary (default)",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Write output to a file instead of stdout",
    )


def _render_report(report: CoverageReport, fmt: str) -> str:
    if fmt == "enaible-json":
        return json.dumps(to_enaible_json(report), indent=2) + "\n"
    if fmt == "istanbul-summary":
        return json.dumps(to_istanbul_summary_json(report), indent=2) + "\n"
    if fmt == "istanbul-final":
        return json.dumps(to_istanbul_json(report), indent=2) + "\n"
    if fmt == "lcov":
        return to_lcov(report)
    return to_text_summary(report)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="py-c8-cov",
        description="Zero-dependency pure-Python port of c8, v8-to-istanbul, Istanbul, Bun LCOV, and TS/JS reachability.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"py-c8-cov {PACKAGE_VERSION}",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    p_report = sub.add_parser(
        "report",
        help="Parse a V8 coverage dir/file, Istanbul JSON, or LCOV artifact and render a report",
    )
    p_report.add_argument("target", type=Path, help="Path to coverage file or V8 directory")
    p_report.add_argument(
        "--source-root",
        type=Path,
        default=None,
        help="Repository root for normalizing coverage file paths",
    )
    _add_format_flags(p_report)

    p_merge = sub.add_parser(
        "merge",
        help="Merge multiple V8, Istanbul JSON, or LCOV coverage artifacts",
    )
    p_merge.add_argument(
        "targets",
        nargs="+",
        type=Path,
        help="Paths to coverage files or V8 coverage directories",
    )
    p_merge.add_argument(
        "--source-root",
        type=Path,
        default=None,
        help="Repository root for normalizing coverage file paths",
    )
    _add_format_flags(p_merge)

    p_analyze = sub.add_parser(
        "analyze",
        help="Analyze a TypeScript/JavaScript repository (runtime artifacts + workspace/barrel reachability)",
    )
    p_analyze.add_argument("repo_root", type=Path, help="Repository root directory")
    p_analyze.add_argument(
        "--artifact",
        action="append",
        dest="artifacts",
        type=Path,
        default=None,
        help="Explicit coverage artifact path (may be repeated; disables auto-discovery unless omitted)",
    )
    p_analyze.add_argument(
        "--no-discover",
        action="store_true",
        help="Disable automatic runtime coverage artifact discovery",
    )
    p_analyze.add_argument(
        "--run-tests",
        action="store_true",
        help="Opt-in: execute auto-detected JS/TS test runner with coverage into a temp dir when no runtime artifact exists",
    )
    p_analyze.add_argument(
        "--timeout",
        type=float,
        default=300.0,
        help="Timeout in seconds for --run-tests execution (default: 300)",
    )
    p_analyze.add_argument(
        "--runner",
        choices=["auto", "vitest", "jest", "bun", "c8", "node"],
        default=None,
        help="Explicit test runner override for --run-tests",
    )
    _add_format_flags(p_analyze)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    fmt: str = args.output_format or "text-summary"

    try:
        if args.command == "report":
            report = load_coverage_artifact(args.target, source_root=args.source_root)
        elif args.command == "merge":
            loaded = [
                load_coverage_artifact(t, source_root=args.source_root)
                for t in args.targets
            ]
            report = merge_reports(loaded)
        elif args.command == "analyze":
            report = analyze_repository(
                args.repo_root,
                artifacts=args.artifacts,
                discover_artifacts=not args.no_discover,
                run_tests=bool(args.run_tests),
                timeout_seconds=float(args.timeout),
                test_runner=args.runner,
            )
        else:
            parser.error(f"Unknown command: {args.command}")
    except (FileNotFoundError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    rendered = _render_report(report, fmt)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
