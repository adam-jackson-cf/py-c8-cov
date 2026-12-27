# Changelog

All notable changes to `py-c8-cov` will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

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
