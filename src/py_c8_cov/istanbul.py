"""Istanbul JSON (coverage-final.json & coverage-summary.json) parser and merger."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .models import (
    CoverageReport,
    FileCoverage,
    IstanbulFileData,
    nullable_percent,
)
from .paths import normalize_coverage_path


def _is_line_col(obj: Any) -> bool:
    return (
        isinstance(obj, dict)
        and isinstance(obj.get("line"), int)
        and isinstance(obj.get("column"), int)
    )


def _is_loc(obj: Any) -> bool:
    return (
        isinstance(obj, dict)
        and _is_line_col(obj.get("start"))
        and _is_line_col(obj.get("end"))
    )


def _get_loc(obj: Any) -> dict[str, Any] | None:
    if _is_loc(obj):
        return obj  # type: ignore[no-any-return]
    if isinstance(obj, dict) and _is_loc(obj.get("loc")):
        return obj["loc"]  # type: ignore[no-any-return]
    return None


def _key_from_loc(loc: dict[str, Any]) -> str:
    start = loc["start"]
    end = loc["end"]
    return f"{start['line']}|{start['column']}|{end['line']}|{end['column']}"


def _find_nearest_container(
    item: dict[str, Any],
    item_map: dict[str, dict[str, Any]],
) -> str | None:
    item_loc = _get_loc(item)
    if item_loc is None:
        return None
    nearest_key: str | None = None
    container_dist: tuple[int, int, int, int] | None = None
    i_s_line = item_loc["start"]["line"]
    i_s_col = item_loc["start"]["column"]
    i_e_line = item_loc["end"]["line"]
    i_e_col = item_loc["end"]["column"]

    for key, map_item in item_map.items():
        map_loc = _get_loc(map_item)
        if map_loc is None:
            continue
        d0 = i_s_line - map_loc["start"]["line"]
        d1 = i_s_col - map_loc["start"]["column"]
        d2 = map_loc["end"]["line"] - i_e_line
        d3 = map_loc["end"]["column"] - i_e_col
        if d0 < 0 or d2 < 0 or (d0 == 0 and d1 < 0) or (d2 == 0 and d3 < 0):
            continue
        dist = (d0, d1, d2, d3)
        if container_dist is None:
            container_dist = dist
            nearest_key = key
            continue
        closer_before = d0 < container_dist[0] or (
            d0 == container_dist[0] and d1 < container_dist[1]
        )
        closer_after = d2 < container_dist[2] or (
            d2 == container_dist[2] and d3 < container_dist[3]
        )
        if closer_before or closer_after:
            container_dist = dist
            nearest_key = key
    return nearest_key


def _add_int_hits(a: int, b: int) -> int:
    return a + b


def _add_list_hits(a: list[int], b: list[int]) -> list[int]:
    length = max(len(a), len(b))
    return [
        (a[i] if i < len(a) else 0) + (b[i] if i < len(b) else 0)
        for i in range(length)
    ]


def _merge_int_prop(
    a_hits: dict[str, int],
    a_map: dict[str, dict[str, Any]],
    b_hits: dict[str, int],
    b_map: dict[str, dict[str, Any]],
    item_key: Callable[[dict[str, Any]], str],
) -> tuple[dict[str, int], dict[str, dict[str, Any]]]:
    a_items: dict[str, tuple[int, dict[str, Any]]] = {}
    for k, hits in a_hits.items():
        item = a_map.get(k)
        if item is not None:
            a_items[item_key(item)] = (hits, item)
    b_items: dict[str, tuple[int, dict[str, Any]]] = {}
    for k, hits in b_hits.items():
        item = b_map.get(k)
        if item is not None:
            b_items[item_key(item)] = (hits, item)

    merged: dict[str, tuple[int, dict[str, Any]]] = {}
    for loc_key, (a_val, a_item) in a_items.items():
        b_entry = b_items.get(loc_key)
        if b_entry is not None:
            merged[loc_key] = (_add_int_hits(a_val, b_entry[0]), a_item)
        else:
            container = _find_nearest_container(a_item, b_map)
            if container is not None and container in b_hits:
                merged[loc_key] = (_add_int_hits(a_val, b_hits[container]), a_item)
            else:
                merged[loc_key] = (a_val, a_item)

    for loc_key, (b_val, b_item) in b_items.items():
        if loc_key in merged:
            continue
        container = _find_nearest_container(b_item, a_map)
        if container is not None and container in a_hits:
            merged[loc_key] = (_add_int_hits(b_val, a_hits[container]), b_item)
        else:
            merged[loc_key] = (b_val, b_item)

    out_hits: dict[str, int] = {}
    out_map: dict[str, dict[str, Any]] = {}
    for idx, (val, item) in enumerate(merged.values()):
        key = str(idx)
        out_hits[key] = val
        out_map[key] = item
    return (out_hits, out_map)


def _merge_branch_prop(
    a_hits: dict[str, list[int]],
    a_map: dict[str, dict[str, Any]],
    b_hits: dict[str, list[int]],
    b_map: dict[str, dict[str, Any]],
) -> tuple[dict[str, list[int]], dict[str, dict[str, Any]]]:
    def key_fn(item: dict[str, Any]) -> str:
        locs = item.get("locations")
        if isinstance(locs, list) and locs and _is_loc(locs[0]):
            return _key_from_loc(locs[0])
        loc = _get_loc(item)
        if loc is not None:
            return _key_from_loc(loc)
        return json.dumps(item, sort_keys=True)

    a_items: dict[str, tuple[list[int], dict[str, Any]]] = {}
    for k, hits in a_hits.items():
        item = a_map.get(k)
        if item is not None:
            a_items[key_fn(item)] = (list(hits), item)
    b_items: dict[str, tuple[list[int], dict[str, Any]]] = {}
    for k, hits in b_hits.items():
        item = b_map.get(k)
        if item is not None:
            b_items[key_fn(item)] = (list(hits), item)

    merged: dict[str, tuple[list[int], dict[str, Any]]] = {}
    for loc_key, (a_val, a_item) in a_items.items():
        b_entry = b_items.get(loc_key)
        if b_entry is not None:
            merged[loc_key] = (_add_list_hits(a_val, b_entry[0]), a_item)
        else:
            container = _find_nearest_container(a_item, b_map)
            if container is not None and container in b_hits:
                merged[loc_key] = (_add_list_hits(a_val, b_hits[container]), a_item)
            else:
                merged[loc_key] = (a_val, a_item)

    for loc_key, (b_val, b_item) in b_items.items():
        if loc_key in merged:
            continue
        container = _find_nearest_container(b_item, a_map)
        if container is not None and container in a_hits:
            merged[loc_key] = (_add_list_hits(b_val, a_hits[container]), b_item)
        else:
            merged[loc_key] = (b_val, b_item)

    out_hits: dict[str, list[int]] = {}
    out_map: dict[str, dict[str, Any]] = {}
    for idx, (val, item) in enumerate(merged.values()):
        key = str(idx)
        out_hits[key] = val
        out_map[key] = item
    return (out_hits, out_map)


def merge_istanbul_file_data(
    a: IstanbulFileData,
    b: IstanbulFileData,
) -> IstanbulFileData:
    """Merge two IstanbulFileData objects for the same file (matching istanbul-lib-coverage)."""
    if b.all:
        return a
    if a.all:
        return b

    s_hits, s_map = _merge_int_prop(
        a.s, a.statement_map, b.s, b.statement_map, _key_from_loc
    )
    f_hits, f_map = _merge_int_prop(
        a.f,
        a.fn_map,
        b.f,
        b.fn_map,
        lambda item: _key_from_loc(item["loc"]) if _is_loc(item.get("loc")) else _key_from_loc(item["decl"]),
    )
    b_hits, b_map = _merge_branch_prop(a.b, a.branch_map, b.b, b.branch_map)

    return IstanbulFileData(
        path=a.path,
        statement_map=s_map,
        s=s_hits,
        fn_map=f_map,
        f=f_hits,
        branch_map=b_map,
        b=b_hits,
        all=False,
    )


def file_coverage_from_istanbul_data(data: IstanbulFileData) -> FileCoverage:
    """Build a normalized FileCoverage from IstanbulFileData."""
    line_hits = data.get_line_coverage()
    fn_hits: dict[str, tuple[int, int]] = {}
    for fn_id, count in data.f.items():
        meta = data.fn_map.get(fn_id) or {}
        name = str(meta.get("name") or f"(anonymous_{fn_id})")
        line_no = int(meta.get("line") or (meta.get("loc", {}).get("start", {}).get("line", 0)))
        key = f"{line_no}:{name}"
        prev = fn_hits.get(key)
        if prev is None:
            fn_hits[key] = (line_no, count)
        else:
            fn_hits[key] = (line_no, prev[1] + count)

    branch_hits: dict[tuple[int, int, int], int] = {}
    for br_id, counts in data.b.items():
        meta = data.branch_map.get(br_id) or {}
        line_no = int(meta.get("line") or (meta.get("loc", {}).get("start", {}).get("line", 0)))
        block_num = int(br_id) if br_id.isdigit() else 0
        for branch_idx, cnt in enumerate(counts):
            branch_hits[(line_no, block_num, branch_idx)] = cnt

    fc = FileCoverage(
        path=data.path,
        status="measured",
        line_hits=line_hits,
        branch_hits=branch_hits,
        function_hits=fn_hits,
        istanbul_data=data,
    )
    fc.recompute_from_maps()
    return fc


def _is_summary_entry(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    lines = entry.get("lines")
    return isinstance(lines, dict) and "total" in lines and "covered" in lines


def _is_final_entry(entry: Any) -> bool:
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("statementMap"), dict)
        and isinstance(entry.get("s"), dict)
    )


def parse_istanbul_json(
    path: Path | str,
    *,
    source_root: Path | None = None,
) -> CoverageReport:
    """Parse an Istanbul coverage-final.json or coverage-summary.json file."""
    file_path = Path(path)
    raw = json.loads(file_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in Istanbul report: {file_path}")

    files: dict[str, FileCoverage] = {}
    for key, entry in raw.items():
        if key == "total" and _is_summary_entry(entry):
            continue
        if _is_final_entry(entry):
            raw_file_path = str(entry.get("path") or key)
            norm_path = normalize_coverage_path(raw_file_path, source_root=source_root)
            ist_data = IstanbulFileData(
                path=norm_path,
                statement_map=dict(entry.get("statementMap") or {}),
                s={str(k): int(v) for k, v in (entry.get("s") or {}).items()},
                fn_map=dict(entry.get("fnMap") or {}),
                f={str(k): int(v) for k, v in (entry.get("f") or {}).items()},
                branch_map=dict(entry.get("branchMap") or {}),
                b={
                    str(k): [int(c) for c in v]
                    for k, v in (entry.get("b") or {}).items()
                    if isinstance(v, list)
                },
                all=bool(entry.get("all", False)),
            )
            existing = files.get(norm_path)
            if existing is not None and existing.istanbul_data is not None:
                merged_ist = merge_istanbul_file_data(existing.istanbul_data, ist_data)
                files[norm_path] = file_coverage_from_istanbul_data(merged_ist)
            else:
                files[norm_path] = file_coverage_from_istanbul_data(ist_data)
        elif _is_summary_entry(entry):
            norm_path = normalize_coverage_path(str(key), source_root=source_root)
            lines = entry.get("lines") or {}
            stmts = entry.get("statements") or {}
            funcs = entry.get("functions") or {}
            branches = entry.get("branches") or {}
            l_tot = int(lines.get("total", 0))
            l_cov = int(lines.get("covered", 0))
            fc = FileCoverage(
                path=norm_path,
                status="measured",
                lines_total=l_tot,
                lines_covered=l_cov,
                statements_total=int(stmts.get("total", l_tot)),
                statements_covered=int(stmts.get("covered", l_cov)),
                functions_total=int(funcs.get("total", 0)),
                functions_covered=int(funcs.get("covered", 0)),
                branches_total=int(branches.get("total", 0)),
                branches_covered=int(branches.get("covered", 0)),
                coverage_pct=nullable_percent(l_cov, l_tot),
            )
            files[norm_path] = fc

    report = CoverageReport(
        files=dict(sorted(files.items())),
        mode="runtime",
        source_root=source_root,
        artifacts=(str(file_path),),
    )
    report.recompute_summary()
    return report
