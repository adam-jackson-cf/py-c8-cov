"""py-c8-cov: Zero-dependency pure-Python port of c8 / v8-to-istanbul / Istanbul & Bun LCOV."""

from __future__ import annotations

from .analyzer import (
    analyze_repository,
    discover_coverage_artifacts,
    load_coverage_artifact,
)
from .formatters import (
    to_enaible_json,
    to_istanbul_json,
    to_istanbul_summary_json,
    to_lcov,
    to_text_summary,
)
from .istanbul import parse_istanbul_json
from .lcov import parse_lcov, parse_lcov_text
from .merge import merge_reports
from .models import (
    AnalysisMode,
    CoverageReport,
    CoverageStatus,
    CoverageSummary,
    FileCoverage,
    FileRole,
    IstanbulFileData,
    MetricSummary,
    ReachabilityKind,
    istanbul_percent,
)
from .paths import classify_ts_js_file, normalize_coverage_path
from .resolver import WorkspaceResolver, parse_jsonc, parse_pnpm_workspace_yaml
from .runner import (
    CoverageCollectionResult,
    DetectedRunner,
    RunnerName,
    collect_coverage,
    detect_test_runner,
)
from .sourcemap import SourceMapV3, decode_vlq_segment
from .v8_engine import V8ToIstanbul, parse_v8_coverage

__version__ = "0.2.0"

__all__ = [
    "AnalysisMode",
    "CoverageCollectionResult",
    "CoverageReport",
    "CoverageStatus",
    "CoverageSummary",
    "DetectedRunner",
    "FileCoverage",
    "FileRole",
    "IstanbulFileData",
    "MetricSummary",
    "ReachabilityKind",
    "RunnerName",
    "SourceMapV3",
    "V8ToIstanbul",
    "WorkspaceResolver",
    "__version__",
    "analyze_repository",
    "classify_ts_js_file",
    "collect_coverage",
    "decode_vlq_segment",
    "detect_test_runner",
    "discover_coverage_artifacts",
    "istanbul_percent",
    "load_coverage_artifact",
    "merge_reports",
    "normalize_coverage_path",
    "parse_istanbul_json",
    "parse_jsonc",
    "parse_lcov",
    "parse_lcov_text",
    "parse_pnpm_workspace_yaml",
    "parse_v8_coverage",
    "to_enaible_json",
    "to_istanbul_json",
    "to_istanbul_summary_json",
    "to_lcov",
    "to_text_summary",
]
