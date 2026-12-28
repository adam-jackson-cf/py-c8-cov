"""Core data models for py-c8-cov."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

CoverageStatus = Literal["measured", "unmeasured", "non_executable"]
AnalysisMode = Literal["runtime", "static_reachability", "hybrid"]
ReachabilityKind = Literal["direct", "barrel", "transitive", "same_dir", "unreached"]
FileRole = Literal["prod", "test", "non_executable", "non_production"]


def istanbul_percent(covered: int, total: int) -> float:
    """Match istanbul-lib-coverage percent() truncation semantics."""
    if total <= 0:
        return 100.0
    tmp = (1000 * 100 * covered) / total
    return math.floor(tmp / 10) / 100.0


def nullable_percent(covered: int, total: int) -> float | None:
    """Compute a coverage percentage, or None when total is 0."""
    if total <= 0:
        return None
    return istanbul_percent(covered, total)


@dataclass(frozen=True, slots=True)
class MetricSummary:
    """Istanbul-compatible coverage counter summary."""

    total: int = 0
    covered: int = 0
    skipped: int = 0
    pct: float = 100.0

    @classmethod
    def from_counts(cls, covered: int, total: int, skipped: int = 0) -> MetricSummary:
        return cls(
            total=total,
            covered=covered,
            skipped=skipped,
            pct=istanbul_percent(covered, total),
        )

    def to_dict(self) -> dict[str, int | float]:
        return {
            "total": self.total,
            "covered": self.covered,
            "skipped": self.skipped,
            "pct": self.pct,
        }


@dataclass(slots=True)
class IstanbulFileData:
    """Full Istanbul coverage-final.json per-file structure."""

    path: str
    statement_map: dict[str, dict[str, Any]] = field(default_factory=dict)
    s: dict[str, int] = field(default_factory=dict)
    fn_map: dict[str, dict[str, Any]] = field(default_factory=dict)
    f: dict[str, int] = field(default_factory=dict)
    branch_map: dict[str, dict[str, Any]] = field(default_factory=dict)
    b: dict[str, list[int]] = field(default_factory=dict)
    all: bool = False

    def get_line_coverage(self) -> dict[int, int]:
        """Compute line hit counts from statementMap & s (matching istanbul-lib-coverage)."""
        line_map: dict[int, int] = {}
        for st_id, count in self.s.items():
            if type(count) is not int or count < 0:
                continue
            loc = self.statement_map.get(st_id)
            if not isinstance(loc, dict):
                continue
            start = loc.get("start")
            if not isinstance(start, dict):
                continue
            line_no = start.get("line")
            if type(line_no) is not int or line_no <= 0:
                continue
            prev = line_map.get(line_no)
            if prev is None or prev < count:
                line_map[line_no] = count
        return line_map

    def to_istanbul_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "all": self.all,
            "statementMap": self.statement_map,
            "s": self.s,
            "fnMap": self.fn_map,
            "f": self.f,
            "branchMap": self.branch_map,
            "b": self.b,
        }


@dataclass(slots=True)
class FileCoverage:
    """Normalized per-file coverage & reachability record."""

    path: str
    status: CoverageStatus = "measured"
    lines_total: int = 0
    lines_covered: int = 0
    branches_total: int = 0
    branches_covered: int = 0
    functions_total: int = 0
    functions_covered: int = 0
    statements_total: int = 0
    statements_covered: int = 0
    coverage_pct: float | None = None
    line_hits: dict[int, int] = field(default_factory=dict)
    branch_hits: dict[tuple[int, int, int], int] = field(default_factory=dict)
    function_hits: dict[str, tuple[int, int]] = field(default_factory=dict)
    reachability: ReachabilityKind | None = None
    linked_tests: tuple[str, ...] = ()
    classification_reason: str | None = None
    istanbul_data: IstanbulFileData | None = None

    def recompute_from_maps(self) -> None:
        """Recompute summary counts from line/branch/function hit maps."""
        if self.istanbul_data is not None:
            line_map = self.istanbul_data.get_line_coverage()
            self.line_hits = line_map
            self.lines_total = len(line_map)
            self.lines_covered = sum(1 for c in line_map.values() if c > 0)
            self.statements_total = len(self.istanbul_data.s)
            self.statements_covered = sum(1 for c in self.istanbul_data.s.values() if c > 0)
            self.functions_total = len(self.istanbul_data.f)
            self.functions_covered = sum(1 for c in self.istanbul_data.f.values() if c > 0)
            b_total = 0
            b_covered = 0
            for counts in self.istanbul_data.b.values():
                b_total += len(counts)
                b_covered += sum(1 for c in counts if c > 0)
            self.branches_total = b_total
            self.branches_covered = b_covered
        else:
            if self.line_hits:
                self.lines_total = len(self.line_hits)
                self.lines_covered = sum(1 for c in self.line_hits.values() if c > 0)
            if self.statements_total == 0 and self.lines_total > 0:
                self.statements_total = self.lines_total
                self.statements_covered = self.lines_covered
            if self.function_hits:
                self.functions_total = len(self.function_hits)
                self.functions_covered = sum(
                    1 for _, hits in self.function_hits.values() if hits > 0
                )
            if self.branch_hits:
                self.branches_total = len(self.branch_hits)
                self.branches_covered = sum(1 for c in self.branch_hits.values() if c > 0)

        if self.status == "measured":
            self.coverage_pct = nullable_percent(self.lines_covered, self.lines_total)
        else:
            self.coverage_pct = None

    def lines_summary(self) -> MetricSummary:
        return MetricSummary.from_counts(self.lines_covered, self.lines_total)

    def statements_summary(self) -> MetricSummary:
        return MetricSummary.from_counts(self.statements_covered, self.statements_total)

    def functions_summary(self) -> MetricSummary:
        return MetricSummary.from_counts(self.functions_covered, self.functions_total)

    def branches_summary(self) -> MetricSummary:
        return MetricSummary.from_counts(self.branches_covered, self.branches_total)


@dataclass(frozen=True, slots=True)
class CoverageSummary:
    """Aggregate coverage summary across a CoverageReport."""

    lines: MetricSummary = field(default_factory=MetricSummary)
    statements: MetricSummary = field(default_factory=MetricSummary)
    functions: MetricSummary = field(default_factory=MetricSummary)
    branches: MetricSummary = field(default_factory=MetricSummary)
    files_total: int = 0
    files_measured: int = 0
    files_unmeasured: int = 0
    files_non_executable: int = 0
    test_files_count: int = 0
    non_production_excluded_count: int = 0
    line_coverage_pct: float | None = None

    def to_istanbul_dict(self) -> dict[str, dict[str, int | float]]:
        return {
            "lines": self.lines.to_dict(),
            "statements": self.statements.to_dict(),
            "functions": self.functions.to_dict(),
            "branches": self.branches.to_dict(),
        }


@dataclass(slots=True)
class CoverageReport:
    """Unified coverage & static reachability report."""

    files: dict[str, FileCoverage] = field(default_factory=dict)
    mode: AnalysisMode = "runtime"
    source_root: Path | None = None
    artifacts: tuple[str, ...] = ()
    test_files: tuple[str, ...] = ()
    non_production_files: tuple[str, ...] = ()
    test_harnesses: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    summary: CoverageSummary = field(default_factory=CoverageSummary)

    def recompute_summary(self) -> CoverageSummary:
        """Recompute aggregate summary across all files in the report."""
        lines_total = 0
        lines_covered = 0
        stmts_total = 0
        stmts_covered = 0
        funcs_total = 0
        funcs_covered = 0
        branches_total = 0
        branches_covered = 0

        measured = 0
        unmeasured = 0
        non_exec = 0

        for fc in self.files.values():
            if fc.status == "measured":
                measured += 1
                lines_total += fc.lines_total
                lines_covered += fc.lines_covered
                stmts_total += fc.statements_total
                stmts_covered += fc.statements_covered
                funcs_total += fc.functions_total
                funcs_covered += fc.functions_covered
                branches_total += fc.branches_total
                branches_covered += fc.branches_covered
            elif fc.status == "unmeasured":
                unmeasured += 1
            else:
                non_exec += 1

        line_cov_pct: float | None = (
            nullable_percent(lines_covered, lines_total) if measured > 0 else None
        )
        self.summary = CoverageSummary(
            lines=MetricSummary.from_counts(lines_covered, lines_total),
            statements=MetricSummary.from_counts(stmts_covered, stmts_total),
            functions=MetricSummary.from_counts(funcs_covered, funcs_total),
            branches=MetricSummary.from_counts(branches_covered, branches_total),
            files_total=len(self.files),
            files_measured=measured,
            files_unmeasured=unmeasured,
            files_non_executable=non_exec,
            test_files_count=len(self.test_files),
            non_production_excluded_count=len(self.non_production_files),
            line_coverage_pct=line_cov_pct,
        )
        return self.summary
