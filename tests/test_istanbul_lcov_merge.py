"""Tests for Istanbul JSON, LCOV parsing, multi-report merging, path remapping, and formatters."""

from __future__ import annotations

import json
from pathlib import Path

from py_c8_cov import (
    CoverageReport,
    FileCoverage,
    merge_reports,
    normalize_coverage_path,
    parse_istanbul_json,
    parse_lcov,
    parse_lcov_text,
    to_enaible_json,
    to_istanbul_json,
    to_istanbul_summary_json,
    to_lcov,
    to_text_summary,
)


def test_parse_lcov_and_roundtrip(tmp_path: Path) -> None:
    lcov_text = "\n".join(
        [
            "TN:",
            f"SF:{tmp_path}/src/math.ts",
            "FN:1,add",
            "FN:5,sub",
            "FNDA:3,add",
            "FNDA:0,sub",
            "FNF:2",
            "FNH:1",
            "DA:1,3",
            "DA:2,3",
            "DA:5,0",
            "DA:6,0",
            "LF:4",
            "LH:2",
            "BRDA:2,0,0,3",
            "BRDA:2,0,1,-",
            "BRF:2",
            "BRH:1",
            "end_of_record",
            "",
        ]
    )
    lcov_path = tmp_path / "lcov.info"
    lcov_path.write_text(lcov_text, encoding="utf-8")

    rep = parse_lcov(lcov_path, source_root=tmp_path)
    assert list(rep.files.keys()) == ["src/math.ts"]
    fc = rep.files["src/math.ts"]
    assert fc.status == "measured"
    assert (fc.lines_covered, fc.lines_total) == (2, 4)
    assert (fc.functions_covered, fc.functions_total) == (1, 2)
    assert (fc.branches_covered, fc.branches_total) == (1, 2)
    assert fc.coverage_pct == 50.0

    # Round-trip through to_lcov and parse_lcov_text
    rendered = to_lcov(rep)
    rep2 = parse_lcov_text(rendered)
    fc2 = rep2.files["src/math.ts"]
    assert (fc2.lines_covered, fc2.lines_total) == (2, 4)
    assert (fc2.functions_covered, fc2.functions_total) == (1, 2)
    assert (fc2.branches_covered, fc2.branches_total) == (1, 2)


def test_parse_istanbul_final_and_summary(tmp_path: Path) -> None:
    final_data = {
        "/github/workspace/src/a.ts": {
            "path": "/github/workspace/src/a.ts",
            "statementMap": {
                "0": {"start": {"line": 1, "column": 0}, "end": {"line": 1, "column": 10}},
                "1": {"start": {"line": 2, "column": 0}, "end": {"line": 2, "column": 10}},
                "2": {"start": {"line": 3, "column": 0}, "end": {"line": 3, "column": 10}},
            },
            "s": {"0": 2, "1": 1, "2": 0},
            "fnMap": {
                "0": {
                    "name": "run",
                    "decl": {"start": {"line": 1, "column": 0}, "end": {"line": 3, "column": 1}},
                    "loc": {"start": {"line": 1, "column": 0}, "end": {"line": 3, "column": 1}},
                    "line": 1,
                }
            },
            "f": {"0": 2},
            "branchMap": {
                "0": {
                    "type": "if",
                    "line": 2,
                    "loc": {"start": {"line": 2, "column": 0}, "end": {"line": 3, "column": 1}},
                    "locations": [
                        {"start": {"line": 2, "column": 0}, "end": {"line": 2, "column": 5}},
                        {"start": {"line": 3, "column": 0}, "end": {"line": 3, "column": 5}},
                    ],
                }
            },
            "b": {"0": [1, 0]},
        }
    }
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.ts").write_text("export const a = 1;\n", encoding="utf-8")

    final_path = tmp_path / "coverage-final.json"
    final_path.write_text(json.dumps(final_data), encoding="utf-8")

    rep_final = parse_istanbul_json(final_path, source_root=tmp_path)
    assert "src/a.ts" in rep_final.files
    fc = rep_final.files["src/a.ts"]
    assert (fc.lines_covered, fc.lines_total) == (2, 3)
    assert (fc.branches_covered, fc.branches_total) == (1, 2)
    assert (fc.functions_covered, fc.functions_total) == (1, 1)
    assert fc.coverage_pct == 66.66  # Istanbul truncation semantics

    # Serialize summary JSON and re-parse it
    summary_dict = to_istanbul_summary_json(rep_final)
    assert summary_dict["total"]["lines"]["pct"] == 66.66
    summary_path = tmp_path / "coverage-summary.json"
    summary_path.write_text(json.dumps(summary_dict), encoding="utf-8")

    rep_sum = parse_istanbul_json(summary_path, source_root=tmp_path)
    assert rep_sum.files["src/a.ts"].lines_covered == 2
    assert rep_sum.files["src/a.ts"].lines_total == 3
    assert to_istanbul_json(rep_final)["src/a.ts"]["s"]["0"] == 2


