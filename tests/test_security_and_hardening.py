"""Security, containment, and malformed-input regression tests (v0.1.1 audit items 1-4)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from py_c8_cov import (
    IstanbulFileData,
    SourceMapV3,
    WorkspaceResolver,
    analyze_repository,
    classify_ts_js_file,
    discover_coverage_artifacts,
    normalize_coverage_path,
    parse_istanbul_json,
    parse_lcov,
    parse_lcov_text,
    parse_v8_coverage,
    to_enaible_json,
)
from py_c8_cov.resolver import compute_static_reachability
from py_c8_cov.v8_engine import _source_from_cache_entry
from py_c8_cov.v8_merge import (
    RangeTree,
    V8FunctionCov,
    V8ProcessCov,
    V8RangeCov,
    V8ScriptCov,
    _merge_range_trees,
    merge_process_covs,
    merge_script_covs,
    parse_raw_v8_process_cov,
)

# --- Item 1: Istanbul JSON hardening ---


def test_istanbul_malformed_types_booleans_null_infinity_and_bom(tmp_path: Path) -> None:
    """Reject non-dict maps/locs, booleans, null, Infinity, <=0 lines, and handle UTF-8 BOM."""
    # Raw JSON text including Infinity (valid in Python's json.loads) and UTF-8 BOM
    raw_json = """\ufeff{
      "src/good.ts": {
        "path": "src/good.ts",
        "statementMap": {
          "0": {"start": {"line": 1, "column": 0}, "end": {"line": 1, "column": 10}},
          "1": {"start": {"line": true, "column": 0}, "end": {"line": 1, "column": 5}},
          "2": {"start": {"line": 0, "column": 0}, "end": {"line": 0, "column": 5}},
          "3": {"start": {"line": -4, "column": 0}, "end": {"line": -4, "column": 5}},
          "4": "not-a-dict",
          "5": {"start": {"line": 2, "column": 0}, "end": {"line": 2, "column": 10}},
          "6": {"start": {"line": 3, "column": 0}, "end": {"line": 3, "column": 10}},
          "7": {"start": {"line": 4, "column": 0}, "end": {"line": 4, "column": 10}}
        },
        "s": {
          "0": 3,
          "1": 1,
          "2": 1,
          "3": 1,
          "4": 1,
          "5": null,
          "6": true,
          "7": Infinity
        },
        "fnMap": {
          "0": {"name": "okFn", "line": 1, "loc": "not-a-dict"},
          "1": "malformed-fn-meta"
        },
        "f": {
          "0": 2,
          "1": null,
          "2": true,
          "3": Infinity
        },
        "branchMap": {
          "0": {"line": 1, "loc": {"start": {"line": 1, "column": 0}, "end": {"line": 1, "column": 5}}},
          "1": "malformed-branch-meta"
        },
        "b": {
          "0": [1, null, true, Infinity, 0],
          "1": "not-a-list"
        }
      },
      "src/bad_maps.ts": {
        "path": "src/bad_maps.ts",
        "statementMap": {
          "0": {"start": {"line": 5, "column": 0}, "end": {"line": 5, "column": 5}}
        },
        "s": {"0": 1},
        "fnMap": "not-a-dict",
        "f": ["not-a-dict"],
        "branchMap": 123,
        "b": "not-a-dict"
      }
    }"""
    p = tmp_path / "coverage-final.json"
    p.write_text(raw_json, encoding="utf-8")

    rep = parse_istanbul_json(p)
    assert "src/good.ts" in rep.files
    fc = rep.files["src/good.ts"]
    # Only statement "0" (line 1, hits 3) is valid; bool/null/Infinity/line<=0/non-dict skipped
    assert fc.line_hits == {1: 3}
    assert fc.lines_total == 1
    assert fc.lines_covered == 1
    assert fc.functions_total == 1
    assert fc.functions_covered == 1
    # Branch "0" retains only valid int counts [1, 0]
    assert fc.branches_total == 2
    assert fc.branches_covered == 1

    # Non-dict fnMap/f/branchMap/b do not crash with AttributeError
    assert "src/bad_maps.ts" in rep.files
    assert rep.files["src/bad_maps.ts"].line_hits == {5: 1}


def test_istanbul_summary_rejects_booleans_and_infinity(tmp_path: Path) -> None:
    raw_summary = """\ufeff{
      "total": {"lines": {"total": 10, "covered": 5, "skipped": 0, "pct": 50}},
      "src/valid.ts": {
        "lines": {"total": 4, "covered": 2, "skipped": 0, "pct": 50},
        "statements": {"total": 4, "covered": 2, "skipped": 0, "pct": 50},
        "functions": {"total": true, "covered": false},
        "branches": "not-a-dict"
      },
      "src/bool_lines.ts": {
        "lines": {"total": true, "covered": true}
      },
      "src/inf_lines.ts": {
        "lines": {"total": Infinity, "covered": 1}
      }
    }"""
    p = tmp_path / "coverage-summary.json"
    p.write_text(raw_summary, encoding="utf-8")

    rep = parse_istanbul_json(p)
    assert list(rep.files.keys()) == ["src/valid.ts"]
    fc = rep.files["src/valid.ts"]
    assert (fc.lines_covered, fc.lines_total) == (2, 4)
    assert (fc.functions_covered, fc.functions_total) == (0, 0)
    assert (fc.branches_covered, fc.branches_total) == (0, 0)


def test_istanbul_file_data_get_line_coverage_rejects_bool_and_non_pos() -> None:
    data = IstanbulFileData(
        path="src/x.ts",
        statement_map={
            "0": {"start": {"line": True, "column": 0}},
            "1": {"start": {"line": 0, "column": 0}},
            "2": {"start": {"line": -1, "column": 0}},
            "3": {"start": {"line": 10, "column": 0}},
            "4": {"start": {"line": 11, "column": 0}},
        },
        s={"0": 1, "1": 1, "2": 1, "3": True, "4": 2},
    )
    assert data.get_line_coverage() == {11: 2}


# --- Item 2: Strict source_root containment & V8 DoS/malformed-input hardening ---


def test_v8_strict_source_root_containment_blocks_outside_and_symlinks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    outside = tmp_path / "outside"
    repo.mkdir()
    outside.mkdir()

    secret_js = outside / "secret.js"
    secret_js.write_text("export const secret = 'TOP_SECRET';\n", encoding="utf-8")

    secret_map = outside / "secret.js.map"
    secret_map.write_text(
        json.dumps(
            {
                "version": 3,
                "sources": ["secret_orig.ts"],
                "mappings": "AAAA",
            }
        ),
        encoding="utf-8",
    )
    (outside / "secret_orig.ts").write_text("export const orig = 'SECRET_ORIG';\n", encoding="utf-8")

    # 1. Symlink inside repo pointing to outside secret.js
    symlink_js = repo / "escaped.js"
    symlink_js.symlink_to(secret_js)

    # 2. Legit JS inside repo whose sourceMappingURL points outside repo via ..
    tricky_map_js = repo / "tricky_map.js"
    tricky_map_js.write_text(
        "export const x = 1;\n//# sourceMappingURL=../outside/secret.js.map\n",
        encoding="utf-8",
    )

    # 3. Legit JS inside repo with an in-repo .map whose sources[0] traverses outside repo
    (repo / "tricky_src.js.map").write_text(
        json.dumps(
            {
                "version": 3,
                "sources": ["../outside/secret_orig.ts"],
                "mappings": "AAAA",
            }
        ),
        encoding="utf-8",
    )
    tricky_src_js = repo / "tricky_src.js"
    tricky_src_js.write_text(
        "export const y = 2;\n//# sourceMappingURL=tricky_src.js.map\n",
        encoding="utf-8",
    )

    v8_json = repo / "coverage.json"
    v8_json.write_text(
        json.dumps(
            {
                "result": [
                    {
                        "scriptId": "1",
                        "url": secret_js.as_uri(),
                        "functions": [
                            {"functionName": "", "isBlockCoverage": True, "ranges": [{"startOffset": 0, "endOffset": 30, "count": 1}]}
                        ],
                    },
                    {
                        "scriptId": "2",
                        "url": symlink_js.as_uri(),
                        "functions": [
                            {"functionName": "", "isBlockCoverage": True, "ranges": [{"startOffset": 0, "endOffset": 30, "count": 1}]}
                        ],
                    },
                    {
                        "scriptId": "3",
                        "url": tricky_map_js.as_uri(),
                        "functions": [
                            {"functionName": "", "isBlockCoverage": True, "ranges": [{"startOffset": 0, "endOffset": 19, "count": 1}]}
                        ],
                    },
                    {
                        "scriptId": "4",
                        "url": tricky_src_js.as_uri(),
                        "functions": [
                            {"functionName": "", "isBlockCoverage": True, "ranges": [{"startOffset": 0, "endOffset": 19, "count": 1}]}
                        ],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    rep = parse_v8_coverage(v8_json, source_root=repo)
    # Direct outside path and symlink escape must NOT be read or reported
    assert not any("secret" in p for p in rep.files)
    assert "escaped.js" not in rep.files
    # tricky_map.js had its external ../outside/secret.js.map blocked, so it stays as tricky_map.js (not remapped to outside)
    assert "tricky_map.js" in rep.files
    # tricky_src.js had its ../outside/secret_orig.ts read blocked (PermissionError caught), so outside file is never read
    assert "tricky_src.js" not in rep.files


def test_v8_cache_entry_caps_huge_line_lengths() -> None:
    data, fake = _source_from_cache_entry(
        {"data": {"version": 3, "sources": ["a.ts"], "mappings": "AAAA"}, "lineLengths": [10_000_000_000]}
    )
    assert data is not None
    assert fake is None

    # Boolean / negative / Infinity lengths also rejected safely
    _, fake_bool = _source_from_cache_entry({"data": {}, "lineLengths": [True]})
    assert fake_bool is None
    _, fake_inf = _source_from_cache_entry({"data": {}, "lineLengths": [float("inf")]})
    assert fake_inf is None

    # Normal small lineLengths still works
    _, fake_ok = _source_from_cache_entry({"data": {}, "lineLengths": [3, 2]})
    assert fake_ok == "...\n..\n"


def test_sourcemap_indexed_non_dict_sections_and_v8_infinity() -> None:
    sm = SourceMapV3(
        {
            "version": 3,
            "sections": [
                "not-a-dict",
                None,
                {"offset": "bad", "map": {"version": 3, "sources": ["a.ts"], "mappings": "AAAA"}},
                {"offset": {"line": float("inf"), "column": True}, "map": {"version": 3, "sources": ["b.ts"], "mappings": "AAAA"}},
            ],
        }
    )
    pos = sm.original_position_for(1, 0)
    assert pos.source in ("a.ts", "b.ts")

    # Infinity / bool in V8 ranges must not raise OverflowError
    pcov = parse_raw_v8_process_cov(
        {
            "result": [
                {
                    "scriptId": "1",
                    "url": "file:///app/x.js",
                    "functions": [
                        {
                            "functionName": "f",
                            "isBlockCoverage": True,
                            "ranges": [
                                {"startOffset": 0, "endOffset": float("inf"), "count": 1},
                                {"startOffset": 0, "endOffset": 10, "count": True},
                                {"startOffset": 0, "endOffset": 10, "count": 2},
                            ],
                        }
                    ],
                }
            ]
        }
    )
    assert len(pcov.result) == 1
    assert len(pcov.result[0].functions[0].ranges) == 1
    assert pcov.result[0].functions[0].ranges[0].count == 2


def test_parse_v8_single_corrupt_or_non_v8_file_raises_value_error(tmp_path: Path) -> None:
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ValueError, match="Corrupt V8 coverage JSON"):
        parse_v8_coverage(corrupt)

    non_v8 = tmp_path / "not_v8.json"
    non_v8.write_text('{"foo": "bar"}', encoding="utf-8")
    with pytest.raises(ValueError, match="Not a V8 coverage JSON"):
        parse_v8_coverage(non_v8)


# --- Item 3: LCOV UTF-8 BOM & negative hit safety ---


def test_lcov_utf8_bom_and_negative_hit_clamping(tmp_path: Path) -> None:
    lcov_path = tmp_path / "lcov.info"
    lcov_path.write_bytes(
        b"\xef\xbb\xbfSF:src/app.ts\n"
        b"FN:1,run\n"
        b"FNDA:2,run\n"
        b"FNDA:-5,run\n"
        b"DA:1,1\n"
        b"DA:1,-1\n"
        b"DA:2,-3\n"
        b"BRDA:1,0,0,2\n"
        b"BRDA:1,0,0,-2\n"
        b"end_of_record\n"
    )

    rep = parse_lcov(lcov_path)
    assert "src/app.ts" in rep.files
    fc = rep.files["src/app.ts"]
    # Negative DA:1,-1 MUST NOT cancel DA:1,1 back to 0!
    assert fc.line_hits[1] == 1
    assert fc.line_hits[2] == 0
    assert (fc.lines_covered, fc.lines_total) == (1, 2)
    assert fc.function_hits["run"] == (1, 2)
    assert fc.branch_hits[(1, 0, 0)] == 2

    # Also check direct parse_lcov_text with leading BOM
    rep_txt = parse_lcov_text("\ufeffSF:src/bom.ts\nDA:1,1\nend_of_record\n")
    assert "src/bom.ts" in rep_txt.files


# --- Item 4: Path traversal containment & symlink skipping ---


def test_normalize_coverage_path_blocks_traversal_and_symlink_escape(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside.js"
    outside.write_text("export const x = 1;\n", encoding="utf-8")

    # Symlink inside repo escaping to outside.js
    (repo / "escaped.js").symlink_to(outside)

    # /app/../../outside.js must NOT resolve to outside.js or probe outside repo
    res = normalize_coverage_path("/app/../../outside.js", source_root=repo)
    assert res == "/app/../../outside.js"

    res2 = normalize_coverage_path("/github/workspace/../../outside.js", source_root=repo)
    assert res2 == "/github/workspace/../../outside.js"

    # Symlink pointing outside repo must not match as a repo-relative file
    res3 = normalize_coverage_path("/app/escaped.js", source_root=repo)
    assert res3 != "escaped.js"


def test_discover_coverage_artifacts_skips_symlinks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    outside = tmp_path / "outside"
    (repo / "coverage").mkdir(parents=True)
    (outside / "cov_dir").mkdir(parents=True)

    # Real in-repo artifact
    real_lcov = repo / "coverage" / "lcov.info"
    real_lcov.write_text("SF:src/a.ts\nDA:1,1\nend_of_record\n", encoding="utf-8")

    # Symlinked artifact file pointing outside
    out_lcov = outside / "secret.lcov"
    out_lcov.write_text("SF:secret.ts\nDA:1,1\nend_of_record\n", encoding="utf-8")
    (repo / "coverage" / "linked.lcov").symlink_to(out_lcov)

    # Symlinked directory pointing outside
    (outside / "cov_dir" / "lcov.info").write_text("SF:x.ts\nDA:1,1\nend_of_record\n", encoding="utf-8")
    (repo / "linked_cov").symlink_to(outside / "cov_dir", target_is_directory=True)

    discovered = discover_coverage_artifacts(repo)
    assert discovered == [real_lcov.resolve()]


# --- v0.1.2 Round 2 regression tests ---


def test_v8_zero_length_and_inverted_ranges_no_recursion_error() -> None:
    """Zero-length (start==end) or inverted (end<start) ranges across duplicate URLs must not recurse infinitely."""
    payload = {
        "result": [
            {
                "scriptId": "1",
                "url": "file:///app/dup.js",
                "functions": [
                    {
                        "functionName": "fn",
                        "isBlockCoverage": True,
                        "ranges": [
                            {"startOffset": 0, "endOffset": 50, "count": 1},
                            {"startOffset": 10, "endOffset": 10, "count": 0},
                            {"startOffset": 30, "endOffset": 20, "count": 0},
                        ],
                    }
                ],
            },
            {
                "scriptId": "2",
                "url": "file:///app/dup.js",
                "functions": [
                    {
                        "functionName": "fn",
                        "isBlockCoverage": True,
                        "ranges": [
                            {"startOffset": 0, "endOffset": 50, "count": 1},
                            {"startOffset": 10, "endOffset": 10, "count": 0},
                            {"startOffset": 25, "endOffset": 15, "count": 0},
                        ],
                    }
                ],
            },
        ]
    }
    pcov = parse_raw_v8_process_cov(payload)
    merged = merge_process_covs([pcov])
    assert len(merged.result) == 1
    ranges = merged.result[0].functions[0].ranges
    assert [(r.start_offset, r.end_offset, r.count) for r in ranges] == [(0, 50, 2)]

    # Direct RangeTree / merge_process_covs defense-in-depth with degenerate child nodes
    t1 = RangeTree(0, 50, 1, [RangeTree(10, 10, -1, [])])
    t2 = RangeTree(0, 50, 1, [RangeTree(10, 10, -1, [])])
    merged_tree = _merge_range_trees([t1, t2])
    assert (merged_tree.start, merged_tree.end, merged_tree.delta) == (0, 50, 2)

    p_direct = V8ProcessCov(
        result=[
            V8ScriptCov(
                script_id="1",
                url="/app/x.js",
                functions=[
                    V8FunctionCov("f", [V8RangeCov(0, 20, 1), V8RangeCov(5, 5, 0)], True),
                ],
            ),
            V8ScriptCov(
                script_id="2",
                url="/app/x.js",
                functions=[
                    V8FunctionCov("f", [V8RangeCov(0, 20, 1), V8RangeCov(5, 5, 0)], True),
                ],
            ),
        ]
    )
    merged_direct = merge_process_covs([p_direct])
    assert merged_direct.result[0].functions[0].ranges[0].count == 2


def test_sourcemap_v3_indexed_oom_line_cap_and_depth_limit() -> None:
    """Reject huge section offset.line (OOM DoS) and deep section nesting (RecursionError)."""
    with pytest.raises(ValueError, match="exceeds maximum"):
        SourceMapV3(
            {
                "version": 3,
                "sections": [
                    {
                        "offset": {"line": 1_000_000_000, "column": 0},
                        "map": {"version": 3, "sources": ["a.ts"], "mappings": "AAAA"},
                    }
                ],
            }
        )

    # Build 25-deep nested sections (> MAX_SOURCEMAP_SECTION_DEPTH=16)
    nested: dict[str, object] = {"version": 3, "sources": ["leaf.ts"], "mappings": "AAAA"}
    for _ in range(25):
        nested = {"version": 3, "sections": [{"offset": {"line": 0, "column": 0}, "map": nested}]}
    with pytest.raises(ValueError, match="nesting exceeds maximum depth"):
        SourceMapV3(nested)


def test_istanbul_duplicate_file_merge_with_malformed_locs(tmp_path: Path) -> None:
    """Duplicate normalized file entries with missing/malformed loc/decl must not raise KeyError/TypeError."""
    payload = {
        "/github/workspace/src/dup.ts": {
            "path": "/github/workspace/src/dup.ts",
            "statementMap": {
                "0": {"start": {"line": 1, "column": 0}, "end": {"line": 1, "column": 5}},
                "1": {"broken": True},
            },
            "s": {"0": 1, "1": 1},
            "fnMap": {
                "0": {"name": "noLocOrDecl"},
            },
            "f": {"0": 1},
            "branchMap": {"0": {"bad": True}},
            "b": {"0": [1]},
        },
        "/app/src/dup.ts": {
            "path": "/app/src/dup.ts",
            "statementMap": {
                "0": {"start": {"line": 1, "column": 0}, "end": {"line": 1, "column": 5}},
                "1": {"start": "not-a-dict"},
            },
            "s": {"0": 2, "1": 1},
            "fnMap": {
                "0": {"name": "malformedDecl", "decl": "bad"},
            },
            "f": {"0": 3},
            "branchMap": {"0": {"locations": ["not-a-loc"]}},
            "b": {"0": [2]},
        },
    }
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "dup.ts").write_text("export const x = 1;\n", encoding="utf-8")
    p = tmp_path / "coverage-final.json"
    p.write_text(json.dumps(payload), encoding="utf-8")

    rep = parse_istanbul_json(p, source_root=tmp_path)
    assert "src/dup.ts" in rep.files
    assert rep.files["src/dup.ts"].line_hits == {1: 3}


def test_parse_v8_directory_skips_symlinked_json_files(tmp_path: Path) -> None:
    """Symlinked .json files inside a NODE_V8_COVERAGE directory must be skipped."""
    repo = tmp_path / "repo"
    outside = tmp_path / "outside"
    v8_dir = repo / "v8_cov"
    repo.mkdir()
    outside.mkdir()
    v8_dir.mkdir()

    real_js = repo / "real.js"
    real_js.write_text("export const a = 1;\n", encoding="utf-8")
    other_js = repo / "other.js"
    other_js.write_text("export const b = 2;\n", encoding="utf-8")

    # Real coverage JSON in v8_dir
    (v8_dir / "coverage-real.json").write_text(
        json.dumps(
            {
                "result": [
                    {
                        "scriptId": "1",
                        "url": real_js.as_uri(),
                        "functions": [
                            {"functionName": "", "isBlockCoverage": True, "ranges": [{"startOffset": 0, "endOffset": 19, "count": 1}]}
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    # Symlinked coverage JSON pointing outside v8_dir / repo
    outside_cov = outside / "coverage-outside.json"
    outside_cov.write_text(
        json.dumps(
            {
                "result": [
                    {
                        "scriptId": "2",
                        "url": other_js.as_uri(),
                        "functions": [
                            {"functionName": "", "isBlockCoverage": True, "ranges": [{"startOffset": 0, "endOffset": 19, "count": 1}]}
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (v8_dir / "coverage-symlink.json").symlink_to(outside_cov)

    rep = parse_v8_coverage(v8_dir, source_root=repo)
    assert list(rep.files.keys()) == ["real.js"]
    assert "other.js" not in rep.files


def test_merge_script_covs_drops_empty_and_degenerate_ranges() -> None:
    """Direct merge_script_covs callers with only-degenerate or leading (0, 0) spans must not IndexError or mis-key."""
    # Single script with one degenerate-only function and one valid function
    single = merge_script_covs(
        [
            V8ScriptCov(
                script_id="1",
                url="/app/a.js",
                functions=[
                    V8FunctionCov("empty_fn", [V8RangeCov(0, 0, 1), V8RangeCov(5, 2, 0)], True),
                    V8FunctionCov("valid_fn", [V8RangeCov(0, 0, 1), V8RangeCov(10, 40, 2)], True),
                ],
            )
        ]
    )
    assert [f.function_name for f in single.functions] == ["valid_fn"]
    assert [(r.start_offset, r.end_offset, r.count) for r in single.functions[0].ranges] == [
        (10, 40, 2)
    ]

    # Multiple scripts where one has leading (0, 0) degenerate span before its real (10, 40) root
    multi = merge_script_covs(
        [
            V8ScriptCov(
                script_id="1",
                url="/app/b.js",
                functions=[
                    V8FunctionCov("dead", [V8RangeCov(0, 0, 1)], True),
                    V8FunctionCov("fn", [V8RangeCov(0, 0, 0), V8RangeCov(10, 40, 1)], True),
                ],
            ),
            V8ScriptCov(
                script_id="2",
                url="/app/b.js",
                functions=[
                    V8FunctionCov("fn", [V8RangeCov(10, 40, 3)], True),
                ],
            ),
        ]
    )
    assert [f.function_name for f in multi.functions] == ["fn"]
    assert [(r.start_offset, r.end_offset, r.count) for r in multi.functions[0].ranges] == [
        (10, 40, 4)
    ]


# --- v0.1.4 WorkspaceResolver containment & manifest allowlist tests ---


def test_workspace_resolver_blocks_tsconfig_extends_traversal_and_symlinks(tmp_path: Path) -> None:
    """tsconfig.json extending ../outside_tsconfig.json or symlinked configs must never be read."""
    repo = tmp_path / "repo"
    outside = tmp_path / "outside"
    (repo / "src").mkdir(parents=True)
    outside.mkdir()

    # Outside tsconfig with path alias that must NEVER be loaded
    outside_ts = outside / "outside_tsconfig.json"
    outside_ts.write_text(
        json.dumps(
            {
                "compilerOptions": {
                    "baseUrl": ".",
                    "paths": {"@leaked/*": ["../repo/src/*"]},
                }
            }
        ),
        encoding="utf-8",
    )

    # Repo tsconfig attempting traversal via `extends`
    (repo / "tsconfig.json").write_text(
        json.dumps(
            {
                "extends": "../outside/outside_tsconfig.json",
                "compilerOptions": {
                    "paths": {"@safe/*": ["src/*"]},
                },
            }
        ),
        encoding="utf-8",
    )

    # Symlinked package dir & symlinked package.json pointing outside
    outside_pkg_dir = outside / "ext_pkg"
    outside_pkg_dir.mkdir()
    (outside_pkg_dir / "package.json").write_text(
        json.dumps({"name": "@leaked/pkg", "main": "./index.ts"}),
        encoding="utf-8",
    )
    (repo / "packages").mkdir()
    (repo / "packages" / "escaped_dir").symlink_to(outside_pkg_dir, target_is_directory=True)
    (repo / "packages" / "sym_pkg").mkdir()
    (repo / "packages" / "sym_pkg" / "package.json").symlink_to(outside_pkg_dir / "package.json")

    # Root package.json with traversal workspace glob
    (repo / "package.json").write_text(
        json.dumps({"name": "root", "workspaces": ["../outside/*", "packages/*"]}),
        encoding="utf-8",
    )

    (repo / "src" / "target.ts").write_text("export const ok = 1;\n", encoding="utf-8")

    resolver = WorkspaceResolver(repo, {"src/target.ts"})
    # In-repo path alias works
    assert resolver.resolve("src/app.ts", "@safe/target") == "src/target.ts"
    # Outside extends alias was blocked
    assert resolver.resolve("src/app.ts", "@leaked/target") is None
    # Outside/symlinked workspace packages were NOT registered
    assert "@leaked/pkg" not in resolver.packages_by_name
    assert "packages/escaped_dir" not in resolver.packages_by_dir
    assert "packages/sym_pkg" not in resolver.packages_by_dir


def test_workspace_resolver_allowed_config_files_and_no_disk_manifests(tmp_path: Path) -> None:
    """Caller-vetted allowed_config_files and load_disk_manifests=False restrict disk reads strictly."""
    repo = tmp_path / "repo"
    (repo / "packages" / "allowed" / "src").mkdir(parents=True)
    (repo / "packages" / "ignored" / "src").mkdir(parents=True)

    (repo / "tsconfig.json").write_text(
        json.dumps({"compilerOptions": {"paths": {"@root/*": ["packages/allowed/src/*"]}}}),
        encoding="utf-8",
    )
    (repo / "packages" / "allowed" / "package.json").write_text(
        json.dumps({"name": "@scope/allowed", "exports": {".": "./src/index.ts"}}),
        encoding="utf-8",
    )
    (repo / "packages" / "ignored" / "package.json").write_text(
        json.dumps({"name": "@scope/ignored", "exports": {".": "./src/index.ts"}}),
        encoding="utf-8",
    )
    (repo / "packages" / "allowed" / "src" / "index.ts").write_text("export const a = 1;\n", encoding="utf-8")
    (repo / "packages" / "ignored" / "src" / "index.ts").write_text("export const b = 2;\n", encoding="utf-8")

    all_files = {
        "packages/allowed/src/index.ts",
        "packages/ignored/src/index.ts",
    }

    # 1. With allowlist containing only packages/allowed/package.json (NOT ignored, NOT root tsconfig.json)
    vetted = WorkspaceResolver(
        repo,
        all_files,
        allowed_config_files={"packages/allowed/package.json"},
    )
    assert vetted.resolve("app.ts", "@scope/allowed") == "packages/allowed/src/index.ts"
    assert vetted.resolve("app.ts", "@scope/ignored") is None
    assert vetted.resolve("app.ts", "@root/index") is None
    assert "@scope/ignored" not in vetted.packages_by_name

    # 2. With load_disk_manifests=False: zero manifests read, relative resolution still works
    no_disk = WorkspaceResolver(repo, all_files, load_disk_manifests=False)
    assert no_disk.packages_by_name == {}
    assert no_disk.tsconfigs_by_dir == {}
    assert no_disk.resolve("packages/allowed/src/other.ts", "./index") == "packages/allowed/src/index.ts"
    assert no_disk.resolve("app.ts", "@scope/allowed") is None


# --- v0.1.5 upstream parity gaps from enaible-analyzers ---


def test_probe_file_rejects_escaping_relative_specifiers_property(tmp_path: Path) -> None:
    """Invariant: ANY relative specifier climbing above project root must return None, never match a root file."""
    all_files = {
        "index.ts",
        "foo.ts",
        "outside/foo.ts",
        "src/a.ts",
        "src/nested/b.ts",
    }
    resolver = WorkspaceResolver(tmp_path, all_files, load_disk_manifests=False)

    # Property check across importer depths 0..2: climbing (depth + 1) or more levels ALWAYS escapes
    importers_by_depth = [
        ("root.ts", 0),
        ("src/a.ts", 1),
        ("src/nested/b.ts", 2),
    ]
    for importer, depth in importers_by_depth:
        for extra in (1, 2, 3):
            climb = "../" * (depth + extra)
            for tail in ("foo", "outside/foo", "index", ""):
                spec = f"{climb}{tail}" if tail else climb.rstrip("/")
                assert resolver.resolve(importer, spec) is None, (
                    f"Escaping specifier {spec!r} from {importer!r} erroneously resolved!"
                )

    # Legitimate in-repo relative climbs still resolve properly
    assert resolver.resolve("src/a.ts", "../foo") == "foo.ts"
    assert resolver.resolve("src/a.ts", "..") == "index.ts"
    assert resolver.resolve("src/nested/b.ts", "../../outside/foo") == "outside/foo.ts"
    assert resolver.resolve("src/nested/b.ts", "./../../foo") == "foo.ts"
    # Direct _probe_file calls with leading .. or / must always return None
    assert resolver._probe_file("../outside/foo") is None
    assert resolver._probe_file("../../../foo") is None
    assert resolver._probe_file("/outside/foo") is None


def test_jsconfig_and_solution_style_tsconfig_references(tmp_path: Path) -> None:
    """Support jsconfig.json and solution-style tsconfig.json `references` in auto and allowlist modes."""
    # 1. Pure JS repo with jsconfig.json (auto-discovery & allowlist)
    js_repo = tmp_path / "js_repo"
    (js_repo / "src" / "components").mkdir(parents=True)
    (js_repo / "jsconfig.json").write_text(
        json.dumps(
            {
                "compilerOptions": {
                    "baseUrl": "src",
                    "paths": {"@ui/*": ["components/*"]},
                }
            }
        ),
        encoding="utf-8",
    )
    (js_repo / "src" / "components" / "button.js").write_text("export const Button = () => null;\n", encoding="utf-8")
    (js_repo / "src" / "utils.js").write_text("export const u = 1;\n", encoding="utf-8")
    js_files = {"src/components/button.js", "src/utils.js"}

    for allowed in (None, {"jsconfig.json"}):
        res = WorkspaceResolver(js_repo, js_files, allowed_config_files=allowed)
        assert res.resolve("src/app.js", "@ui/button") == "src/components/button.js"
        assert res.resolve("src/app.js", "utils") == "src/utils.js"

    # 2. Solution-style tsconfig.json (`files: []` + `references`), plus out-of-repo reference rejection
    ts_repo = tmp_path / "ts_repo"
    outside = tmp_path / "outside_ref"
    (ts_repo / "src" / "app").mkdir(parents=True)
    (ts_repo / "src" / "node").mkdir(parents=True)
    outside.mkdir()

    (outside / "tsconfig.leak.json").write_text(
        json.dumps({"compilerOptions": {"paths": {"@leak/*": ["../ts_repo/src/app/*"]}}}),
        encoding="utf-8",
    )
    (ts_repo / "tsconfig.json").write_text(
        json.dumps(
            {
                "files": [],
                "references": [
                    {"path": "./tsconfig.app.json"},
                    {"path": "./tsconfig.node.json"},
                    {"path": "../outside_ref/tsconfig.leak.json"},
                ],
            }
        ),
        encoding="utf-8",
    )
    (ts_repo / "tsconfig.app.json").write_text(
        json.dumps(
            {
                "compilerOptions": {
                    "baseUrl": ".",
                    "paths": {"@app/*": ["src/app/*"]},
                }
            }
        ),
        encoding="utf-8",
    )
    (ts_repo / "tsconfig.node.json").write_text(
        json.dumps(
            {
                "compilerOptions": {
                    "baseUrl": ".",
                    "paths": {"@node/*": ["src/node/*"]},
                }
            }
        ),
        encoding="utf-8",
    )
    (ts_repo / "src" / "app" / "main.ts").write_text("export const m = 1;\n", encoding="utf-8")
    (ts_repo / "src" / "node" / "cli.ts").write_text("export const c = 2;\n", encoding="utf-8")
    ts_files = {"src/app/main.ts", "src/node/cli.ts"}

    # Auto-discovery mode
    res_auto = WorkspaceResolver(ts_repo, ts_files)
    assert res_auto.resolve("src/test.ts", "@app/main") == "src/app/main.ts"
    assert res_auto.resolve("src/test.ts", "@node/cli") == "src/node/cli.ts"
    assert res_auto.resolve("src/test.ts", "@leak/main") is None

    # Allowlist mode: vetted references resolve; unvetted references are NOT read
    res_allow = WorkspaceResolver(
        ts_repo,
        ts_files,
        allowed_config_files={"tsconfig.json", "tsconfig.app.json"},
    )
    assert res_allow.resolve("src/test.ts", "@app/main") == "src/app/main.ts"
    assert res_allow.resolve("src/test.ts", "@node/cli") is None
    assert res_allow.resolve("src/test.ts", "@leak/main") is None


def test_hybrid_prod_reexport_transitive_expansion(tmp_path: Path) -> None:
    """Hybrid prod+reexport modules must expand re-exports on transitive hops as well as direct hops."""
    # Direct graph test: test -> entry (prod) -> hybrid (prod + re-exports leaf) -> leaf (prod) -> deep_leaf (prod)
    reach = compute_static_reachability(
        prod_files={"src/entry.ts", "src/hybrid.ts", "src/leaf.ts", "src/deep_leaf.ts"},
        barrel_files=set(),
        test_files={"src/entry.test.ts"},
        file_imports={
            "src/entry.test.ts": ["src/entry.ts"],
            "src/entry.ts": ["src/hybrid.ts"],
            "src/leaf.ts": ["src/deep_leaf.ts"],
        },
        file_reexports={
            "src/hybrid.ts": ["src/leaf.ts"],
        },
        max_transitive_depth=4,
    )
    assert reach["src/entry.ts"][0] == "direct"
    assert reach["src/hybrid.ts"][0] == "transitive"
    assert reach["src/leaf.ts"][0] == "transitive"
    assert reach["src/deep_leaf.ts"][0] == "transitive"
    assert reach["src/leaf.ts"][1] == ("src/entry.test.ts",)

    # End-to-end analyze_repository check with real TS files on disk
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "leaf.ts").write_text("export function leaf() { return 42; }\n", encoding="utf-8")
    (tmp_path / "src" / "hybrid.ts").write_text(
        "export const version = '1.0';\nexport { leaf } from './leaf';\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "entry.ts").write_text(
        "import { version, leaf } from './hybrid';\nexport const run = () => version + leaf();\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "entry.test.ts").write_text(
        "import { run } from './entry';\nrun();\n",
        encoding="utf-8",
    )

    rep = analyze_repository(tmp_path, discover_artifacts=False)
    assert rep.files["src/entry.ts"].reachability == "direct"
    assert rep.files["src/hybrid.ts"].reachability == "transitive"
    assert rep.files["src/leaf.ts"].reachability == "transitive"
    assert rep.files["src/leaf.ts"].linked_tests == ("src/entry.test.ts",)


# --- v0.2.1 silent-cap elimination, structured warnings, and content test detection ---


def test_large_source_file_not_silently_truncated_and_explicit_cap_warns(tmp_path: Path) -> None:
    """Large TS files (>256 KiB) are read completely by default; explicit max_source_bytes emits a warning."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "target.ts").write_text("export const ok = () => 1;\n", encoding="utf-8")
    # Place import after >300 KiB of padding so old 256 KiB cap would have missed it
    padding = "// " + ("x" * 96) + "\n"
    large_test = (padding * 3200) + "import { ok } from './target';\nok();\n"
    assert len(large_test.encode("utf-8")) > 300_000
    (tmp_path / "src" / "big.test.ts").write_text(large_test, encoding="utf-8")

    rep_full = analyze_repository(tmp_path, discover_artifacts=False)
    assert rep_full.files["src/target.ts"].reachability == "direct"
    assert rep_full.warnings == ()

    rep_capped = analyze_repository(
        tmp_path, discover_artifacts=False, max_source_bytes=1024
    )
    assert rep_capped.files["src/target.ts"].reachability == "unreached"
    assert any("source_read_truncated: src/big.test.ts" in w for w in rep_capped.warnings)


