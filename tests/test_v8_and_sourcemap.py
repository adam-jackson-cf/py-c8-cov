"""Unit tests for Source Map v3 VLQ, V8 range-tree merging, and V8ToIstanbul conversion."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from py_c8_cov.sourcemap import (
    GREATEST_LOWER_BOUND,
    LEAST_UPPER_BOUND,
    SourceMapV3,
    decode_vlq_segment,
    extract_sourcemap_from_source,
)
from py_c8_cov.v8_engine import V8ToIstanbul, parse_v8_coverage
from py_c8_cov.v8_merge import (
    V8FunctionCov,
    V8ProcessCov,
    V8RangeCov,
    V8ScriptCov,
    merge_process_covs,
)


def _encode_vlq_value(val: int) -> str:
    chars = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    vlq = (-val << 1) | 1 if val < 0 else (val << 1)
    out: list[str] = []
    while True:
        digit = vlq & 0x1F
        vlq >>= 5
        if vlq > 0:
            digit |= 0x20
        out.append(chars[digit])
        if vlq == 0:
            break
    return "".join(out)


def _encode_vlq_segment(values: list[int]) -> str:
    return "".join(_encode_vlq_value(v) for v in values)


def test_vlq_decoding_edge_cases() -> None:
    assert decode_vlq_segment("AAAA") == [0, 0, 0, 0]
    assert decode_vlq_segment("C") == [1]
    assert decode_vlq_segment("D") == [-1]
    assert decode_vlq_segment("gB") == [16]
    assert decode_vlq_segment("hB") == [-16]
    assert decode_vlq_segment(_encode_vlq_segment([0, 0, 123, -45, 7])) == [0, 0, 123, -45, 7]

    with pytest.raises(ValueError, match="Invalid Base64 VLQ"):
        decode_vlq_segment("!")
    with pytest.raises(ValueError, match="Truncated VLQ"):
        decode_vlq_segment("g")


def test_sourcemap_v3_original_and_generated_lookups() -> None:
    # Line 1 col 0 -> src 0 line 1 col 0; Line 1 col 10 -> src 0 line 1 col 12
    # Line 2 col 0 -> src 0 line 5 col 2
    seg1 = _encode_vlq_segment([0, 0, 0, 0])
    seg2 = _encode_vlq_segment([10, 0, 0, 12])
    seg3 = _encode_vlq_segment([0, 0, 4, -10])
    sm = SourceMapV3(
        {
            "version": 3,
            "sources": ["src/app.ts"],
            "names": [],
            "mappings": f"{seg1},{seg2};{seg3}",
        }
    )

    p1 = sm.original_position_for(1, 5, GREATEST_LOWER_BOUND)
    assert (p1.source, p1.line, p1.column) == ("src/app.ts", 1, 0)

    p2 = sm.original_position_for(1, 5, LEAST_UPPER_BOUND)
    assert (p2.source, p2.line, p2.column) == ("src/app.ts", 1, 12)

    p3 = sm.original_position_for(2, 0, GREATEST_LOWER_BOUND)
    assert (p3.source, p3.line, p3.column) == ("src/app.ts", 5, 2)

    g1 = sm.generated_position_for("src/app.ts", 5, 2, GREATEST_LOWER_BOUND)
    assert (g1.line, g1.column) == (2, 0)

    # Indexed (sections) source map
    indexed = SourceMapV3(
        {
            "version": 3,
            "sections": [
                {
                    "offset": {"line": 2, "column": 0},
                    "map": {
                        "version": 3,
                        "sources": ["b.ts"],
                        "names": [],
                        "mappings": seg1,
                    },
                }
            ],
        }
    )
    pi = indexed.original_position_for(3, 0)
    assert (pi.source, pi.line, pi.column) == ("b.ts", 1, 0)


def test_extract_inline_and_external_sourcemap(tmp_path: Path) -> None:
    raw_map = {
        "version": 3,
        "sources": ["orig.ts"],
        "sourcesContent": ["export const x = 1;\n"],
        "mappings": "AAAA",
    }
    b64 = base64.b64encode(json.dumps(raw_map).encode("utf-8")).decode("ascii")
    inline_src = f"export const x = 1;\n//# sourceMappingURL=data:application/json;charset=utf-8;base64,{b64}\n"
    js_path = tmp_path / "dist" / "orig.js"
    js_path.parent.mkdir(parents=True)
    extracted = extract_sourcemap_from_source(inline_src, js_path)
    assert extracted == raw_map

    # External .map file
    (js_path.parent / "orig.js.map").write_text(json.dumps(raw_map), encoding="utf-8")
    ext_src = "export const x = 1;\n//# sourceMappingURL=orig.js.map\n"
    assert extract_sourcemap_from_source(ext_src, js_path) == raw_map


def test_v8_range_tree_merging_across_processes() -> None:
    # Process 1 hits [0,100) count=1 with hole [20,50) count=0
    # Process 2 hits [0,100) count=1 with hole [40,70) count=0
    # Merged: [0,20)=2, [20,40)=1, [40,50)=0, [50,70)=1, [70,100)=2
    p1 = V8ProcessCov(
        result=[
            V8ScriptCov(
                script_id="1",
                url="/app/foo.js",
                functions=[
                    V8FunctionCov(
                        function_name="fn",
                        is_block_coverage=True,
                        ranges=[
                            V8RangeCov(0, 100, 1),
                            V8RangeCov(20, 50, 0),
                        ],
                    )
                ],
            )
        ]
    )
    p2 = V8ProcessCov(
        result=[
            V8ScriptCov(
                script_id="2",
                url="/app/foo.js",
                functions=[
                    V8FunctionCov(
                        function_name="fn",
                        is_block_coverage=True,
                        ranges=[
                            V8RangeCov(0, 100, 1),
                            V8RangeCov(40, 70, 0),
                        ],
                    )
                ],
            )
        ]
    )
    merged = merge_process_covs([p1, p2])
    assert len(merged.result) == 1
    ranges = merged.result[0].functions[0].ranges
    assert [(r.start_offset, r.end_offset, r.count) for r in ranges] == [
        (0, 100, 2),
        (20, 70, 1),
        (40, 50, 0),
    ]


def test_c8_and_istanbul_ignore_directives(tmp_path: Path) -> None:
    src = "\n".join(
        [
            "export function demo(flag) {",
            "  if (flag) {",
            "    /* c8 ignore next */",
            "    return 'ignored-c8-next';",
            "  }",
            "  /* c8 ignore start */",
            "  const a = 1;",
            "  const b = 2;",
            "  /* c8 ignore stop */",
            "  /* istanbul ignore next */",
            "  const c = 3;",
            "  return 'ok';",
            "}",
        ]
    )
    js_file = tmp_path / "demo.js"
    js_file.write_text(src, encoding="utf-8")

    # Mark entire function covered, with uncovered holes over lines 4, 7-8, and 11
    conv = V8ToIstanbul(str(js_file))
    conv.load()
    line4 = conv.cov_sources[0][1].lines[3]
    line7 = conv.cov_sources[0][1].lines[6]
    line8 = conv.cov_sources[0][1].lines[7]
    line11 = conv.cov_sources[0][1].lines[10]

    conv.apply_coverage(
        [
            V8FunctionCov(
                function_name="demo",
                is_block_coverage=True,
                ranges=[
                    V8RangeCov(0, len(src), 1),
                    V8RangeCov(line4.start_col, line4.end_col, 0),
                    V8RangeCov(line7.start_col, line8.end_col, 0),
                    V8RangeCov(line11.start_col, line11.end_col, 0),
                ],
            )
        ]
    )
    ist = conv.to_istanbul()[str(js_file)]
    # All lines should be covered because every uncovered hole is ignored
    assert all(cnt > 0 for cnt in ist.s.values())
    assert all(b[0] > 0 for b in ist.b.values())

    # Test /* istanbul ignore file */
    ignored_file = tmp_path / "ignored.js"
    ignored_file.write_text(
        "/* istanbul ignore file */\nexport function neverCalled() {\n  return 42;\n}\n",
        encoding="utf-8",
    )
    v8_dir = tmp_path / "v8"
    v8_dir.mkdir()
    (v8_dir / "coverage-1.json").write_text(
        json.dumps(
            {
                "result": [
                    {
                        "scriptId": "1",
                        "url": ignored_file.as_uri(),
                        "functions": [
                            {
                                "functionName": "neverCalled",
                                "isBlockCoverage": True,
                                "ranges": [{"startOffset": 0, "endOffset": 75, "count": 0}],
                            }
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    rep = parse_v8_coverage(v8_dir, source_root=tmp_path)
    fc = rep.files["ignored.js"]
    assert fc.lines_covered == fc.lines_total
    assert fc.coverage_pct == 100.0
