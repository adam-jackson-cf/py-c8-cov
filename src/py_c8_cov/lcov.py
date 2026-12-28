"""LCOV parser supporting Bun, Vitest, Jest, and c8 LCOV output."""

from __future__ import annotations

from pathlib import Path

from .models import CoverageReport, FileCoverage, nullable_percent
from .paths import normalize_coverage_path


def _parse_int(value: str, default: int = 0) -> int:
    val = value.strip()
    if not val or val == "-":
        return default
    try:
        return int(val)
    except ValueError:
        return default


def parse_lcov(
    path: Path | str,
    *,
    source_root: Path | None = None,
) -> CoverageReport:
    """Parse an LCOV file (Bun, c8, Vitest, Jest) into a normalized CoverageReport."""
    file_path = Path(path)
    text = file_path.read_text(encoding="utf-8-sig", errors="replace")
    return parse_lcov_text(text, source_root=source_root, artifact_label=str(file_path))


def parse_lcov_text(
    text: str,
    *,
    source_root: Path | None = None,
    artifact_label: str = "<memory>",
) -> CoverageReport:
    """Parse raw LCOV text into a normalized CoverageReport."""
    if text.startswith("\ufeff"):
        text = text.lstrip("\ufeff")
    files: dict[str, FileCoverage] = {}

    cur_sf: str | None = None
    line_hits: dict[int, int] = {}
    branch_hits: dict[tuple[int, int, int], int] = {}
    fn_lines: dict[str, int] = {}
    fn_counts: dict[str, int] = {}
    lf_val: int | None = None
    lh_val: int | None = None
    fnf_val: int | None = None
    fnh_val: int | None = None
    brf_val: int | None = None
    brh_val: int | None = None

    def flush_record() -> None:
        nonlocal cur_sf, line_hits, branch_hits, fn_lines, fn_counts
        nonlocal lf_val, lh_val, fnf_val, fnh_val, brf_val, brh_val
        if cur_sf is None:
            return
        norm_path = normalize_coverage_path(cur_sf, source_root=source_root)
        existing = files.get(norm_path)
        if existing is None:
            fc = FileCoverage(path=norm_path, status="measured")
            files[norm_path] = fc
        else:
            fc = existing

        # Merge line hits
        for ln, hits in line_hits.items():
            fc.line_hits[ln] = fc.line_hits.get(ln, 0) + hits

        # Merge branch hits
        for bkey, hits in branch_hits.items():
            fc.branch_hits[bkey] = fc.branch_hits.get(bkey, 0) + hits

        # Merge function hits
        all_fn_names = set(fn_lines.keys()) | set(fn_counts.keys())
        for name in all_fn_names:
            ln = fn_lines.get(name, 0)
            hits = fn_counts.get(name, 0)
            prev = fc.function_hits.get(name)
            if prev is None:
                fc.function_hits[name] = (ln, hits)
            else:
                fc.function_hits[name] = (prev[0] or ln, prev[1] + hits)

        # Compute totals (preferring explicit DA/BRDA/FN maps, falling back to LF/LH/FNF/FNH/BRF/BRH)
        if fc.line_hits:
            fc.lines_total = len(fc.line_hits)
            fc.lines_covered = sum(1 for c in fc.line_hits.values() if c > 0)
        elif lf_val is not None:
            fc.lines_total = max(fc.lines_total, lf_val)
            fc.lines_covered = max(fc.lines_covered, lh_val or 0)

        fc.statements_total = fc.lines_total
        fc.statements_covered = fc.lines_covered

        if fc.function_hits:
            fc.functions_total = len(fc.function_hits)
            fc.functions_covered = sum(1 for _, c in fc.function_hits.values() if c > 0)
        elif fnf_val is not None:
            fc.functions_total = max(fc.functions_total, fnf_val)
            fc.functions_covered = max(fc.functions_covered, fnh_val or 0)

        if fc.branch_hits:
            fc.branches_total = len(fc.branch_hits)
            fc.branches_covered = sum(1 for c in fc.branch_hits.values() if c > 0)
        elif brf_val is not None:
            fc.branches_total = max(fc.branches_total, brf_val)
            fc.branches_covered = max(fc.branches_covered, brh_val or 0)

        fc.coverage_pct = nullable_percent(fc.lines_covered, fc.lines_total)

        cur_sf = None
        line_hits = {}
        branch_hits = {}
        fn_lines = {}
        fn_counts = {}
        lf_val = lh_val = fnf_val = fnh_val = brf_val = brh_val = None

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line == "end_of_record":
            flush_record()
            continue
        if line.startswith("SF:"):
            if cur_sf is not None:
                flush_record()
            cur_sf = line[3:].strip()
            continue
        if cur_sf is None:
            continue

        if line.startswith("DA:"):
            parts = line[3:].split(",")
            if len(parts) >= 2:
                ln = _parse_int(parts[0], -1)
                hits = max(0, _parse_int(parts[1], 0))
                if ln > 0:
                    line_hits[ln] = line_hits.get(ln, 0) + hits
        elif line.startswith("FN:"):
            body = line[3:]
            comma = body.find(",")
            if comma > 0:
                ln = max(0, _parse_int(body[:comma], 0))
                name = body[comma + 1 :].strip()
                if name:
                    fn_lines[name] = ln
                    fn_counts.setdefault(name, 0)
        elif line.startswith("FNDA:"):
            body = line[5:]
            comma = body.find(",")
            if comma > 0:
                hits = max(0, _parse_int(body[:comma], 0))
                name = body[comma + 1 :].strip()
                if name:
                    fn_counts[name] = fn_counts.get(name, 0) + hits
        elif line.startswith("BRDA:"):
            parts = line[5:].split(",")
            if len(parts) >= 4:
                ln = max(0, _parse_int(parts[0], 0))
                block = max(0, _parse_int(parts[1], 0))
                branch = max(0, _parse_int(parts[2], 0))
                taken = max(0, _parse_int(parts[3], 0))
                bkey = (ln, block, branch)
                branch_hits[bkey] = branch_hits.get(bkey, 0) + taken
        elif line.startswith("LF:"):
            lf_val = max(0, _parse_int(line[3:], 0))
        elif line.startswith("LH:"):
            lh_val = max(0, _parse_int(line[3:], 0))
        elif line.startswith("FNF:"):
            fnf_val = max(0, _parse_int(line[4:], 0))
        elif line.startswith("FNH:"):
            fnh_val = max(0, _parse_int(line[4:], 0))
        elif line.startswith("BRF:"):
            brf_val = max(0, _parse_int(line[4:], 0))
        elif line.startswith("BRH:"):
            brh_val = max(0, _parse_int(line[4:], 0))

    if cur_sf is not None:
        flush_record()

    report = CoverageReport(
        files=dict(sorted(files.items())),
        mode="runtime",
        source_root=source_root,
        artifacts=(artifact_label,),
    )
    report.recompute_summary()
    return report
