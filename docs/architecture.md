# Architecture & Integration Guide

## Module Overview

- `py_c8_cov.models`: Strongly typed dataclasses (`CoverageReport`, `FileCoverage`, `CoverageSummary`, `MetricSummary`, `IstanbulFileData`) and Istanbul-compatible `istanbul_percent()`.
- `py_c8_cov.sourcemap`: Pure-Python Source Map v3 VLQ decoder (`decode_vlq_segment`, `SourceMapV3`) supporting `original_position_for`, `generated_position_for`, inline base64/URL-encoded data URLs, external `.map` files, and indexed `sections` maps.
- `py_c8_cov.v8_merge`: Delta-encoded `RangeTree` and multi-process V8 coverage merger (`merge_process_covs`, `merge_script_covs`, `merge_function_covs`).
- `py_c8_cov.v8_engine`: `CovSource` and `V8ToIstanbul` converter honoring `c8`, `v8`, `node:coverage`, and `istanbul` ignore directives and emitting exact Istanbul statement/branch/function/line coverage.
- `py_c8_cov.istanbul` & `py_c8_cov.lcov`: Parsers and mergers for `coverage-final.json`, `coverage-summary.json`, and LCOV (Bun, Vitest, Jest, c8).
- `py_c8_cov.paths`: CI/Docker path normalization (`normalize_coverage_path`) and anchored TS/JS file classification (`classify_ts_js_file`).
- `py_c8_cov.resolver`: JSONC `tsconfig.json` (`extends`, `baseUrl`, `paths`), `package.json` (`exports`, `imports`, `workspaces`), `pnpm-workspace.yaml`, directory `index.*` resolution, and transitive barrel reachability with zero edge caps.
- `py_c8_cov.analyzer`: Recursive monorepo artifact discovery (`discover_coverage_artifacts`) and hybrid repository analysis (`analyze_repository`).
- `py_c8_cov.formatters` & `py_c8_cov.cli`: Formatters (`to_istanbul_summary_json`, `to_istanbul_json`, `to_lcov`, `to_text_summary`, `to_enaible_json`) and the `py-c8-cov` CLI.

## Epistemic Guarantees (`to_enaible_json`)

Every file record in `to_enaible_json(report)["files"]` carries:

- `status`: `"measured"` | `"unmeasured"` | `"non_executable"`
- `coverage_pct`: `float` when `status == "measured"` and `lines_total > 0`, otherwise `None`
- `reachability`: `"direct"` | `"barrel"` | `"transitive"` | `"same_dir"` | `"unreached"` | `None`
- `linked_tests`: list of test file paths reaching this module
- `classification_reason`: explicit classification reason for non-executable or unmeasured files
