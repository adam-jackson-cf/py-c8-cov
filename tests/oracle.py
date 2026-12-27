"""Live differential parity oracle wrappers around real c8 (Node V8) and Bun binaries."""

from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def find_node() -> str | None:
    """Locate the local Node.js binary."""
    env_bin = os.environ.get("NODE_BIN")
    if env_bin and Path(env_bin).is_file():
        return env_bin
    return shutil.which("node")


def find_bun() -> str | None:
    """Locate the local Bun binary."""
    env_bin = os.environ.get("BUN_BIN")
    if env_bin and Path(env_bin).is_file():
        return env_bin
    return shutil.which("bun")


def find_c8_command() -> list[str] | None:
    """Locate a fast local c8 executable (env, PATH, npx cache, or npx --yes c8)."""
    env_bin = os.environ.get("C8_BIN")
    if env_bin and Path(env_bin).is_file():
        return [env_bin]
    direct = shutil.which("c8")
    if direct:
        return [direct]
    npx_hits = sorted(
        glob.glob(str(Path.home() / ".npm" / "_npx" / "*" / "node_modules" / ".bin" / "c8"))
    )
    for hit in npx_hits:
        if Path(hit).is_file():
            return [hit]
    npx = shutil.which("npx")
    if npx:
        return [npx, "--yes", "c8"]
    return None


@dataclass(frozen=True, slots=True)
class C8OracleResult:
    """Artifacts emitted by running real `c8` over a Node script."""

    v8_dir: Path
    reports_dir: Path
    coverage_final_path: Path
    coverage_summary_path: Path
    lcov_path: Path
    coverage_final: dict[str, Any]
    coverage_summary: dict[str, Any]
    lcov_text: str


def run_c8_oracle(
    script_path: Path,
    *,
    cwd: Path,
    node_args: tuple[str, ...] = (),
) -> C8OracleResult:
    """Execute a Node script under real `c8` and return both raw V8 JSON and c8's reports."""
    c8_cmd = find_c8_command()
    node_bin = find_node()
    if c8_cmd is None or node_bin is None:
        raise RuntimeError("Real c8 and node binaries are required for live V8 parity")

    v8_dir = cwd / ".v8_tmp"
    reports_dir = cwd / ".c8_reports"
    v8_dir.mkdir(parents=True, exist_ok=True)
    reports_dir.mkdir(parents=True, exist_ok=True)

    cmd = [
        *c8_cmd,
        "--clean=true",
        "--temp-directory",
        str(v8_dir),
        "--reports-dir",
        str(reports_dir),
        "--reporter=json",
        "--reporter=json-summary",
        "--reporter=lcov",
        "--",
        node_bin,
        *node_args,
        str(script_path),
    ]
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"c8 oracle failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )

    cov_final_path = reports_dir / "coverage-final.json"
    cov_summary_path = reports_dir / "coverage-summary.json"
    lcov_path = reports_dir / "lcov.info"

    return C8OracleResult(
        v8_dir=v8_dir,
        reports_dir=reports_dir,
        coverage_final_path=cov_final_path,
        coverage_summary_path=cov_summary_path,
        lcov_path=lcov_path,
        coverage_final=json.loads(cov_final_path.read_text(encoding="utf-8")),
        coverage_summary=json.loads(cov_summary_path.read_text(encoding="utf-8")),
        lcov_text=lcov_path.read_text(encoding="utf-8"),
    )


@dataclass(frozen=True, slots=True)
class BunOracleResult:
    """Artifacts emitted by running real `bun test --coverage`."""

    coverage_dir: Path
    lcov_path: Path
    lcov_text: str
    stdout: str
    stderr: str


def run_bun_coverage_oracle(
    cwd: Path,
    *,
    coverage_dir: Path,
    test_args: tuple[str, ...] = (),
    timeout: int = 120,
    allow_test_failures: bool = False,
) -> BunOracleResult:
    """Execute `bun test --coverage --coverage-reporter=lcov` and return its LCOV output."""
    bun_bin = find_bun()
    if bun_bin is None:
        raise RuntimeError("Real bun binary is required for Bun LCOV parity")

    coverage_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        bun_bin,
        "test",
        "--coverage",
        "--coverage-reporter=lcov",
        f"--coverage-dir={coverage_dir}",
        *test_args,
    ]
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    lcov_path = coverage_dir / "lcov.info"
    if (not allow_test_failures and proc.returncode != 0) or not lcov_path.is_file():
        raise RuntimeError(
            f"bun test --coverage failed (rc={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return BunOracleResult(
        coverage_dir=coverage_dir,
        lcov_path=lcov_path,
        lcov_text=lcov_path.read_text(encoding="utf-8"),
        stdout=proc.stdout,
        stderr=proc.stderr,
    )
