# Changelog

All notable changes to `py-c8-cov` will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.2.1] - 2026-12-28

### Fixed
- **Eliminate silent source read truncation (`analyzer.py`):** Removed the arbitrary 256 KiB read cap in `analyze_repository` (reading full TS/JS files by default) and added an optional `max_source_bytes: int | None = None` parameter that emits explicit `source_read_truncated` warnings whenever a file exceeds the configured cap.
- **Surface structured warnings for config size and inheritance depth limits (`resolver.py`, `analyzer.py`):** Recorded `config_file_too_large` and `tsconfig_depth_limit` warnings on `WorkspaceResolver.warnings` and propagated them into `CoverageReport.warnings`.
- **Reliable V8 coverage directory discovery (`analyzer.py`):** Probed all `coverage-*.json` candidates in `discover_coverage_artifacts` rather than stopping after the first 2 files, and removed the 5,000-file early-stop cap in `runner._has_js_ts_test_files`.
- **Emit warnings on synthetic V8 source caps (`v8_engine.py`):** Recorded `v8_synthetic_source_skipped` warnings in `parse_v8_coverage` whenever `_MAX_SYNTHETIC_LINE_LEN`, `_MAX_SYNTHETIC_LINES`, or `_MAX_SYNTHETIC_SOURCE_CHARS` is triggered.

### Added
- **Content-based test-runner import classification (`paths.py`):** `classify_ts_js_file` now detects non-type imports of `vitest`, `@jest/globals`, `@playwright/test`, `node:test`, and `bun:test` so test files in unconventional directories (e.g., `qa/checks/verify.ts`) are classified as `("test", "test_runner_import")`.

## [0.2.0] - 2026-12-28

### Added
- **Opt-in runtime coverage runner (`runner.py`, `analyzer.py`, `cli.py`):** Added `collect_coverage(repo_root, *, runner=None, timeout_seconds=300.0)`, `detect_test_runner(repo_root)`, `analyze_repository(..., run_tests=False, timeout_seconds=300.0, test_runner=None)`, and CLI flags `--run-tests`, `--timeout`, `--runner` on `py-c8-cov analyze`.
- **Auto-detection & temp-dir isolation:** Default `run_tests` remains strictly `False`. When opted in and no runtime coverage artifact exists, auto-detects Vitest, Jest, Bun, `c8`, or `node --test` (with `NODE_V8_COVERAGE`) from `package.json`/configs, writes coverage artifacts exclusively into an ephemeral temporary directory (zero target repo pollution), and fails closed with structured `warnings` on missing runner, timeout, non-zero exit, or missing output without ever fabricating static percentages (`coverage_pct=None`).
- **Structured `warnings` field:** Added `warnings: tuple[str, ...]` to `CoverageReport` (merged across `merge_reports` and emitted in `to_enaible_json` and `to_text_summary`).

## [0.1.5] - 2026-12-28

### Fixed
- **Prevent relative path escape in `WorkspaceResolver._probe_file` (`resolver.py`):** Replaced `.lstrip("./")` with `removeprefix("./")` + `posixpath.normpath` containment so escaping relative imports (such as `../outside/foo` from root or `../../foo` from `src/a.ts`) are rejected instead of being stripped into root-relative lookups.
- **Support `jsconfig.json` & solution-style `tsconfig.json` `references` (`resolver.py`):** Indexed `jsconfig.json` in both auto-discovery and `allowed_config_files` allowlist modes, and followed in-repo `"references": [{"path": ...}]` configs in `_load_tsconfig_recursive` to resolve `paths` and `baseUrl` aliases cleanly.
- **Hybrid prod + re-export transitive expansion (`resolver.py`):** Expanded `export ... from` re-exports through hybrid modules (files containing both runtime exports and re-exports) on transitive hops in `compute_static_reachability`.

## [0.1.4] - 2026-12-28

### Added
- **Caller-vetted manifest allowlist in `WorkspaceResolver` (`resolver.py`):** Added optional `allowed_config_files: Iterable[str] | None = None` and `load_disk_manifests: bool = True` keyword arguments so consumers with centralized gitignore/exclusion walkers (such as `enaible-analyzers`) can restrict manifest/tsconfig loading strictly to vetted in-repo paths or resolve purely from `all_files` without disk reads.

### Fixed
- **Strict `WorkspaceResolver` containment & bounded reads (`resolver.py`):** Enforced non-symlink + `resolve(strict=True).is_relative_to(repo_root)` containment and 2 MiB bounded reads BEFORE reading any file in `_load_tsconfig_recursive` (blocking `"extends": "../outside_tsconfig.json"` and symlink escapes), `_index_workspace` (rejecting `..`/symlink/excluded workspace globs), and `_register_package_dir`.

## [0.1.3] - 2026-12-28

### Fixed
- **`merge_script_covs` empty/degenerate range handling (`v8_merge.py`):** Filter out degenerate spans (`end_offset <= start_offset`) and drop functions whose ranges become empty before keying and sorting in `merge_script_covs`, and guard `_func_sort_key` against empty `ranges` for direct programmatic callers.

