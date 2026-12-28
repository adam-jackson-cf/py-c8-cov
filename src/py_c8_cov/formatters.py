"""Output formatters: Istanbul summary JSON, Istanbul final JSON, LCOV, text table, and Enaible JSON."""

from __future__ import annotations

from typing import Any

from .models import CoverageReport

PACKAGE_VERSION = "0.2.0"


def to_istanbul_summary_json(report: CoverageReport) -> dict[str, Any]:
    """Serialize report to Istanbul coverage-summary.json schema."""
    report.recompute_summary()
    out: dict[str, Any] = {
        "total": report.summary.to_istanbul_dict(),
    }
    for path, fc in sorted(report.files.items()):
        if fc.status != "measured":
            continue
        out[path] = {
            "lines": fc.lines_summary().to_dict(),
            "statements": fc.statements_summary().to_dict(),
            "functions": fc.functions_summary().to_dict(),
            "branches": fc.branches_summary().to_dict(),
        }
    return out


def to_istanbul_json(report: CoverageReport) -> dict[str, Any]:
    """Serialize report to Istanbul coverage-final.json schema."""
    out: dict[str, Any] = {}
    for path, fc in sorted(report.files.items()):
        if fc.status != "measured":
            continue
        if fc.istanbul_data is not None:
            data = fc.istanbul_data.to_istanbul_dict()
            data["path"] = path
            out[path] = data
            continue
        # Synthesize Istanbul map from line/function/branch hit maps (e.g., LCOV input)
        stmt_map: dict[str, Any] = {}
        s_counts: dict[str, int] = {}
        for idx, (ln, hits) in enumerate(sorted(fc.line_hits.items())):
            key = str(idx)
            stmt_map[key] = {
                "start": {"line": ln, "column": 0},
                "end": {"line": ln, "column": 0},
            }
            s_counts[key] = hits
        fn_map: dict[str, Any] = {}
        f_counts: dict[str, int] = {}
        for idx, (name, (ln, hits)) in enumerate(sorted(fc.function_hits.items())):
            key = str(idx)
            loc = {
                "start": {"line": ln, "column": 0},
                "end": {"line": ln, "column": 0},
            }
            fn_map[key] = {"name": name, "decl": loc, "loc": loc, "line": ln}
            f_counts[key] = hits
        br_map: dict[str, Any] = {}
        b_counts: dict[str, list[int]] = {}
        grouped_br: dict[tuple[int, int], list[tuple[int, int]]] = {}
        for (ln, block, br_idx), hits in sorted(fc.branch_hits.items()):
            grouped_br.setdefault((ln, block), []).append((br_idx, hits))
        for idx, ((ln, _block), items) in enumerate(sorted(grouped_br.items())):
            key = str(idx)
            loc = {
                "start": {"line": ln, "column": 0},
                "end": {"line": ln, "column": 0},
            }
            br_map[key] = {
                "type": "branch",
                "line": ln,
                "loc": loc,
                "locations": [loc for _ in items],
            }
            b_counts[key] = [h for _, h in sorted(items)]
        out[path] = {
            "path": path,
            "statementMap": stmt_map,
            "s": s_counts,
            "fnMap": fn_map,
            "f": f_counts,
            "branchMap": br_map,
            "b": b_counts,
        }
    return out


def to_lcov(report: CoverageReport) -> str:
    """Serialize measured files in report to standard LCOV format."""
    lines: list[str] = []
    for path, fc in sorted(report.files.items()):
        if fc.status != "measured":
            continue
        lines.append("TN:")
        lines.append(f"SF:{path}")

        if fc.istanbul_data is not None:
            fn_entries = []
            for fn_id, count in fc.istanbul_data.f.items():
                meta = fc.istanbul_data.fn_map.get(fn_id) or {}
                name = str(meta.get("name") or f"(anonymous_{fn_id})")
                ln = int(meta.get("line") or 0)
                fn_entries.append((ln, name, count))
            for ln, name, _ in fn_entries:
                lines.append(f"FN:{ln},{name}")
            for _, name, count in fn_entries:
                lines.append(f"FNDA:{count},{name}")
            lines.append(f"FNF:{len(fn_entries)}")
            lines.append(f"FNH:{sum(1 for _, _, c in fn_entries if c > 0)}")
        else:
            sorted_fns = sorted(fc.function_hits.items(), key=lambda kv: (kv[1][0], kv[0]))
            for name, (ln, _) in sorted_fns:
                lines.append(f"FN:{ln},{name}")
            for name, (_, count) in sorted_fns:
                lines.append(f"FNDA:{count},{name}")
            lines.append(f"FNF:{fc.functions_total}")
            lines.append(f"FNH:{fc.functions_covered}")

        for ln, hits in sorted(fc.line_hits.items()):
            lines.append(f"DA:{ln},{hits}")
        lines.append(f"LF:{fc.lines_total}")
        lines.append(f"LH:{fc.lines_covered}")

        if fc.istanbul_data is not None:
            br_total = 0
            br_hit = 0
            for br_id, counts in fc.istanbul_data.b.items():
                meta = fc.istanbul_data.branch_map.get(br_id) or {}
                ln = int(meta.get("line") or 0)
                for b_idx, cnt in enumerate(counts):
                    br_total += 1
                    if cnt > 0:
                        br_hit += 1
                    lines.append(f"BRDA:{ln},{br_id},{b_idx},{cnt}")
            lines.append(f"BRF:{br_total}")
            lines.append(f"BRH:{br_hit}")
        else:
            for (ln, block, b_idx), cnt in sorted(fc.branch_hits.items()):
                lines.append(f"BRDA:{ln},{block},{b_idx},{cnt}")
            lines.append(f"BRF:{fc.branches_total}")
            lines.append(f"BRH:{fc.branches_covered}")

        lines.append("end_of_record")

    return "\n".join(lines) + ("\n" if lines else "")


