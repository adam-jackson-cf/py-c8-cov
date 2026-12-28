"""Repository coverage discovery, static reachability, and hybrid analysis."""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from pathlib import Path

from .istanbul import parse_istanbul_json
from .lcov import parse_lcov
from .merge import merge_reports
from .models import AnalysisMode, CoverageReport, FileCoverage
from .paths import (
    SKIP_WALK_DIRS,
    classify_ts_js_file,
    detect_test_harnesses,
    is_ts_js_file,
    normalize_coverage_path,
)
from .resolver import (
    WorkspaceResolver,
    compute_static_reachability,
    extract_import_and_reexport_specifiers,
)
from .runner import collect_coverage
from .v8_engine import parse_v8_coverage

_ARTIFACT_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        ".pnpm",
        ".yarn",
        ".venv",
        "venv",
        "__pycache__",
        ".repo-test-suite",
        "target",
        "vendor",
    }
)


def _is_v8_coverage_json(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            head = fh.read(512).decode("utf-8-sig", errors="ignore")
        if '"result"' not in head:
            return False
        data = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
        return isinstance(data, dict) and isinstance(data.get("result"), list)
    except (OSError, ValueError):
        return False


def _is_istanbul_json(path: Path) -> bool:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
        if not isinstance(data, dict) or not data:
            return False
        for key, val in data.items():
            if not isinstance(val, dict):
                continue
            if isinstance(val.get("statementMap"), dict) and isinstance(val.get("s"), dict):
                return True
            if key == "total" and isinstance(val.get("lines"), dict):
                return True
            if isinstance(val.get("lines"), dict) and "total" in val["lines"]:
                return True
        return False
    except (OSError, ValueError):
        return False


def load_coverage_artifact(
    path: Path | str,
    *,
    source_root: Path | None = None,
) -> CoverageReport:
    """Auto-detect and parse a V8 coverage dir/file, Istanbul JSON, or LCOV artifact."""
    target = Path(path)
    if not target.exists():
        raise FileNotFoundError(f"Coverage artifact does not exist: {target}")

    if target.is_dir():
        return parse_v8_coverage(target, source_root=source_root)

    name_lower = target.name.lower()
    if name_lower.endswith(".info") or "lcov" in name_lower:
        return parse_lcov(target, source_root=source_root)

    if name_lower.endswith(".json"):
        if _is_v8_coverage_json(target):
            return parse_v8_coverage(target, source_root=source_root)
        if _is_istanbul_json(target):
            return parse_istanbul_json(target, source_root=source_root)
        raise ValueError(f"Unrecognized JSON coverage format: {target}")

    # Sniff LCOV text fallback
    head = target.read_text(encoding="utf-8-sig", errors="replace")[:512]
    if "SF:" in head or "TN:" in head:
        return parse_lcov(target, source_root=source_root)

    raise ValueError(f"Unsupported coverage artifact format: {target}")


def discover_coverage_artifacts(repo_root: Path) -> list[Path]:
    """Recursively discover LCOV, Istanbul JSON, and V8 coverage artifacts in a repository."""
    root = repo_root.resolve()
    lcov_files: list[Path] = []
    istanbul_final: list[Path] = []
    istanbul_summary: list[Path] = []
    v8_dirs: list[Path] = []

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in _ARTIFACT_SKIP_DIRS
            and not os.path.islink(os.path.join(dirpath, d))
        )
        cur = Path(dirpath)
        cur_name_lower = cur.name.lower()

        v8_candidates: list[Path] = []
        for fname in sorted(filenames):
            full = cur / fname
            if full.is_symlink():
                continue
            try:
                if not full.resolve().is_relative_to(root):
                    continue
            except OSError:
                continue
            low = fname.lower()
            if low == "lcov.info" or low.endswith(".lcov") or low.endswith(".lcov.info"):
                lcov_files.append(full)
            elif low == "coverage-final.json":
                istanbul_final.append(full)
            elif low == "coverage-summary.json":
                istanbul_summary.append(full)
            elif low.startswith("coverage-") and low.endswith(".json") and (
                "tmp" in cur_name_lower or "v8" in cur_name_lower or "coverage" in cur_name_lower
            ):
                v8_candidates.append(full)

        if v8_candidates and any(_is_v8_coverage_json(c) for c in v8_candidates):
            v8_dirs.append(cur)

    # Avoid double-counting siblings in the exact same coverage directory:
    # prefer coverage-final.json > lcov.info > coverage-summary.json per directory,
    # while keeping all distinct package/subproject directories!
    chosen: list[Path] = []
    chosen_dirs: set[Path] = set()

    for p in istanbul_final:
        chosen.append(p)
        chosen_dirs.add(p.parent)
    for p in lcov_files:
        if p.parent not in chosen_dirs:
            chosen.append(p)
            chosen_dirs.add(p.parent)
    for p in istanbul_summary:
        if p.parent not in chosen_dirs:
            chosen.append(p)
            chosen_dirs.add(p.parent)
    for d in v8_dirs:
        if d.parent not in chosen_dirs and d not in chosen_dirs:
            chosen.append(d)
            chosen_dirs.add(d)

    return sorted(chosen)


