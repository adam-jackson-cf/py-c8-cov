"""Istanbul JSON (coverage-final.json & coverage-summary.json) parser and merger."""

from __future__ import annotations

import json
import math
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


def _strict_nonneg_int(val: Any) -> int | None:
    """Parse a non-negative integer, rejecting bool, None, Infinity, NaN, and non-numeric types."""
    if type(val) is int:
        return val if val >= 0 else None
    if isinstance(val, float):
        if math.isfinite(val) and val.is_integer() and val >= 0:
            return int(val)
        return None
    return None


def _strict_pos_int(val: Any) -> int | None:
    parsed = _strict_nonneg_int(val)
    if parsed is None or parsed <= 0:
        return None
    return parsed


def _is_line_col(obj: Any) -> bool:
    return (
        isinstance(obj, dict)
        and _strict_pos_int(obj.get("line")) is not None
        and _strict_nonneg_int(obj.get("column")) is not None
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
        if isinstance(item, dict):
            a_items[item_key(item)] = (hits, item)
    b_items: dict[str, tuple[int, dict[str, Any]]] = {}
    for k, hits in b_hits.items():
        item = b_map.get(k)
        if isinstance(item, dict):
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
        return json.dumps(item, sort_keys=True, default=str)

    a_items: dict[str, tuple[list[int], dict[str, Any]]] = {}
    for k, hits in a_hits.items():
        item = a_map.get(k)
        if isinstance(item, dict):
            a_items[key_fn(item)] = (list(hits), item)
    b_items: dict[str, tuple[list[int], dict[str, Any]]] = {}
    for k, hits in b_hits.items():
        item = b_map.get(k)
        if isinstance(item, dict):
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


def _stmt_item_key(item: dict[str, Any]) -> str:
    if _is_loc(item):
        return _key_from_loc(item)
    return json.dumps(item, sort_keys=True, default=str)


def _fn_item_key(item: dict[str, Any]) -> str:
    loc = item.get("loc")
    if _is_loc(loc):
        return _key_from_loc(loc)  # type: ignore[arg-type]
    decl = item.get("decl")
    if _is_loc(decl):
        return _key_from_loc(decl)  # type: ignore[arg-type]
    return json.dumps(item, sort_keys=True, default=str)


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
        a.s, a.statement_map, b.s, b.statement_map, _stmt_item_key
    )
    f_hits, f_map = _merge_int_prop(
        a.f,
        a.fn_map,
        b.f,
        b.fn_map,
        _fn_item_key,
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


def _extract_meta_line(meta: Any) -> int:
    if not isinstance(meta, dict):
        return 0
    direct = _strict_pos_int(meta.get("line"))
    if direct is not None:
        return direct
    loc = meta.get("loc")
    if isinstance(loc, dict):
        start = loc.get("start")
        if isinstance(start, dict):
            from_loc = _strict_pos_int(start.get("line"))
            if from_loc is not None:
                return from_loc
    return 0


def file_coverage_from_istanbul_data(data: IstanbulFileData) -> FileCoverage:
    """Build a normalized FileCoverage from IstanbulFileData."""
    line_hits = data.get_line_coverage()
    fn_hits: dict[str, tuple[int, int]] = {}
    for fn_id, count in data.f.items():
        raw_meta = data.fn_map.get(fn_id)
        meta = raw_meta if isinstance(raw_meta, dict) else {}
        name = str(meta.get("name") or f"(anonymous_{fn_id})")
        line_no = _extract_meta_line(meta)
        key = f"{line_no}:{name}"
        prev = fn_hits.get(key)
        if prev is None:
            fn_hits[key] = (line_no, count)
        else:
            fn_hits[key] = (line_no, prev[1] + count)

    branch_hits: dict[tuple[int, int, int], int] = {}
    for br_id, counts in data.b.items():
        raw_meta = data.branch_map.get(br_id)
        meta = raw_meta if isinstance(raw_meta, dict) else {}
        line_no = _extract_meta_line(meta)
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


def _clean_dict_map(raw: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, dict):
        return {}
    return {str(k): v for k, v in raw.items() if isinstance(v, dict)}


def _clean_int_counts(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, int] = {}
    for k, v in raw.items():
        parsed = _strict_nonneg_int(v)
        if parsed is not None:
            out[str(k)] = parsed
    return out


def _clean_branch_counts(raw: Any) -> dict[str, list[int]]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, list[int]] = {}
    for k, v in raw.items():
        if not isinstance(v, list):
            continue
        cleaned_list: list[int] = []
        for c in v:
            parsed = _strict_nonneg_int(c)
            if parsed is not None:
                cleaned_list.append(parsed)
        if cleaned_list:
            out[str(k)] = cleaned_list
    return out


def _extract_summary_pair(section: Any, default_total: int = 0, default_covered: int = 0) -> tuple[int, int]:
    if not isinstance(section, dict):
        return (default_total, default_covered)
    tot = _strict_nonneg_int(section.get("total"))
    cov = _strict_nonneg_int(section.get("covered"))
    return (
        tot if tot is not None else default_total,
        cov if cov is not None else default_covered,
    )


def parse_istanbul_json(
    path: Path | str,
    *,
    source_root: Path | None = None,
) -> CoverageReport:
    """Parse an Istanbul coverage-final.json or coverage-summary.json file."""
    file_path = Path(path)
    raw = json.loads(file_path.read_text(encoding="utf-8-sig"))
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
                statement_map=_clean_dict_map(entry.get("statementMap")),
                s=_clean_int_counts(entry.get("s")),
                fn_map=_clean_dict_map(entry.get("fnMap")),
                f=_clean_int_counts(entry.get("f")),
                branch_map=_clean_dict_map(entry.get("branchMap")),
                b=_clean_branch_counts(entry.get("b")),
                all=bool(entry.get("all", False)),
            )
            existing = files.get(norm_path)
            if existing is not None and existing.istanbul_data is not None:
                merged_ist = merge_istanbul_file_data(existing.istanbul_data, ist_data)
                files[norm_path] = file_coverage_from_istanbul_data(merged_ist)
            else:
                files[norm_path] = file_coverage_from_istanbul_data(ist_data)
        elif _is_summary_entry(entry):
            lines = entry.get("lines")
            if not isinstance(lines, dict):
                continue
            l_tot = _strict_nonneg_int(lines.get("total"))
            l_cov = _strict_nonneg_int(lines.get("covered"))
            if l_tot is None or l_cov is None:
                continue
            norm_path = normalize_coverage_path(str(key), source_root=source_root)
            s_tot, s_cov = _extract_summary_pair(entry.get("statements"), l_tot, l_cov)
            f_tot, f_cov = _extract_summary_pair(entry.get("functions"), 0, 0)
            b_tot, b_cov = _extract_summary_pair(entry.get("branches"), 0, 0)
            fc = FileCoverage(
                path=norm_path,
                status="measured",
                lines_total=l_tot,
                lines_covered=l_cov,
                statements_total=s_tot,
                statements_covered=s_cov,
                functions_total=f_tot,
                functions_covered=f_cov,
                branches_total=b_tot,
                branches_covered=b_cov,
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
