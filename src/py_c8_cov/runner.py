"""Opt-in runtime coverage collection runner (Vitest, Jest, Bun, c8, node --test).

Never executes tests unless explicitly opted in by the caller. All coverage
artifacts are written to an ephemeral temporary directory so the target
repository is never polluted, and every error path (missing runner, timeout,
non-zero exit, missing output) fails closed with structured warnings.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .istanbul import parse_istanbul_json
from .lcov import parse_lcov
from .models import CoverageReport
from .paths import SKIP_WALK_DIRS, classify_ts_js_file, is_ts_js_file
from .resolver import _read_bounded_config_text, _resolve_safe_in_repo
from .v8_engine import parse_v8_coverage

RunnerName = Literal["vitest", "jest", "bun", "c8", "node"]
_SUPPORTED_RUNNERS: frozenset[str] = frozenset({"vitest", "jest", "bun", "c8", "node"})
_DEFAULT_TIMEOUT_SECONDS = 300.0


@dataclass(frozen=True, slots=True)
class DetectedRunner:
    """Auto-detected JS/TS test runner metadata."""

    name: RunnerName
    reason: str


@dataclass(frozen=True, slots=True)
class CoverageCollectionResult:
    """Result of an opt-in runtime coverage collection attempt."""

    report: CoverageReport | None
    runner: RunnerName | None
    command: tuple[str, ...] = ()
    returncode: int | None = None
    timed_out: bool = False
    warnings: tuple[str, ...] = ()


def _load_root_package_json(repo_root: Path) -> dict[str, object]:
    loaded = _read_bounded_config_text(repo_root / "package.json", repo_root)
    if loaded is None:
        return {}
    try:
        data = json.loads(loaded[1])
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _has_any_config(repo_root: Path, prefixes: tuple[str, ...]) -> bool:
    for prefix in prefixes:
        for ext in (".ts", ".mts", ".cts", ".js", ".mjs", ".cjs", ".json"):
            if _resolve_safe_in_repo(repo_root / f"{prefix}{ext}", repo_root, expect_file=True):
                return True
    return False


def _has_js_ts_test_files(repo_root: Path) -> bool:
    """Quick bounded check for whether any TS/JS test file exists under repo_root."""
    checked = 0
    for dirpath, dirnames, filenames in os.walk(repo_root, followlinks=False):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in SKIP_WALK_DIRS and not os.path.islink(os.path.join(dirpath, d))
        )
        rel_dir = os.path.relpath(dirpath, repo_root).replace("\\", "/")
        prefix = "" if rel_dir == "." else f"{rel_dir}/"
        for fname in filenames:
            if not is_ts_js_file(fname):
                continue
            checked += 1
            role, _ = classify_ts_js_file(f"{prefix}{fname}", source=None)
            if role == "test":
                return True
            if checked >= 5000:
                return False
    return False


def detect_test_runner(repo_root: Path | str) -> DetectedRunner | None:
    """Auto-detect the JS/TS test runner from package.json and repository configs."""
    root = Path(repo_root).resolve()
    if not root.is_dir():
        return None

    pkg = _load_root_package_json(root)
    deps: set[str] = set()
    for field_name in ("dependencies", "devDependencies", "peerDependencies"):
        raw = pkg.get(field_name)
        if isinstance(raw, dict):
            deps.update(str(k).lower() for k in raw)

    scripts = pkg.get("scripts")
    test_script = ""
    if isinstance(scripts, dict):
        raw_test = scripts.get("test")
        if isinstance(raw_test, str):
            test_script = raw_test.lower()

    pkg_mgr = str(pkg.get("packageManager") or "").lower()

    # 1. Vitest
    if (
        "vitest" in deps
        or "vitest" in test_script
        or _has_any_config(root, ("vitest.config",))
    ):
        return DetectedRunner(name="vitest", reason="detected vitest in package.json/config")

    # 2. Jest
    if (
        "jest" in deps
        or "jest" in test_script
        or "jest" in pkg
        or _has_any_config(root, ("jest.config",))
    ):
        return DetectedRunner(name="jest", reason="detected jest in package.json/config")

    # 3. Bun
    if (
        "bun test" in test_script
        or pkg_mgr.startswith("bun@")
        or _resolve_safe_in_repo(root / "bunfig.toml", root, expect_file=True) is not None
        or _resolve_safe_in_repo(root / "bun.lock", root, expect_file=True) is not None
        or _resolve_safe_in_repo(root / "bun.lockb", root, expect_file=True) is not None
    ):
        return DetectedRunner(name="bun", reason="detected bun in package.json/lockfile")

    # 4. c8
    if "c8" in deps or "c8 " in test_script or test_script.startswith("c8"):
        return DetectedRunner(name="c8", reason="detected c8 in package.json")

    # 5. Built-in node --test (explicit in scripts.test, or fallback when test files exist)
    if "node --test" in test_script or "node " in test_script:
        return DetectedRunner(name="node", reason="detected node test script in package.json")

    if _has_js_ts_test_files(root):
        return DetectedRunner(name="node", reason="fallback to node --test with NODE_V8_COVERAGE")

    return None


def _find_local_bin(repo_root: Path, name: str) -> str | None:
    """Locate an executable inside repo_root/node_modules/.bin without escaping repo_root."""
    bin_dir = repo_root / "node_modules" / ".bin"
    candidates = [bin_dir / name]
    if os.name == "nt":
        candidates.insert(0, bin_dir / f"{name}.cmd")
    for cand in candidates:
        try:
            if not cand.exists():
                continue
            resolved = cand.resolve(strict=True)
            if not resolved.is_relative_to(repo_root):
                continue
            if resolved.is_file() and os.access(cand, os.X_OK):
                return str(cand)
        except OSError:
            continue
    return None


def _resolve_runner_binary(repo_root: Path, name: RunnerName) -> str | None:
    if name in ("vitest", "jest", "c8"):
        local = _find_local_bin(repo_root, name)
        if local is not None:
            return local
    return shutil.which(name)


def _build_runner_invocation(
    repo_root: Path,
    runner: RunnerName,
    *,
    reports_dir: Path,
    v8_dir: Path,
) -> tuple[list[str] | None, dict[str, str], str | None]:
    """Construct argv and environment for the chosen runner (never uses shell=True)."""
    env = dict(os.environ)
    env["CI"] = env.get("CI", "true")

    if runner == "vitest":
        exe = _resolve_runner_binary(repo_root, "vitest")
        if exe is None:
            return (
                None,
                env,
                "coverage_runner_missing: vitest binary not found in node_modules/.bin or PATH",
            )
        cmd = [
            exe,
            "run",
            "--coverage",
            "--coverage.reporter=json",
            "--coverage.reportsDirectory",
            str(reports_dir),
        ]
        return (cmd, env, None)

    if runner == "jest":
        exe = _resolve_runner_binary(repo_root, "jest")
        if exe is None:
            return (
                None,
                env,
                "coverage_runner_missing: jest binary not found in node_modules/.bin or PATH",
            )
        cmd = [
            exe,
            "--coverage",
            "--coverageReporters=json",
            "--coverageDirectory",
            str(reports_dir),
            "--watchAll=false",
        ]
        return (cmd, env, None)

    if runner == "bun":
        exe = _resolve_runner_binary(repo_root, "bun")
        if exe is None:
            return (
                None,
                env,
                "coverage_runner_missing: bun binary not found on PATH",
            )
        cmd = [
            exe,
            "test",
            "--coverage",
            "--coverage-reporter=lcov",
            f"--coverage-dir={reports_dir}",
        ]
        return (cmd, env, None)

    if runner == "c8":
        c8_exe = _resolve_runner_binary(repo_root, "c8")
        node_exe = shutil.which("node")
        if c8_exe is None:
            return (
                None,
                env,
                "coverage_runner_missing: c8 binary not found in node_modules/.bin or PATH",
            )
        if node_exe is None:
            return (
                None,
                env,
                "coverage_runner_missing: node binary not found on PATH (required by c8)",
            )
        cmd = [
            c8_exe,
            "--clean=true",
            "--temp-directory",
            str(v8_dir),
            "--reports-dir",
            str(reports_dir),
            "--reporter=json",
            "--reporter=lcov",
            "--",
            node_exe,
            "--test",
        ]
        return (cmd, env, None)

    # runner == "node"
    node_exe = shutil.which("node")
    if node_exe is None:
        return (
            None,
            env,
            "coverage_runner_missing: node binary not found on PATH",
        )
    env["NODE_V8_COVERAGE"] = str(v8_dir)
    return ([node_exe, "--test"], env, None)


def _load_collected_temp_coverage(
    *,
    repo_root: Path,
    reports_dir: Path,
    v8_dir: Path,
) -> CoverageReport | None:
    """Parse runtime coverage emitted into ephemeral temp dirs (prefers Istanbul > LCOV > raw V8)."""
    final_json = reports_dir / "coverage-final.json"
    if final_json.is_file():
        try:
            rep = parse_istanbul_json(final_json, source_root=repo_root)
            if rep.files:
                return rep
        except (OSError, ValueError):
            pass

    lcov_info = reports_dir / "lcov.info"
    if lcov_info.is_file():
        try:
            rep = parse_lcov(lcov_info, source_root=repo_root)
            if rep.files:
                return rep
        except (OSError, ValueError):
            pass

    summary_json = reports_dir / "coverage-summary.json"
    if summary_json.is_file():
        try:
            rep = parse_istanbul_json(summary_json, source_root=repo_root)
            if rep.files:
                return rep
        except (OSError, ValueError):
            pass

    if v8_dir.is_dir() and any(p.suffix == ".json" for p in v8_dir.iterdir()):
        try:
            rep = parse_v8_coverage(v8_dir, source_root=repo_root)
            if rep.files:
                return rep
        except (OSError, ValueError):
            pass

    return None


def _tail_preview(stdout: str, stderr: str) -> str:
    combined = (stderr or stdout or "").strip()
    if not combined:
        return ""
    lines = [ln.strip() for ln in combined.splitlines() if ln.strip()]
    return " | ".join(lines[-3:])


def collect_coverage(
    repo_root: Path | str,
    *,
    runner: str | None = None,
    timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
) -> CoverageCollectionResult:
    """Opt-in runtime coverage collection into a temporary directory (never pollutes repo_root).

    Fails closed with structured warnings if no runner is detected, the runner binary
    is missing, execution times out, the command exits non-zero, or no coverage
    artifact is emitted.
    """
    root = Path(repo_root).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Repository root does not exist: {root}")
    if timeout_seconds <= 0:
        raise ValueError(f"timeout_seconds must be positive, got {timeout_seconds!r}")

    selected: RunnerName
    if runner is not None and runner != "auto":
        if runner not in _SUPPORTED_RUNNERS:
            return CoverageCollectionResult(
                report=None,
                runner=None,
                warnings=(
                    f"coverage_runner_invalid: unsupported runner {runner!r} "
                    f"(expected one of {sorted(_SUPPORTED_RUNNERS)})",
                ),
            )
        selected = runner  # type: ignore[assignment]
    else:
        detected = detect_test_runner(root)
        if detected is None:
            return CoverageCollectionResult(
                report=None,
                runner=None,
                warnings=(
                    "coverage_runner_not_detected: no supported JS/TS test runner "
                    "(vitest, jest, bun, c8, node --test) detected in repository",
                ),
            )
        selected = detected.name

    with tempfile.TemporaryDirectory(prefix="py-c8-cov-run-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        reports_dir = tmp_path / "reports"
        v8_dir = tmp_path / "v8"
        reports_dir.mkdir(parents=True, exist_ok=True)
        v8_dir.mkdir(parents=True, exist_ok=True)

        cmd, env, build_err = _build_runner_invocation(
            root,
            selected,
            reports_dir=reports_dir,
            v8_dir=v8_dir,
        )
        if cmd is None or build_err is not None:
            return CoverageCollectionResult(
                report=None,
                runner=selected,
                warnings=(build_err or f"coverage_runner_missing: {selected}",),
            )

        try:
            proc = subprocess.run(
                cmd,
                cwd=str(root),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return CoverageCollectionResult(
                report=None,
                runner=selected,
                command=tuple(cmd),
                returncode=None,
                timed_out=True,
                warnings=(
                    f"coverage_runner_timeout: {selected} timed out after {timeout_seconds:g}s",
                ),
            )
        except OSError as exc:
            return CoverageCollectionResult(
                report=None,
                runner=selected,
                command=tuple(cmd),
                returncode=None,
                warnings=(f"coverage_runner_error: failed to start {selected}: {exc}",),
            )

        if proc.returncode != 0:
            preview = _tail_preview(proc.stdout, proc.stderr)
            detail = f": {preview}" if preview else ""
            return CoverageCollectionResult(
                report=None,
                runner=selected,
                command=tuple(cmd),
                returncode=proc.returncode,
                warnings=(
                    f"coverage_runner_failed: {selected} exited with status {proc.returncode}{detail}",
                ),
            )

        collected = _load_collected_temp_coverage(
            repo_root=root,
            reports_dir=reports_dir,
            v8_dir=v8_dir,
        )
        if collected is None or not collected.files:
            return CoverageCollectionResult(
                report=None,
                runner=selected,
                command=tuple(cmd),
                returncode=proc.returncode,
                warnings=(
                    f"coverage_runner_no_output: {selected} exited 0 but produced no coverage data",
                ),
            )

        collected.artifacts = (f"<{selected} coverage>",)
        collected.recompute_summary()
        return CoverageCollectionResult(
            report=collected,
            runner=selected,
            command=tuple(cmd),
            returncode=proc.returncode,
            warnings=(),
        )