def to_text_summary(report: CoverageReport) -> str:
    """Render a concise human-readable c8-style text coverage summary."""
    report.recompute_summary()
    s = report.summary
    out = [
        f"py-c8-cov summary (mode={report.mode})",
        f"  Files      : {s.files_measured} measured, {s.files_unmeasured} unmeasured, {s.files_non_executable} non-executable",
    ]
    if s.files_measured > 0:
        out.extend(
            [
                f"  Statements : {s.statements.pct:6.2f}% ({s.statements.covered}/{s.statements.total})",
                f"  Branches   : {s.branches.pct:6.2f}% ({s.branches.covered}/{s.branches.total})",
                f"  Functions  : {s.functions.pct:6.2f}% ({s.functions.covered}/{s.functions.total})",
                f"  Lines      : {s.lines.pct:6.2f}% ({s.lines.covered}/{s.lines.total})",
            ]
        )
    else:
        reach_counts: dict[str, int] = {}
        for fc in report.files.values():
            if fc.status == "unmeasured" and fc.reachability is not None:
                reach_counts[fc.reachability] = reach_counts.get(fc.reachability, 0) + 1
        reach_str = ", ".join(f"{k}={v}" for k, v in sorted(reach_counts.items()))
        out.append(f"  Reachability: {reach_str or 'none'}")
    if report.test_files:
        out.append(f"  Test files : {len(report.test_files)}")
    if report.non_production_files:
        out.append(f"  Non-prod   : {len(report.non_production_files)} excluded")
    if report.warnings:
        out.append("  Warnings:")
        for w in report.warnings:
            out.append(f"    - {w}")
    return "\n".join(out) + "\n"


def to_enaible_json(report: CoverageReport) -> dict[str, Any]:
    """Serialize report to the normalized Enaible analyzer integration schema."""
    report.recompute_summary()
    s = report.summary

    reachability_counts: dict[str, int] = {
        "direct": 0,
        "barrel": 0,
        "transitive": 0,
        "same_dir": 0,
        "unreached": 0,
    }
    file_records: list[dict[str, Any]] = []
    for path, fc in sorted(report.files.items()):
        if fc.reachability is not None and fc.reachability in reachability_counts:
            reachability_counts[fc.reachability] += 1
        file_records.append(
            {
                "path": path,
                "status": fc.status,
                "lines_total": fc.lines_total,
                "lines_covered": fc.lines_covered,
                "branches_total": fc.branches_total,
                "branches_covered": fc.branches_covered,
                "functions_total": fc.functions_total,
                "functions_covered": fc.functions_covered,
                "statements_total": fc.statements_total,
                "statements_covered": fc.statements_covered,
                "coverage_pct": fc.coverage_pct,
                "reachability": fc.reachability,
                "linked_tests": list(fc.linked_tests),
                "classification_reason": fc.classification_reason,
            }
        )

    return {
        "tool": "py-c8-cov",
        "version": PACKAGE_VERSION,
        "language": "typescript",
        "mode": report.mode,
        "artifacts": list(report.artifacts),
        "test_harnesses": list(report.test_harnesses),
        "warnings": list(report.warnings),
        "summary": {
            "files_total": s.files_total,
            "files_measured": s.files_measured,
            "files_unmeasured": s.files_unmeasured,
            "files_non_executable": s.files_non_executable,
            "test_files_count": s.test_files_count,
            "non_production_excluded_count": s.non_production_excluded_count,
            "line_coverage_pct": s.line_coverage_pct,
            "lines": s.lines.to_dict(),
            "statements": s.statements.to_dict(),
            "functions": s.functions.to_dict(),
            "branches": s.branches.to_dict(),
            "reachability": reachability_counts,
        },
        "files": file_records,
    }
