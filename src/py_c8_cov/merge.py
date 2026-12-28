"""Multi-report coverage merging across V8, Istanbul, and LCOV sources."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from .istanbul import file_coverage_from_istanbul_data, merge_istanbul_file_data
from .models import AnalysisMode, CoverageReport, CoverageStatus, FileCoverage, nullable_percent


def merge_file_coverages(a: FileCoverage, b: FileCoverage) -> FileCoverage:
    """Merge two FileCoverage records for the same path."""
    if a.status != "measured" and b.status == "measured":
        merged = FileCoverage(
            path=b.path,
            status="measured",
            lines_total=b.lines_total,
            lines_covered=b.lines_covered,
            branches_total=b.branches_total,
            branches_covered=b.branches_covered,
            functions_total=b.functions_total,
            functions_covered=b.functions_covered,
            statements_total=b.statements_total,
            statements_covered=b.statements_covered,
            coverage_pct=b.coverage_pct,
            line_hits=dict(b.line_hits),
            branch_hits=dict(b.branch_hits),
            function_hits=dict(b.function_hits),
            reachability=b.reachability or a.reachability,
            linked_tests=tuple(sorted(set(a.linked_tests) | set(b.linked_tests))),
            classification_reason=b.classification_reason or a.classification_reason,
            istanbul_data=b.istanbul_data,
        )
        return merged

    if a.status == "measured" and b.status != "measured":
        return FileCoverage(
            path=a.path,
            status="measured",
            lines_total=a.lines_total,
            lines_covered=a.lines_covered,
            branches_total=a.branches_total,
            branches_covered=a.branches_covered,
            functions_total=a.functions_total,
            functions_covered=a.functions_covered,
            statements_total=a.statements_total,
            statements_covered=a.statements_covered,
            coverage_pct=a.coverage_pct,
            line_hits=dict(a.line_hits),
            branch_hits=dict(a.branch_hits),
            function_hits=dict(a.function_hits),
            reachability=a.reachability or b.reachability,
            linked_tests=tuple(sorted(set(a.linked_tests) | set(b.linked_tests))),
            classification_reason=a.classification_reason or b.classification_reason,
            istanbul_data=a.istanbul_data,
        )

    if a.status != "measured" and b.status != "measured":
        status: CoverageStatus = (
            "non_executable"
            if "non_executable" in (a.status, b.status)
            else "unmeasured"
        )
        return FileCoverage(
            path=a.path,
            status=status,
            coverage_pct=None,
            reachability=a.reachability or b.reachability,
            linked_tests=tuple(sorted(set(a.linked_tests) | set(b.linked_tests))),
            classification_reason=a.classification_reason or b.classification_reason,
        )

    # Both measured: if both carry full Istanbul data, use exact Istanbul merge
    if a.istanbul_data is not None and b.istanbul_data is not None:
        merged_ist = merge_istanbul_file_data(a.istanbul_data, b.istanbul_data)
        fc = file_coverage_from_istanbul_data(merged_ist)
        fc.reachability = a.reachability or b.reachability
        fc.linked_tests = tuple(sorted(set(a.linked_tests) | set(b.linked_tests)))
        fc.classification_reason = a.classification_reason or b.classification_reason
        return fc

    # Otherwise merge hit maps cleanly (e.g., LCOV + LCOV or LCOV + Istanbul)
    line_hits = dict(a.line_hits)
    for ln, hits in b.line_hits.items():
        line_hits[ln] = line_hits.get(ln, 0) + hits

    branch_hits = dict(a.branch_hits)
    for bkey, hits in b.branch_hits.items():
        branch_hits[bkey] = branch_hits.get(bkey, 0) + hits

    fn_hits = dict(a.function_hits)
    for name, (ln, hits) in b.function_hits.items():
        prev = fn_hits.get(name)
        if prev is None:
            fn_hits[name] = (ln, hits)
        else:
            fn_hits[name] = (prev[0] or ln, prev[1] + hits)

    if line_hits:
        lines_total = len(line_hits)
        lines_covered = sum(1 for c in line_hits.values() if c > 0)
        stmts_total = lines_total
        stmts_covered = lines_covered
    else:
        lines_total = max(a.lines_total, b.lines_total)
        lines_covered = min(lines_total, max(a.lines_covered, b.lines_covered))
        stmts_total = max(a.statements_total, b.statements_total)
        stmts_covered = min(stmts_total, max(a.statements_covered, b.statements_covered))

    if fn_hits:
        fns_total = len(fn_hits)
        fns_covered = sum(1 for _, c in fn_hits.values() if c > 0)
    else:
        fns_total = max(a.functions_total, b.functions_total)
        fns_covered = min(fns_total, max(a.functions_covered, b.functions_covered))

    if branch_hits:
        br_total = len(branch_hits)
        br_covered = sum(1 for c in branch_hits.values() if c > 0)
    else:
        br_total = max(a.branches_total, b.branches_total)
        br_covered = min(br_total, max(a.branches_covered, b.branches_covered))

    return FileCoverage(
        path=a.path,
        status="measured",
        lines_total=lines_total,
        lines_covered=lines_covered,
        statements_total=stmts_total,
        statements_covered=stmts_covered,
        functions_total=fns_total,
        functions_covered=fns_covered,
        branches_total=br_total,
        branches_covered=br_covered,
        coverage_pct=nullable_percent(lines_covered, lines_total),
        line_hits=line_hits,
        branch_hits=branch_hits,
        function_hits=fn_hits,
        reachability=a.reachability or b.reachability,
        linked_tests=tuple(sorted(set(a.linked_tests) | set(b.linked_tests))),
        classification_reason=a.classification_reason or b.classification_reason,
    )


def merge_reports(reports: Sequence[CoverageReport]) -> CoverageReport:
    """Merge multiple CoverageReports into a single deduplicated CoverageReport."""
    if not reports:
        empty = CoverageReport(mode="runtime")
        empty.recompute_summary()
        return empty

    merged_files: dict[str, FileCoverage] = {}
    artifacts: list[str] = []
    test_files: set[str] = set()
    non_prod: set[str] = set()
    harnesses: set[str] = set()
    warnings: list[str] = []
    source_root: Path | None = None
    modes: set[AnalysisMode] = set()

    for rep in reports:
        modes.add(rep.mode)
        if source_root is None and rep.source_root is not None:
            source_root = rep.source_root
        for art in rep.artifacts:
            if art not in artifacts:
                artifacts.append(art)
        test_files.update(rep.test_files)
        non_prod.update(rep.non_production_files)
        harnesses.update(rep.test_harnesses)
        for w in rep.warnings:
            if w not in warnings:
                warnings.append(w)

        for path, fc in rep.files.items():
            existing = merged_files.get(path)
            if existing is None:
                merged_files[path] = FileCoverage(
                    path=fc.path,
                    status=fc.status,
                    lines_total=fc.lines_total,
                    lines_covered=fc.lines_covered,
                    branches_total=fc.branches_total,
                    branches_covered=fc.branches_covered,
                    functions_total=fc.functions_total,
                    functions_covered=fc.functions_covered,
                    statements_total=fc.statements_total,
                    statements_covered=fc.statements_covered,
                    coverage_pct=fc.coverage_pct,
                    line_hits=dict(fc.line_hits),
                    branch_hits=dict(fc.branch_hits),
                    function_hits=dict(fc.function_hits),
                    reachability=fc.reachability,
                    linked_tests=fc.linked_tests,
                    classification_reason=fc.classification_reason,
                    istanbul_data=fc.istanbul_data,
                )
            else:
                merged_files[path] = merge_file_coverages(existing, fc)

    mode: AnalysisMode
    if "hybrid" in modes or ("runtime" in modes and "static_reachability" in modes):
        mode = "hybrid"
    elif "runtime" in modes:
        mode = "runtime"
    else:
        mode = "static_reachability"

    result = CoverageReport(
        files=dict(sorted(merged_files.items())),
        mode=mode,
        source_root=source_root,
        artifacts=tuple(artifacts),
        test_files=tuple(sorted(test_files)),
        non_production_files=tuple(sorted(non_prod)),
        test_harnesses=tuple(sorted(harnesses)),
        warnings=tuple(warnings),
    )
    result.recompute_summary()
    return result