def test_workspace_resolver_warns_on_oversized_config_and_extends_depth(tmp_path: Path) -> None:
    """Oversized package.json/tsconfig.json and deep extends chains surface structured warnings."""
    repo = tmp_path / "oversized"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "a.ts").write_text("export const a = 1;\n", encoding="utf-8")
    # Write a >2 MiB package.json so default _MAX_CONFIG_FILE_BYTES triggers
    big_desc = "a" * (2 * 1024 * 1024 + 100)
    (repo / "package.json").write_text(
        json.dumps({"name": "huge", "description": big_desc}), encoding="utf-8"
    )
    # Build a 19-level tsconfig extends chain (> _MAX_TSCONFIG_EXTENDS_DEPTH = 16)
    for i in range(19):
        cfg: dict[str, object] = {}
        if i < 18:
            cfg["extends"] = f"./tsconfig.{i + 1}.json"
        else:
            cfg["compilerOptions"] = {"paths": {"@deep/*": ["src/*"]}}
        name = "tsconfig.json" if i == 0 else f"tsconfig.{i}.json"
        (repo / name).write_text(json.dumps(cfg), encoding="utf-8")

    res = WorkspaceResolver(repo, {"src/a.ts"})
    assert any("config_file_too_large: package.json" in w for w in res.warnings)
    assert any("tsconfig_depth_limit:" in w for w in res.warnings)

    # Warnings also propagate through analyze_repository into to_enaible_json
    rep = analyze_repository(repo, discover_artifacts=False)
    assert any("config_file_too_large: package.json" in w for w in rep.warnings)
    assert any("tsconfig_depth_limit:" in w for w in rep.warnings)
    payload = to_enaible_json(rep)
    assert payload["warnings"] == list(rep.warnings)


