"""Live differential parity tests against real c8 (Node V8) and Bun binaries."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from py_c8_cov import (
    analyze_repository,
    parse_istanbul_json,
    parse_lcov,
    parse_v8_coverage,
    to_istanbul_summary_json,
    to_lcov,
)
from tests.oracle import (
    find_bun,
    find_c8_command,
    find_node,
    run_bun_coverage_oracle,
    run_c8_oracle,
)

AGENT_INTROSPECTION_ROOT = Path("/Users/adamjackson/Projects/work/agent-introspection")


def _require_c8_and_node() -> None:
    if find_node() is None or find_c8_command() is None:
        pytest.skip("Real node and c8 binaries are not available")


def _require_bun() -> None:
    if find_bun() is None:
        pytest.skip("Real bun binary is not available")


@pytest.mark.oracle
def test_live_c8_parity_js_branches_async_generators_and_ignore(tmp_path: Path) -> None:
    """Exact line/statement/function/branch parity against real c8 on multi-file ESM JS."""
    _require_c8_and_node()

    src_dir = tmp_path / "src"
    src_dir.mkdir()

    (src_dir / "math.mjs").write_text(
        "\n".join(
            [
                "export function classify(n) {",
                "  if (n > 10) {",
                "    return 'large';",
                "  } else if (n > 0) {",
                "    return 'positive';",
                "  } else {",
                "    return 'non-positive';",
                "  }",
                "}",
                "",
                "export function ternary(flag) {",
                "  return flag ? 'yes' : 'no';",
                "}",
                "",
                "export function uncalled(x) {",
                "  return x * 2;",
                "}",
                "",
                "export function withIgnores(flag) {",
                "  if (flag) {",
                "    /* c8 ignore next */",
                "    return 'never-hit-ignored';",
                "  }",
                "  /* c8 ignore start */",
                "  const hidden = () => 123;",
                "  if (hidden() < 0) {",
                "    return 'also-ignored';",
                "  }",
                "  /* c8 ignore stop */",
                "  return 'ok';",
                "}",
                "",
                "export async function asyncDouble(val) {",
                "  const base = await Promise.resolve(val);",
                "  if (base === 0) {",
                "    return 0;",
                "  }",
                "  return base * 2;",
                "}",
                "",
                "export function* rangeGen(n) {",
                "  for (let i = 0; i < n; i++) {",
                "    yield i;",
                "  }",
                "}",
                "",
            ]
        ),
        encoding="utf-8",
    )

    (src_dir / "index.mjs").write_text(
        "export * from './math.mjs';\n",
        encoding="utf-8",
    )

    runner = tmp_path / "run.mjs"
    runner.write_text(
        "\n".join(
            [
                "import { classify, ternary, withIgnores, asyncDouble, rangeGen } from './src/index.mjs';",
                "classify(5);",
                "ternary(true);",
                "withIgnores(false);",
                "await asyncDouble(3);",
                "const items = [...rangeGen(3)];",
                "if (items.length !== 3) throw new Error('bad');",
                "",
            ]
        ),
        encoding="utf-8",
    )

    oracle = run_c8_oracle(runner, cwd=tmp_path)

    # Parse raw V8 coverage produced by Node using py-c8-cov
    py_report = parse_v8_coverage(oracle.v8_dir, source_root=tmp_path)
    py_summary = to_istanbul_summary_json(py_report)

    # Compare every file reported by c8 (normalizing c8's absolute keys to relative paths)
    oracle_by_rel = {}
    for k, v in oracle.coverage_summary.items():
        if k == "total":
            continue
        rel = Path(k).resolve().relative_to(tmp_path.resolve()).as_posix()
        oracle_by_rel[rel] = v

    assert set(py_summary.keys()) - {"total"} == set(oracle_by_rel.keys())
    for rel, expected in oracle_by_rel.items():
        actual = py_summary[rel]
        for metric in ("lines", "statements", "functions", "branches"):
            assert actual[metric]["total"] == expected[metric]["total"], (
                f"{rel} {metric}.total mismatch: py={actual[metric]} vs c8={expected[metric]}"
            )
            assert actual[metric]["covered"] == expected[metric]["covered"], (
                f"{rel} {metric}.covered mismatch: py={actual[metric]} vs c8={expected[metric]}"
            )
            assert actual[metric]["pct"] == expected[metric]["pct"], (
                f"{rel} {metric}.pct mismatch: py={actual[metric]} vs c8={expected[metric]}"
            )

    # Total summary must also match c8 identically
    for metric in ("lines", "statements", "functions", "branches"):
        assert py_summary["total"][metric] == oracle.coverage_summary["total"][metric]

    # Istanbul final JSON and LCOV parsers must agree with c8's summary
    rep_ist = parse_istanbul_json(oracle.coverage_final_path, source_root=tmp_path)
    ist_total = to_istanbul_summary_json(rep_ist)["total"]
    for metric in ("lines", "statements", "functions", "branches"):
        assert ist_total[metric] == oracle.coverage_summary["total"][metric]

    rep_lcov = parse_lcov(oracle.lcov_path, source_root=tmp_path)
    assert rep_lcov.summary.lines.covered == oracle.coverage_summary["total"]["lines"]["covered"]
    assert rep_lcov.summary.lines.total == oracle.coverage_summary["total"]["lines"]["total"]
    assert rep_lcov.summary.functions.covered == oracle.coverage_summary["total"]["functions"]["covered"]
    assert rep_lcov.summary.functions.total == oracle.coverage_summary["total"]["functions"]["total"]


@pytest.mark.oracle
@pytest.mark.parametrize("sourcemap_mode", ["linked", "inline"])
def test_live_c8_parity_sourcemapped_typescript(tmp_path: Path, sourcemap_mode: str) -> None:
    """Exact parity against real c8 when transpiling TS -> JS with Source Map v3 (external & inline)."""
    _require_c8_and_node()
    _require_bun()

    src_dir = tmp_path / "src"
    dist_dir = tmp_path / "dist"
    src_dir.mkdir()
    dist_dir.mkdir()

    ts_file = src_dir / "calculator.ts"
    ts_file.write_text(
        "\n".join(
            [
                "export interface CalcOptions {",
                "  scale: number;",
                "}",
                "",
                "export function compute(value: number, opts: CalcOptions): number {",
                "  if (value < 0) {",
                "    return -value * opts.scale;",
                "  }",
                "  if (value === 0) {",
                "    /* c8 ignore next */",
                "    return 0;",
                "  }",
                "  return value * opts.scale;",
                "}",
                "",
                "export function unusedHelper(name: string): string {",
                "  return `hello ${name}`;",
                "}",
                "",
            ]
        ),
        encoding="utf-8",
    )

    bun_bin = find_bun()
    assert bun_bin is not None
    build = subprocess.run(
        [
            bun_bin,
            "build",
            str(ts_file),
            "--outdir",
            str(dist_dir),
            "--target=node",
            "--format=esm",
            f"--sourcemap={sourcemap_mode}",
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert build.returncode == 0, build.stderr

    runner = tmp_path / "run.mjs"
    runner.write_text(
        "import { compute } from './dist/calculator.js';\n"
        "if (compute(5, { scale: 3 }) !== 15) throw new Error('wrong');\n",
        encoding="utf-8",
    )

    oracle = run_c8_oracle(runner, cwd=tmp_path)
    py_report = parse_v8_coverage(oracle.v8_dir, source_root=tmp_path)
    py_summary = to_istanbul_summary_json(py_report)

    oracle_by_rel = {}
    for k, v in oracle.coverage_summary.items():
        if k == "total":
            continue
        rel = Path(k).resolve().relative_to(tmp_path.resolve()).as_posix()
        oracle_by_rel[rel] = v

    assert "src/calculator.ts" in py_summary
    assert "src/calculator.ts" in oracle_by_rel

    actual = py_summary["src/calculator.ts"]
    expected = oracle_by_rel["src/calculator.ts"]
    for metric in ("lines", "statements", "functions", "branches"):
        assert actual[metric]["total"] == expected[metric]["total"], (
            f"{sourcemap_mode} {metric}.total mismatch: py={actual[metric]} vs c8={expected[metric]}"
        )
        assert actual[metric]["covered"] == expected[metric]["covered"], (
            f"{sourcemap_mode} {metric}.covered mismatch: py={actual[metric]} vs c8={expected[metric]}"
        )
        assert actual[metric]["pct"] == expected[metric]["pct"], (
            f"{sourcemap_mode} {metric}.pct mismatch: py={actual[metric]} vs c8={expected[metric]}"
        )


@pytest.mark.oracle
def test_live_c8_parity_multiprocess_v8_merge(tmp_path: Path) -> None:
    """Exact parity against real `c8 report` when merging two Node processes' V8 dumps."""
    _require_c8_and_node()
    node_bin = find_node()
    c8_cmd = find_c8_command()
    assert node_bin is not None and c8_cmd is not None

    lib_js = tmp_path / "branchy.mjs"
    lib_js.write_text(
        "\n".join(
            [
                "export function pick(mode) {",
                "  if (mode === 'a') {",
                "    return 'A';",
                "  }",
                "  if (mode === 'b') {",
                "    return 'B';",
                "  }",
                "  return 'OTHER';",
                "}",
                "",
            ]
        ),
        encoding="utf-8",
    )
    run_a = tmp_path / "run_a.mjs"
    run_a.write_text("import { pick } from './branchy.mjs';\npick('a');\n", encoding="utf-8")
    run_b = tmp_path / "run_b.mjs"
    run_b.write_text("import { pick } from './branchy.mjs';\npick('b');\n", encoding="utf-8")

    v8_dir = tmp_path / "v8_multi"
    reports_dir = tmp_path / "c8_reports"
    v8_dir.mkdir()
    reports_dir.mkdir()
    env = {**os.environ, "NODE_V8_COVERAGE": str(v8_dir)}

    for script in (run_a, run_b):
        p = subprocess.run([node_bin, str(script)], cwd=str(tmp_path), env=env, check=True)
        assert p.returncode == 0

    rep_proc = subprocess.run(
        [
            *c8_cmd,
            "report",
            "--temp-directory",
            str(v8_dir),
            "--reports-dir",
            str(reports_dir),
            "--reporter=json-summary",
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert rep_proc.returncode == 0, rep_proc.stderr
    c8_summary = json.loads((reports_dir / "coverage-summary.json").read_text(encoding="utf-8"))

    py_rep = parse_v8_coverage(v8_dir, source_root=tmp_path)
    py_summary = to_istanbul_summary_json(py_rep)

    c8_branchy = next(v for k, v in c8_summary.items() if k.endswith("branchy.mjs"))
    py_branchy = py_summary["branchy.mjs"]
    for metric in ("lines", "statements", "functions", "branches"):
        assert py_branchy[metric] == c8_branchy[metric], (
            f"multi-process {metric} mismatch: py={py_branchy[metric]} vs c8={c8_branchy[metric]}"
        )


@pytest.mark.oracle
def test_live_bun_coverage_parity_synthetic_ts(tmp_path: Path) -> None:
    """Live parity against `bun test --coverage --coverage-reporter=lcov` on TS fixture."""
    _require_bun()

    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "greeter.ts").write_text(
        "\n".join(
            [
                "export function greet(name: string, excited: boolean): string {",
                "  if (!name) {",
                "    return 'Hello, stranger';",
                "  }",
                "  return excited ? `Hello, ${name}!` : `Hello, ${name}`;",
                "}",
                "",
                "export function farewell(name: string): string {",
                "  return `Bye, ${name}`;",
                "}",
                "",
            ]
        ),
        encoding="utf-8",
    )
    (src_dir / "greeter.test.ts").write_text(
        "\n".join(
            [
                "import { describe, expect, test } from 'bun:test';",
                "import { greet } from './greeter';",
                "describe('greet', () => {",
                "  test('excited', () => {",
                "    expect(greet('Ada', true)).toBe('Hello, Ada!');",
                "  });",
                "});",
                "",
            ]
        ),
        encoding="utf-8",
    )

    cov_dir = tmp_path / "coverage"
    bun_res = run_bun_coverage_oracle(tmp_path, coverage_dir=cov_dir)
    parsed = parse_lcov(bun_res.lcov_path, source_root=tmp_path)

    assert "src/greeter.ts" in parsed.files
    fc = parsed.files["src/greeter.ts"]
    assert fc.status == "measured"
    assert fc.lines_total > 0
    assert 0 < fc.lines_covered < fc.lines_total
    assert fc.functions_total >= 2
    assert fc.functions_covered == 1

    # Verify raw LCOV LF/LH totals match parsed summary identically
    raw_lf = sum(int(ln[3:]) for ln in bun_res.lcov_text.splitlines() if ln.startswith("LF:"))
    raw_lh = sum(int(ln[3:]) for ln in bun_res.lcov_text.splitlines() if ln.startswith("LH:"))
    assert parsed.summary.lines.total == raw_lf
    assert parsed.summary.lines.covered == raw_lh

    # Hybrid analyze_repository auto-discovers coverage/lcov.info
    hybrid = analyze_repository(tmp_path)
    assert hybrid.mode == "hybrid"
    assert hybrid.files["src/greeter.ts"].status == "measured"
    assert hybrid.files["src/greeter.ts"].reachability == "direct"
    assert to_lcov(parsed).count("end_of_record") == len(parsed.files)


@pytest.mark.oracle
def test_live_bun_coverage_parity_agent_introspection(tmp_path: Path) -> None:
    """Live Bun coverage oracle parity on real `/Users/adamjackson/Projects/work/agent-introspection/dashboard`."""
    _require_bun()
    dashboard_dir = AGENT_INTROSPECTION_ROOT / "dashboard"
    if not dashboard_dir.is_dir():
        pytest.skip("agent-introspection/dashboard not available locally")

    cov_dir = tmp_path / "ai_dashboard_cov"
    bun_res = run_bun_coverage_oracle(
        dashboard_dir,
        coverage_dir=cov_dir,
        timeout=180,
        allow_test_failures=True,
    )
    parsed = parse_lcov(bun_res.lcov_path, source_root=dashboard_dir)

    # Cross-check parsed totals against exact raw LCOV LF/LH/FNF/FNH counters
    raw_lf = sum(int(ln[3:]) for ln in bun_res.lcov_text.splitlines() if ln.startswith("LF:"))
    raw_lh = sum(int(ln[3:]) for ln in bun_res.lcov_text.splitlines() if ln.startswith("LH:"))
    raw_fnf = sum(int(ln[4:]) for ln in bun_res.lcov_text.splitlines() if ln.startswith("FNF:"))
    raw_fnh = sum(int(ln[4:]) for ln in bun_res.lcov_text.splitlines() if ln.startswith("FNH:"))

    assert raw_lf > 0
    assert parsed.summary.lines.total == raw_lf
    assert parsed.summary.lines.covered == raw_lh
    assert parsed.summary.functions.total == raw_fnf
    assert parsed.summary.functions.covered == raw_fnh
    # Ground-truth CI floor from agent-introspection/checks/tier_runners.sh (lines >= 84%, funcs >= 74%)
    assert parsed.summary.lines.pct >= 84.0
    assert parsed.summary.functions.pct >= 74.0

    # Verify hybrid analysis on dashboard merges live Bun LCOV with zero false 0% fabrications
    hybrid = analyze_repository(dashboard_dir, artifacts=[bun_res.lcov_path])
    assert hybrid.mode == "hybrid"
    assert hybrid.summary.files_measured > 0
    for fc in hybrid.files.values():
        if fc.status != "measured":
            assert fc.coverage_pct is None