def _read_source_str(
    path_str: str,
    *,
    max_bytes: int | None = None,
) -> tuple[str, bool]:
    """Read a source file completely (or up to max_bytes), returning (text, was_truncated)."""
    try:
        with open(path_str, "rb") as fh:
            if max_bytes is None:
                raw = fh.read()
                truncated = False
            else:
                raw = fh.read(max_bytes + 1)
                truncated = len(raw) > max_bytes
                if truncated:
                    raw = raw[:max_bytes]
        if raw.startswith(b"\xef\xbb\xbf"):
            raw = raw[3:]
        return (raw.decode("utf-8", errors="replace"), truncated)
    except OSError:
        return ("", False)


def analyze_repository(
    repo_root: Path | str,
    *,
    artifacts: Sequence[Path | str] | None = None,
    discover_artifacts: bool = True,
    run_tests: bool = False,
    timeout_seconds: float = 300.0,
    test_runner: str | None = None,
    max_source_bytes: int | None = None,
) -> CoverageReport:
    """Analyze a TS/JS repository combining runtime coverage artifacts (if any) and static reachability.

    Strict epistemic guarantees:
    - Never fabricates percentage scores from static links.
    - Never executes tests unless ``run_tests=True`` is explicitly requested.
    - When ``run_tests=True`` and no fresh runtime artifact exists, invokes the auto-detected
      JS/TS runner into a temporary directory and fails closed with structured warnings on
      missing runner, timeout, or failure (leaving ``coverage_pct=None``).
    - Executable prod files without runtime coverage receive `status="unmeasured"`, `coverage_pct=None`.
    - Non-executable files (.d.ts, pure interfaces/types, pure barrels) receive `status="non_executable"`, `coverage_pct=None`.
    - Tests (unit, integration, E2E, Playwright, type tests) and non-production files (www/, docs,
      integration/*/src fixtures, benchmarks, tooling) are excluded from the executable prod denominator.
    """
    root = Path(repo_root).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Repository root does not exist: {root}")

    # 1. Fast walk of all TS/JS files in the repository
    all_ts_js_files: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_WALK_DIRS)
        rel_dir = os.path.relpath(dirpath, root).replace("\\", "/")
        prefix = "" if rel_dir == "." else f"{rel_dir}/"
        for fname in filenames:
            if is_ts_js_file(fname):
                all_ts_js_files.add(f"{prefix}{fname}")

    # 2. Classify files and extract import/re-export specifiers
    prod_files: set[str] = set()
    test_files: set[str] = set()
    non_exec_files: dict[str, str] = {}
    barrel_files: set[str] = set()
    non_prod_files: set[str] = set()
    harnesses: set[str] = set()

    raw_imports: dict[str, list[str]] = {}
    raw_reexports: dict[str, list[str]] = {}
    warnings: list[str] = []

    root_str = str(root)
    for rel_path in sorted(all_ts_js_files):
        # Fast path: classify path-only non-prod / declaration files before reading disk
        role_hint, reason_hint = classify_ts_js_file(rel_path, source=None)
        if role_hint == "non_production":
            non_prod_files.add(rel_path)
            continue
        if role_hint == "non_executable" and reason_hint == "type_declaration":
            non_exec_files[rel_path] = "type_declaration"
            continue

        source, was_truncated = _read_source_str(
            os.path.join(root_str, rel_path), max_bytes=max_source_bytes
        )
        if was_truncated and max_source_bytes is not None:
            warnings.append(
                f"source_read_truncated: {rel_path} exceeded max_source_bytes ({max_source_bytes} bytes)"
            )

        imps, reexps = extract_import_and_reexport_specifiers(source)
        imp_set = set(imps)

        if role_hint == "test":
            test_files.add(rel_path)
            for h in detect_test_harnesses(rel_path, source, imported_specifiers=imp_set):
                harnesses.add(h)
            if imps:
                raw_imports[rel_path] = imps
            if reexps:
                raw_reexports[rel_path] = reexps
            continue

        role, reason = classify_ts_js_file(
            rel_path, source=source, imported_specifiers=imp_set
        )

        if role == "non_production":
            non_prod_files.add(rel_path)
            continue
        if role == "non_executable":
            non_exec_files[rel_path] = reason or "non_executable"
            if reason == "barrel_reexport":
                barrel_files.add(rel_path)
                if imps:
                    raw_imports[rel_path] = imps
                if reexps:
                    raw_reexports[rel_path] = reexps
            continue
        if role == "test":
            test_files.add(rel_path)
            for h in detect_test_harnesses(rel_path, source, imported_specifiers=imp_set):
                harnesses.add(h)
            if imps:
                raw_imports[rel_path] = imps
            if reexps:
                raw_reexports[rel_path] = reexps
            continue

        prod_files.add(rel_path)
        if imps:
            raw_imports[rel_path] = imps
        if reexps:
            raw_reexports[rel_path] = reexps

    # 3. Resolve workspace / tsconfig / package.json exports / barrel edges (zero caps)
    resolver = WorkspaceResolver(root, all_ts_js_files)
    warnings.extend(resolver.warnings)
    resolved_imports: dict[str, list[str]] = {}
    resolved_reexports: dict[str, list[str]] = {}

    for src_path, specs in raw_imports.items():
        targets: list[str] = []
        seen: set[str] = set()
        for spec in specs:
            hit = resolver.resolve(src_path, spec)
            if hit is not None and hit not in seen:
                seen.add(hit)
                targets.append(hit)
        if targets:
            resolved_imports[src_path] = targets

    for src_path, specs in raw_reexports.items():
        targets = []
        seen = set()
        for spec in specs:
            hit = resolver.resolve(src_path, spec)
            if hit is not None and hit not in seen:
                seen.add(hit)
                targets.append(hit)
        if targets:
            resolved_reexports[src_path] = targets

    reachability_map = compute_static_reachability(
        prod_files=prod_files,
        barrel_files=barrel_files,
        test_files=test_files,
        file_imports=resolved_imports,
        file_reexports=resolved_reexports,
    )

    # 4. Load and merge runtime artifacts if provided or discovered (or opt-in run_tests)
    artifact_paths: list[Path] = []
    if artifacts is not None:
        artifact_paths = [Path(a) for a in artifacts]
    elif discover_artifacts:
        artifact_paths = discover_coverage_artifacts(root)

    runtime_reports: list[CoverageReport] = []
    loaded_artifact_labels: list[str] = []
    for art_path in artifact_paths:
        try:
            rep = load_coverage_artifact(art_path, source_root=root)
        except (OSError, ValueError):
            continue
        warnings.extend(rep.warnings)
        if rep.files:
            runtime_reports.append(rep)
            loaded_artifact_labels.append(str(art_path))

    if not runtime_reports and artifacts is None and run_tests:
        collection = collect_coverage(
            root,
            runner=test_runner,
            timeout_seconds=timeout_seconds,
        )
        warnings.extend(collection.warnings)
        if collection.report is not None and collection.report.files:
            runtime_reports.append(collection.report)
            loaded_artifact_labels.extend(collection.report.artifacts)

    merged_runtime: CoverageReport | None = (
        merge_reports(runtime_reports) if runtime_reports else None
    )

    # 5. Assemble final report with strict epistemic separation
    final_files: dict[str, FileCoverage] = {}
    known_rel_paths = all_ts_js_files

    runtime_by_rel: dict[str, FileCoverage] = {}
    if merged_runtime is not None:
        for raw_p, r_fc in merged_runtime.files.items():
            norm_p = normalize_coverage_path(
                raw_p, source_root=root, known_rel_paths=known_rel_paths
            )
            r_fc.path = norm_p
            runtime_by_rel[norm_p] = r_fc

    # Executable production files
    for rel_path in sorted(prod_files):
        reach_kind, linked = reachability_map.get(rel_path, ("unreached", ()))
        matched_fc = runtime_by_rel.get(rel_path)
        if matched_fc is not None and matched_fc.status == "measured":
            matched_fc.reachability = reach_kind
            matched_fc.linked_tests = linked
            final_files[rel_path] = matched_fc
        else:
            final_files[rel_path] = FileCoverage(
                path=rel_path,
                status="unmeasured",
                coverage_pct=None,
                reachability=reach_kind,
                linked_tests=linked,
                classification_reason="no_runtime_coverage",
            )

    # Non-executable files (.d.ts, pure interface/type-only, pure barrels)
    for rel_path, reason in sorted(non_exec_files.items()):
        final_files[rel_path] = FileCoverage(
            path=rel_path,
            status="non_executable",
            coverage_pct=None,
            classification_reason=reason,
        )

    # Include any measured runtime TS/JS files that didn't appear in prod_files/test/non_prod
    # (for instance, files generated during test runs outside skipped dirs or non-prod measured files if runtime-only)
    for rel_path, r_fc in sorted(runtime_by_rel.items()):
        if (
            rel_path not in final_files
            and rel_path not in test_files
            and rel_path not in non_prod_files
            and rel_path not in non_exec_files
        ):
            final_files[rel_path] = r_fc

    mode: AnalysisMode
    if merged_runtime is not None and merged_runtime.files:
        mode = "hybrid" if (prod_files or test_files) else "runtime"
    else:
        mode = "static_reachability"

    report = CoverageReport(
        files=dict(sorted(final_files.items())),
        mode=mode,
        source_root=root,
        artifacts=tuple(loaded_artifact_labels),
        test_files=tuple(sorted(test_files)),
        non_production_files=tuple(sorted(non_prod_files)),
        test_harnesses=tuple(sorted(harnesses)),
        warnings=tuple(warnings),
    )
    report.recompute_summary()
    return report
