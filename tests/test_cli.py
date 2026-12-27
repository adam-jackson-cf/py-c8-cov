"""CLI tests for py-c8-cov (report, merge, analyze, and python -m py_c8_cov)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from py_c8_cov.cli import main


def test_cli_version() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "py_c8_cov", "--version"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "py-c8-cov" in proc.stdout


def test_cli_report_merge_analyze(tmp_path: Path, capsys: object) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.ts").write_text("export function a() { return 1; }\n", encoding="utf-8")
    (tmp_path / "src" / "b.ts").write_text("export function b() { return 2; }\n", encoding="utf-8")
    (tmp_path / "src" / "a.test.ts").write_text("import { a } from './a';\na();\n", encoding="utf-8")

    lcov1 = tmp_path / "cov1.info"
    lcov1.write_text("SF:src/a.ts\nDA:1,1\nDA:2,0\nend_of_record\n", encoding="utf-8")
    lcov2 = tmp_path / "cov2.info"
    lcov2.write_text("SF:src/a.ts\nDA:1,1\nDA:2,3\nend_of_record\n", encoding="utf-8")

    # report --istanbul-summary
    out_summary = tmp_path / "out-summary.json"
    rc = main(["report", str(lcov1), "--istanbul-summary", "-o", str(out_summary)])
    assert rc == 0
    summary = json.loads(out_summary.read_text(encoding="utf-8"))
    assert summary["total"]["lines"]["pct"] == 50.0

    # merge --lcov
    out_lcov = tmp_path / "merged.info"
    rc = main(["merge", str(lcov1), str(lcov2), "--lcov", "-o", str(out_lcov)])
    assert rc == 0
    assert "LH:2" in out_lcov.read_text(encoding="utf-8")

    # analyze --json with explicit artifact (hybrid mode; b.ts must be unmeasured, NOT 0%)
    out_enaible = tmp_path / "enaible.json"
    rc = main(["analyze", str(tmp_path), "--artifact", str(lcov1), "--json", "-o", str(out_enaible)])
    assert rc == 0
    data = json.loads(out_enaible.read_text(encoding="utf-8"))
    assert data["mode"] == "hybrid"
    by_path = {f["path"]: f for f in data["files"]}
    assert by_path["src/a.ts"]["status"] == "measured"
    assert by_path["src/a.ts"]["coverage_pct"] == 50.0
    assert by_path["src/b.ts"]["status"] == "unmeasured"
    assert by_path["src/b.ts"]["coverage_pct"] is None

    # Missing path returns exit code 2
    assert main(["report", str(tmp_path / "does-not-exist.info")]) == 2