## [0.1.2] - 2026-12-28

### Fixed
- **V8 range-merge recursion guard (`v8_merge.py`):** Reject zero-length and inverted V8 ranges (`endOffset <= startOffset`) in `parse_raw_v8_process_cov` and `RangeTree`, and guard `_merge_range_tree_children` against non-shrinking intervals so duplicate URL entries with degenerate ranges can never trigger `RecursionError`.
- **SourceMapV3 indexed OOM & depth bounds (`sourcemap.py`):** Cap `offset.line` / `target_line` (`MAX_SOURCEMAP_LINE = 2_000_000`) and nested `sections` depth (`MAX_SOURCEMAP_SECTION_DEPTH = 16`), raising `ValueError` instead of OOM or `RecursionError`.
- **Istanbul duplicate-file merge hardening (`istanbul.py`):** Guard malformed `statementMap`/`fnMap`/`branchMap` entries during `merge_istanbul_file_data` so missing `loc`/`decl` fields never raise `KeyError`/`TypeError`.
- **V8 directory symlink safety (`v8_engine.py`):** Skip symlinked `.json` files and enforce directory/root containment when reading a `NODE_V8_COVERAGE` directory.

## [0.1.1] - 2026-12-28

### Fixed
- **Istanbul JSON hardening (`istanbul.py`, `models.py`):** Decode with `utf-8-sig`, reject non-dict `f`/`b`/`statementMap`/`fnMap`/`branchMap`/`loc` values without raising `AttributeError`, reject `bool` for line numbers and hit counts (`type(x) is int`), require `line_no > 0`, handle `Infinity`/`NaN` safely without `OverflowError`, and skip `null` entries in `s`/`f`/`b`.
- **V8 coverage & Source Map v3 containment and DoS hardening (`v8_engine.py`, `sourcemap.py`, `v8_merge.py`):** Enforce strict `source_root` containment (`resolved.is_relative_to(root_resolved)`) before reading `sc.url`, external `sourceMappingURL` `.map` files, or sourcemap `sources[]` from disk (blocking path traversal and symlink escapes); cap synthetic `lineLengths` allocations in `source-map-cache` to prevent OOM DoS; guard non-dict `"sections"` entries and non-finite `Infinity` offsets/counts; raise `ValueError` on single corrupt or non-V8 JSON files instead of returning an empty report.
- **LCOV BOM & negative hit safety (`lcov.py`):** Decode LCOV files with `utf-8-sig` (and strip leading BOM in `parse_lcov_text`), and clamp negative hit counts (`DA:`, `FNDA:`, `BRDA:`, summary counters) to `>= 0` so negative values cannot cancel covered hits.
- **Path normalization & discovery containment (`paths.py`, `analyzer.py`):** Collapse and reject `..` traversal and symlink escapes before probing against `source_root` in `normalize_coverage_path`, and skip symlinked files and directories in `discover_coverage_artifacts`.

## [0.1.0] - 2026-12-27

### Added
- Zero-dependency Python 3.12+ port of `c8` / `v8-to-istanbul` raw V8 coverage conversion (`parse_v8_coverage`), including V8 nested range-tree merging across multi-process `NODE_V8_COVERAGE` dumps.
- Pure-Python Source Map v3 VLQ decoder supporting inline `data:application/json` maps, external `.map` files, and Node `source-map-cache` payloads.
- Full directive support for `/* c8 ignore next|start|stop */`, `/* v8 ignore ... */`, `/* node:coverage ... */`, and `/* istanbul ignore next|if|else|file */`.
- Parsers and mergers for Istanbul JSON (`coverage-final.json` and `coverage-summary.json`) and LCOV (Bun, Vitest, Jest, c8) with CI/Docker absolute-path remapping and recursive monorepo artifact discovery.
- TypeScript/JavaScript module resolver supporting JSONC `tsconfig.json` (`extends`, `baseUrl`, `paths`), `package.json` (`exports`, `imports`, `workspaces`), `pnpm-workspace.yaml`, directory `index.*` resolution, and transitive barrel re-export traversal with zero edge truncation.
- Non-executable and non-production TS/JS file classifier separating `.d.ts`, pure interface/type-only modules, pure barrels, E2E/integration/Playwright/type-test suites, docs sites, fixtures, and benchmarks from executable production denominators.
- Strict epistemic separation: `status` in `{"measured", "unmeasured", "non_executable"}` and `coverage_pct: None` whenever runtime coverage is absent.
- Zero-dependency CLI (`py-c8-cov` and `python -m py_c8_cov`) with `report`, `merge`, and `analyze` subcommands and `--json`, `--enaible-json`, `--istanbul-summary`, `--lcov`, and `--text-summary` outputs.
- Live differential parity harness verified against `c8` (Node V8), `bun test --coverage`, and an 8-repository TypeScript/JavaScript corpus.
