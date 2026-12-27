<div align="center">

<h1>py-c8-cov</h1>

**Zero-dependency pure-Python 3.12+ port of `c8`, `v8-to-istanbul`, Istanbul JSON, Bun/Vitest/Jest LCOV, and TypeScript/JavaScript workspace & barrel reachability analysis.**

![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue)
![Zero Dependencies](https://img.shields.io/badge/dependencies-0-brightgreen)
![CLI: py-c8-cov](https://img.shields.io/badge/cli-py--c8--cov-informational)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

</div>

## Quick Install

Prerequisites:

- `Python >= 3.12`
- `pip` (or `uv`)

```bash
pip install py-c8-cov
```

## Quick Start

Analyze a TypeScript or JavaScript repository (automatically merging discovered LCOV, Istanbul JSON, or raw `NODE_V8_COVERAGE` artifacts with workspace/barrel static reachability):

```bash
py-c8-cov analyze . --json
```

Parse a raw Node V8 coverage directory (`NODE_V8_COVERAGE`) directly without Node or `c8`:

```bash
py-c8-cov report coverage/tmp --source-root . --istanbul-summary
```

Merge monorepo LCOV, Istanbul, and V8 coverage artifacts into a single LCOV or Enaible JSON report:

```bash
py-c8-cov merge packages/a/coverage/lcov.info packages/b/coverage/coverage-final.json --source-root . --lcov
```

Programmatic Python API:

```python
from pathlib import Path
import py_c8_cov

v8_report = py_c8_cov.parse_v8_coverage(Path("coverage/tmp"), source_root=Path("."))
lcov_report = py_c8_cov.parse_lcov(Path("coverage/lcov.info"), source_root=Path("."))
merged = py_c8_cov.merge_reports([v8_report, lcov_report])

summary = py_c8_cov.to_istanbul_summary_json(merged)
enaible_payload = py_c8_cov.to_enaible_json(
    py_c8_cov.analyze_repository(Path("."))
)
```

## What py-c8-cov Does

- **Raw V8 Coverage & Source Map v3 Engine (`v8_engine.py`, `v8_merge.py`, `sourcemap.py`):** Implements V8 nested range-tree merging, `v8-to-istanbul` line/statement/branch/function projection, pure-Python Source Map v3 VLQ decoding (inline data URLs, external `.map` files, and Node `source-map-cache`), and `/* c8 ignore ... */`, `/* v8 ignore ... */`, `/* node:coverage ... */`, and `/* istanbul ignore ... */` directives.
- **Istanbul & LCOV Parsers + Multi-Artifact Merger (`istanbul.py`, `lcov.py`, `merge.py`):** Parses and merges `coverage-final.json`, `coverage-summary.json`, Bun/Vitest/Jest/c8 `lcov.info`, and `NODE_V8_COVERAGE` directories recursively across monorepo packages with CI/Docker absolute-path remapping.
- **TS/JS Workspace, Alias & Barrel Resolution (`resolver.py`):** Parses JSONC `tsconfig.json` (`extends`, `baseUrl`, `paths`), `package.json` (`exports`, `imports`, `workspaces`), and `pnpm-workspace.yaml`, resolves directory `index.*` files and ESM extension swaps, and traverses barrel re-exports transitively with zero arbitrary edge caps.
- **Accurate Non-Executable & Non-Production Classification (`paths.py`):** Separates `.d.ts` declarations, pure interface/type-only modules, pure barrels, E2E/Playwright/integration/type-test suites, `www/` docs sites, integration fixture apps, and benchmarks from executable production denominators.
- **Strict Epistemic Separation (`analyzer.py`, `formatters.py`):** Never fabricates percentages from static links. Files without runtime coverage are explicitly marked `status="unmeasured"` with `coverage_pct=None`.

## Go Deeper

- [docs/architecture.md](docs/architecture.md): Engine design, V8 range-tree projection, Source Map v3 VLQ remapping, and Enaible JSON schema.
- [CHANGELOG.md](CHANGELOG.md), [SECURITY.md](SECURITY.md), [LICENSE](LICENSE), and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
