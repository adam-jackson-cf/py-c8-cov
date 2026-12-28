"""Conceptual, fail-closed, and live tests for opt-in runtime coverage collection."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from py_c8_cov import (
    analyze_repository,
    collect_coverage,
    detect_test_runner,
    to_enaible_json,
    to_text_summary,
)
from py_c8_cov.cli import main
from tests.oracle import find_bun, find_node


def _make_simple_ts_repo(root: Path, pkg_json: dict[str, Any] | None = None) -> None:
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "src" / "calc.ts").write_text(
        "export function add(a: number, b: number): number { return a + b; }\n",
        encoding="utf-8",
    )
    (root / "src" / "calc.test.ts").write_text(
        "import { add } from './calc';\nadd(1, 2);\n",
        encoding="utf-8",
    )
    if pkg_json is not None:
        (root / "package.json").write_text(json.dumps(pkg_json), encoding="utf-8")


def test_default_run_tests_is_false_and_never_executes_subprocess(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Invariant: analyze_repository MUST NOT execute tests unless run_tests=True."""
    _make_simple_ts_repo(tmp_path, {"devDependencies": {"vitest": "^2.0.0"}})

    def _forbid_run(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("subprocess.run must never be called when run_tests=False")

    monkeypatch.setattr(subprocess, "run", _forbid_run)

    rep = analyze_repository(tmp_path)
    assert rep.mode == "static_reachability"
    assert rep.warnings == ()
    assert rep.files["src/calc.ts"].status == "unmeasured"
    assert rep.files["src/calc.ts"].coverage_pct is None


def test_existing_artifact_skips_opt_in_runner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a runtime coverage artifact already exists, run_tests=True uses it without executing tests."""
    _make_simple_ts_repo(tmp_path, {"devDependencies": {"vitest": "^2.0.0"}})
    (tmp_path / "coverage").mkdir()
    (tmp_path / "coverage" / "lcov.info").write_text(
        "SF:src/calc.ts\nDA:1,3\nLF:1\nLH:1\nend_of_record\n",
        encoding="utf-8",
    )

    def _forbid_run(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("subprocess.run must not be called when a runtime artifact exists")

    monkeypatch.setattr(subprocess, "run", _forbid_run)

    rep = analyze_repository(tmp_path, run_tests=True)
    assert rep.mode == "hybrid"
    assert rep.warnings == ()
    assert rep.files["src/calc.ts"].status == "measured"
    assert rep.files["src/calc.ts"].coverage_pct == 100.0


def test_detect_test_runner_matrix(tmp_path: Path) -> None:
    # Vitest
    r_vitest = tmp_path / "vitest_repo"
    r_vitest.mkdir()
    (r_vitest / "package.json").write_text(
        json.dumps({"devDependencies": {"vitest": "^2.0.0"}}), encoding="utf-8"
    )
    det = detect_test_runner(r_vitest)
    assert det is not None and det.name == "vitest"

    # Jest
    r_jest = tmp_path / "jest_repo"
    r_jest.mkdir()
    (r_jest / "package.json").write_text(
        json.dumps({"devDependencies": {"jest": "^29.0.0"}}), encoding="utf-8"
    )
    det = detect_test_runner(r_jest)
    assert det is not None and det.name == "jest"

    # Bun
    r_bun = tmp_path / "bun_repo"
    r_bun.mkdir()
    (r_bun / "package.json").write_text(
        json.dumps({"scripts": {"test": "bun test"}}), encoding="utf-8"
    )
    det = detect_test_runner(r_bun)
    assert det is not None and det.name == "bun"

    # c8
    r_c8 = tmp_path / "c8_repo"
    r_c8.mkdir()
    (r_c8 / "package.json").write_text(
        json.dumps({"devDependencies": {"c8": "^10.0.0"}}), encoding="utf-8"
    )
    det = detect_test_runner(r_c8)
    assert det is not None and det.name == "c8"

    # node --test script
    r_node = tmp_path / "node_repo"
    r_node.mkdir()
    (r_node / "package.json").write_text(
        json.dumps({"scripts": {"test": "node --test"}}), encoding="utf-8"
    )
    det = detect_test_runner(r_node)
    assert det is not None and det.name == "node"

    # Fallback to node --test when test files exist without package.json
    r_fallback = tmp_path / "fallback_repo"
    (r_fallback / "src").mkdir(parents=True)
    (r_fallback / "src" / "a.test.js").write_text("console.log('ok');\n", encoding="utf-8")
    det = detect_test_runner(r_fallback)
    assert det is not None and det.name == "node"

    # Empty repo -> None
    r_empty = tmp_path / "empty_repo"
    r_empty.mkdir()
    assert detect_test_runner(r_empty) is None


def test_fail_closed_missing_runner_timeout_and_nonzero_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing runner, timeout, or non-zero exit must fail closed with structured warnings and coverage_pct=None."""
    # 1. Missing binary
    repo = tmp_path / "missing_bin"
    _make_simple_ts_repo(repo, {"devDependencies": {"vitest": "^2.0.0"}})
    monkeypatch.setattr("py_c8_cov.runner.shutil.which", lambda _name: None)

    rep_missing = analyze_repository(repo, run_tests=True, timeout_seconds=5.0)
    assert rep_missing.mode == "static_reachability"
    assert any("coverage_runner_missing" in w for w in rep_missing.warnings)
    assert rep_missing.files["src/calc.ts"].status == "unmeasured"
    assert rep_missing.files["src/calc.ts"].coverage_pct is None
    enaible = to_enaible_json(rep_missing)
    assert enaible["warnings"] == list(rep_missing.warnings)
    assert enaible["summary"]["line_coverage_pct"] is None
    assert "Warnings:" in to_text_summary(rep_missing)

    # 2. TimeoutExpired
    monkeypatch.setattr("py_c8_cov.runner.shutil.which", lambda name: f"/usr/bin/{name}")

    def _raise_timeout(*args: Any, **kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=kwargs.get("timeout", 1.0))

    monkeypatch.setattr(subprocess, "run", _raise_timeout)
    col_timeout = collect_coverage(repo, timeout_seconds=1.5)
    assert col_timeout.report is None
    assert col_timeout.timed_out is True
    assert any("coverage_runner_timeout" in w for w in col_timeout.warnings)

    rep_timeout = analyze_repository(repo, run_tests=True, timeout_seconds=1.5)
    assert rep_timeout.mode == "static_reachability"
    assert rep_timeout.files["src/calc.ts"].coverage_pct is None
    assert any("coverage_runner_timeout" in w for w in rep_timeout.warnings)

    # 3. Non-zero exit code (even if a runner tried to emit partial output, fail closed)
    def _fail_exit(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=1,
            stdout="",
            stderr="FAIL src/calc.test.ts\nAssertionError: expected 3 to be 4\n",
        )

    monkeypatch.setattr(subprocess, "run", _fail_exit)
    rep_fail = analyze_repository(repo, run_tests=True, timeout_seconds=10.0)
    assert rep_fail.mode == "static_reachability"
    assert rep_fail.files["src/calc.ts"].coverage_pct is None
    assert any("coverage_runner_failed" in w for w in rep_fail.warnings)

    # 4. Exits 0 but emits no coverage artifacts
    def _empty_ok(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=args[0], returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", _empty_ok)
    rep_no_out = analyze_repository(repo, run_tests=True, timeout_seconds=10.0)
    assert rep_no_out.mode == "static_reachability"
    assert rep_no_out.files["src/calc.ts"].coverage_pct is None
    assert any("coverage_runner_no_output" in w for w in rep_no_out.warnings)

    # 5. Invalid timeout / invalid runner name
    with pytest.raises(ValueError, match="timeout_seconds must be positive"):
        collect_coverage(repo, timeout_seconds=0)
    bad_runner = collect_coverage(repo, runner="mocha")
    assert bad_runner.report is None
    assert any("coverage_runner_invalid" in w for w in bad_runner.warnings)


def test_opt_in_runner_writes_to_temp_dir_without_polluting_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mocked Vitest run writes coverage-final.json into temp dir; target repo remains untouched."""
    repo = tmp_path / "clean_repo"
    _make_simple_ts_repo(repo, {"devDependencies": {"vitest": "^2.0.0"}})
    before_entries = sorted(p.relative_to(repo).as_posix() for p in repo.rglob("*"))

    monkeypatch.setattr("py_c8_cov.runner.shutil.which", lambda name: f"/usr/bin/{name}")

    def _fake_vitest(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        idx = cmd.index("--coverage.reportsDirectory")
        out_dir = Path(cmd[idx + 1])
        # Verify coverage reportsDirectory is NOT inside repo
        assert not out_dir.resolve().is_relative_to(repo.resolve())
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "coverage-final.json").write_text(
            json.dumps(
                {
                    str(repo / "src" / "calc.ts"): {
                        "path": str(repo / "src" / "calc.ts"),
                        "statementMap": {
                            "0": {"start": {"line": 1, "column": 0}, "end": {"line": 1, "column": 60}}
                        },
                        "s": {"0": 4},
                        "fnMap": {
                            "0": {
                                "name": "add",
                                "line": 1,
                                "decl": {"start": {"line": 1, "column": 0}, "end": {"line": 1, "column": 60}},
                                "loc": {"start": {"line": 1, "column": 0}, "end": {"line": 1, "column": 60}},
                            }
                        },
                        "f": {"0": 4},
                        "branchMap": {},
                        "b": {},
                    }
                }
            ),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="1 passed", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_vitest)

    rep = analyze_repository(repo, run_tests=True, timeout_seconds=30.0)
    assert rep.mode == "hybrid"
    assert rep.warnings == ()
    assert rep.artifacts == ("<vitest coverage>",)
    assert rep.files["src/calc.ts"].status == "measured"
    assert rep.files["src/calc.ts"].coverage_pct == 100.0

    # Target repo MUST NOT be polluted by coverage/ or temp files
    after_entries = sorted(p.relative_to(repo).as_posix() for p in repo.rglob("*"))
    assert after_entries == before_entries


def test_cli_analyze_run_tests_flag_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "cli_repo"
    _make_simple_ts_repo(repo, {"devDependencies": {"jest": "^29.0.0"}})
    monkeypatch.setattr("py_c8_cov.runner.shutil.which", lambda _name: None)

    out_json = tmp_path / "out.json"
    rc = main(["analyze", str(repo), "--run-tests", "--timeout", "5", "--json", "-o", str(out_json)])
    assert rc == 0
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert payload["mode"] == "static_reachability"
    assert payload["summary"]["line_coverage_pct"] is None
    assert any("coverage_runner_missing" in w for w in payload["warnings"])


@pytest.mark.oracle
def test_live_collect_coverage_node_test_v8_no_repo_pollution(tmp_path: Path) -> None:
    """Live end-to-end `analyze_repository(..., run_tests=True)` using real `node --test` + NODE_V8_COVERAGE."""
    if find_node() is None:
        pytest.skip("Real node binary is not available")

    repo = tmp_path / "node_live"
    (repo / "src").mkdir(parents=True)
    (repo / "package.json").write_text(
        json.dumps({"type": "module", "scripts": {"test": "node --test"}}),
        encoding="utf-8",
    )
    (repo / "src" / "ops.mjs").write_text(
        "\n".join(
            [
                "export function double(n) {",
                "  if (n < 0) {",
                "    return 0;",
                "  }",
                "  return n * 2;",
                "}",
                "",
            ]
        ),
        encoding="utf-8",
    )
    (repo / "src" / "ops.test.mjs").write_text(
        "\n".join(
            [
                "import test from 'node:test';",
                "import assert from 'node:assert/strict';",
                "import { double } from './ops.mjs';",
                "test('double positive', () => {",
                "  assert.equal(double(4), 8);",
                "});",
                "",
            ]
        ),
        encoding="utf-8",
    )

    before = sorted(p.relative_to(repo).as_posix() for p in repo.rglob("*"))
    rep = analyze_repository(repo, run_tests=True, timeout_seconds=30.0)
    after = sorted(p.relative_to(repo).as_posix() for p in repo.rglob("*"))

    assert after == before, "run_tests=True polluted target repo!"
    assert rep.mode == "hybrid"
    assert rep.warnings == ()
    assert rep.artifacts == ("<node coverage>",)
    fc = rep.files["src/ops.mjs"]
    assert fc.status == "measured"
    assert fc.coverage_pct is not None and 0.0 < fc.coverage_pct < 100.0
    assert fc.reachability == "direct"


@pytest.mark.oracle
def test_live_collect_coverage_bun_test_no_repo_pollution(tmp_path: Path) -> None:
    """Live end-to-end `analyze_repository(..., run_tests=True)` using real `bun test --coverage`."""
    if find_bun() is None:
        pytest.skip("Real bun binary is not available")

    repo = tmp_path / "bun_live"
    (repo / "src").mkdir(parents=True)
    (repo / "package.json").write_text(
        json.dumps({"scripts": {"test": "bun test"}}),
        encoding="utf-8",
    )
    (repo / "src" / "fmt.ts").write_text(
        "\n".join(
            [
                "export function shout(s: string): string {",
                "  if (!s) {",
                "    return '';",
                "  }",
                "  return s.toUpperCase();",
                "}",
                "",
            ]
        ),
        encoding="utf-8",
    )
    (repo / "src" / "fmt.test.ts").write_text(
        "\n".join(
            [
                "import { expect, test } from 'bun:test';",
                "import { shout } from './fmt';",
                "test('shout', () => {",
                "  expect(shout('hi')).toBe('HI');",
                "});",
                "",
            ]
        ),
        encoding="utf-8",
    )

    before = sorted(p.relative_to(repo).as_posix() for p in repo.rglob("*"))
    rep = analyze_repository(repo, run_tests=True, timeout_seconds=30.0)
    after = sorted(p.relative_to(repo).as_posix() for p in repo.rglob("*"))

    assert after == before, "run_tests=True polluted target repo!"
    assert rep.mode == "hybrid"
    assert rep.warnings == ()
    assert rep.artifacts == ("<bun coverage>",)
    fc = rep.files["src/fmt.ts"]
    assert fc.status == "measured"
    assert fc.coverage_pct is not None and 0.0 < fc.coverage_pct < 100.0