def test_discover_coverage_artifacts_probes_beyond_first_two_v8_candidates(tmp_path: Path) -> None:
    """V8 coverage directory discovery must not stop after the first 2 non-V8 coverage-*.json files."""
    v8_dir = tmp_path / "coverage" / "tmp"
    v8_dir.mkdir(parents=True)
    for idx in (1, 2, 3):
        (v8_dir / f"coverage-0{idx}.json").write_text('{"meta": true}', encoding="utf-8")
    (v8_dir / "coverage-04.json").write_text('{"result": []}', encoding="utf-8")

    discovered = discover_coverage_artifacts(tmp_path)
    assert v8_dir.resolve() in discovered


def test_parse_v8_coverage_warns_when_synthetic_source_cap_triggers(tmp_path: Path) -> None:
    """Oversized source-map-cache lineLengths emits an explicit v8_synthetic_source_skipped warning."""
    js_file = tmp_path / "app.js"
    js_file.write_text("export const x = 1;\n", encoding="utf-8")
    v8_json = tmp_path / "cov.json"
    v8_json.write_text(
        json.dumps(
            {
                "result": [
                    {
                        "scriptId": "1",
                        "url": js_file.as_uri(),
                        "functions": [
                            {
                                "functionName": "",
                                "isBlockCoverage": True,
                                "ranges": [{"startOffset": 0, "endOffset": 19, "count": 1}],
                            }
                        ],
                    }
                ],
                "source-map-cache": {
                    js_file.as_uri(): {
                        "data": {
                            "version": 3,
                            "sources": ["app.ts"],
                            "sourcesContent": ["export const x = 1;\n"],
                            "mappings": "AAAA",
                        },
                        "lineLengths": [10_000_000_000],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    rep = parse_v8_coverage(v8_json, source_root=tmp_path)
    assert any("v8_synthetic_source_skipped" in w for w in rep.warnings)
    assert any("v8_synthetic_source_skipped" in w for w in to_enaible_json(rep)["warnings"])


def test_classify_ts_js_file_detects_test_runner_imports_in_unconventional_paths() -> None:
    """Unconventional paths importing vitest/@jest/globals/@playwright/test/node:test/bun:test classify as tests."""
    for imp in (
        "import { describe, it, expect } from 'vitest';\n",
        'import { test, expect } from "@jest/globals";\n',
        "import { test, expect } from '@playwright/test';\n",
        "import test from 'node:test';\n",
        "import { describe, test } from 'bun:test';\n",
        "const { test } = require('node:test');\n",
    ):
        assert classify_ts_js_file("qa/checks/verify.ts", imp) == ("test", "test_runner_import")

    # Type-only imports from vitest must NOT misclassify a production module as a test
    type_only_imp = "import type { TestContext } from 'vitest';\nexport const run = (c: TestContext) => c;\n"
    assert classify_ts_js_file("src/helper.ts", type_only_imp) == ("prod", None)