def test_merge_reports_combines_hit_counts() -> None:
    r1 = parse_lcov_text("SF:src/x.ts\nDA:1,1\nDA:2,0\nDA:3,0\nend_of_record\n")
    r2 = parse_lcov_text("SF:src/x.ts\nDA:1,2\nDA:2,4\nDA:3,0\nend_of_record\n")
    merged = merge_reports([r1, r2])
    fc = merged.files["src/x.ts"]
    assert fc.line_hits == {1: 3, 2: 4, 3: 0}
    assert (fc.lines_covered, fc.lines_total) == (2, 3)
    assert fc.coverage_pct == 66.66


def test_ci_docker_path_remapping(tmp_path: Path) -> None:
    (tmp_path / "packages" / "core" / "src").mkdir(parents=True)
    (tmp_path / "packages" / "core" / "src" / "index.ts").write_text("export {};\n", encoding="utf-8")

    assert (
        normalize_coverage_path("/github/workspace/packages/core/src/index.ts", source_root=tmp_path)
        == "packages/core/src/index.ts"
    )
    assert (
        normalize_coverage_path("/app/packages/core/src/index.ts", source_root=tmp_path)
        == "packages/core/src/index.ts"
    )
    assert (
        normalize_coverage_path(
            "/custom/ci/checkout/packages/core/src/index.ts", source_root=tmp_path
        )
        == "packages/core/src/index.ts"
    )
    assert (
        normalize_coverage_path(
            (tmp_path / "packages" / "core" / "src" / "index.ts").as_uri(),
            source_root=tmp_path,
        )
        == "packages/core/src/index.ts"
    )


def test_enaible_json_epistemic_separation() -> None:
    rep = CoverageReport(
        mode="hybrid",
        files={
            "src/measured.ts": FileCoverage(
                path="src/measured.ts",
                status="measured",
                lines_total=10,
                lines_covered=8,
                statements_total=10,
                statements_covered=8,
                coverage_pct=80.0,
                reachability="direct",
                linked_tests=("src/measured.test.ts",),
            ),
            "src/unmeasured.ts": FileCoverage(
                path="src/unmeasured.ts",
                status="unmeasured",
                coverage_pct=None,
                reachability="barrel",
                linked_tests=("src/index.test.ts",),
                classification_reason="no_runtime_coverage",
            ),
            "src/types.d.ts": FileCoverage(
                path="src/types.d.ts",
                status="non_executable",
                coverage_pct=None,
                classification_reason="type_declaration",
            ),
        },
        test_files=("src/measured.test.ts", "src/index.test.ts"),
    )
    payload = to_enaible_json(rep)
    assert payload["tool"] == "py-c8-cov"
    assert payload["language"] == "typescript"
    assert payload["mode"] == "hybrid"
    assert payload["summary"]["files_measured"] == 1
    assert payload["summary"]["files_unmeasured"] == 1
    assert payload["summary"]["files_non_executable"] == 1
    assert payload["summary"]["line_coverage_pct"] == 80.0

    by_path = {f["path"]: f for f in payload["files"]}
    assert by_path["src/measured.ts"]["coverage_pct"] == 80.0
    assert by_path["src/unmeasured.ts"]["status"] == "unmeasured"
    assert by_path["src/unmeasured.ts"]["coverage_pct"] is None
    assert by_path["src/types.d.ts"]["status"] == "non_executable"
    assert by_path["src/types.d.ts"]["coverage_pct"] is None

    summary_txt = to_text_summary(rep)
    assert "1 measured, 1 unmeasured, 1 non-executable" in summary_txt
