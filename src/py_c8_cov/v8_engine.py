"""Pure-Python port of c8 and v8-to-istanbul raw V8 coverage projection."""

from __future__ import annotations

import json
import math
import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .istanbul import file_coverage_from_istanbul_data, merge_istanbul_file_data
from .models import CoverageReport, FileCoverage, IstanbulFileData
from .paths import file_url_to_path, normalize_coverage_path
from .sourcemap import (
    GREATEST_LOWER_BOUND,
    LEAST_UPPER_BOUND,
    OriginalPosition,
    SourceMapV3,
    extract_sourcemap_from_source,
    resolve_sourcemap_source_path,
)
from .v8_merge import (
    V8FunctionCov,
    V8ProcessCov,
    V8RangeCov,
    merge_process_covs,
    parse_raw_v8_process_cov,
)

_C8_IGNORE_NEXT_COUNT_RE = re.compile(
    r"^\W*/\*\s*(?:[cv]8|node:coverage)\s+ignore\s+next\s+(?P<count>[0-9]+)"
)
_C8_IGNORE_NEXT_OWN_LINE_RE = re.compile(
    r"^\W*/\*\s*(?:[cv]8|node:coverage)\s+ignore\s+next\b"
)
_C8_IGNORE_NEXT_INLINE_RE = re.compile(
    r"/\*\s*(?:[cv]8|node:coverage)\s+ignore\s+next\b"
)
_C8_IGNORE_START_STOP_RE = re.compile(
    r"/\*\s*[cv]8\s+ignore\s+(?P<mode>start|stop)\b"
)
_NODE_IGNORE_START_STOP_RE = re.compile(
    r"/\*\s*node:coverage\s+(?P<mode>enable|disable)\b"
)

_ISTANBUL_IGNORE_FILE_RE = re.compile(r"/\*\s*istanbul\s+ignore\s+file\b")
_ISTANBUL_IGNORE_OWN_LINE_RE = re.compile(
    r"^\W*/\*\s*istanbul\s+ignore\s+(?:next|if|else)\b"
)
_ISTANBUL_IGNORE_INLINE_RE = re.compile(
    r"/\*\s*istanbul\s+ignore\s+(?:next|if|else)\b"
)


def _utf16_len(text: str) -> int:
    if text.isascii():
        return len(text)
    return len(text.encode("utf-16-le")) // 2


def _split_lines_keepends(source: str) -> list[str]:
    """Match JS `source.split(/(?<=\\r?\\n)/u)` semantics."""
    if not source:
        return [""]
    parts: list[str] = []
    start = 0
    n = len(source)
    while start < n:
        idx = source.find("\n", start)
        if idx == -1:
            parts.append(source[start:])
            break
        parts.append(source[start : idx + 1])
        start = idx + 1
    return parts


@dataclass(slots=True)
class CovLine:
    """Single source line with absolute UTF-16 offsets (matching v8-to-istanbul)."""

    line: int
    start_col: int
    end_col: int
    count: int = 1
    ignore: bool = False

    @classmethod
    def from_str(cls, line: int, start_col: int, line_str: str) -> CovLine:
        if line_str.endswith("\r\n"):
            content = line_str[:-2]
        elif line_str.endswith("\n"):
            content = line_str[:-1]
        else:
            content = line_str
        end_col = start_col + _utf16_len(content)
        return cls(line=line, start_col=start_col, end_col=end_col, count=1, ignore=False)

    def to_istanbul(self) -> dict[str, dict[str, int]]:
        return {
            "start": {"line": self.line, "column": 0},
            "end": {"line": self.line, "column": self.end_col - self.start_col},
        }


@dataclass(slots=True)
class CovBranch:
    """Recorded V8 block branch (matching v8-to-istanbul CovBranch)."""

    start_line: int
    start_col: int
    end_line: int
    end_col: int
    count: int

    def to_istanbul(self) -> dict[str, Any]:
        loc = {
            "start": {"line": self.start_line, "column": self.start_col},
            "end": {"line": self.end_line, "column": self.end_col},
        }
        return {
            "type": "branch",
            "line": self.start_line,
            "loc": loc,
            "locations": [
                {
                    "start": {"line": self.start_line, "column": self.start_col},
                    "end": {"line": self.end_line, "column": self.end_col},
                }
            ],
        }


@dataclass(slots=True)
class CovFunction:
    """Recorded V8 function (matching v8-to-istanbul CovFunction)."""

    name: str
    start_line: int
    start_col: int
    end_line: int
    end_col: int
    count: int

    def to_istanbul(self) -> dict[str, Any]:
        loc = {
            "start": {"line": self.start_line, "column": self.start_col},
            "end": {"line": self.end_line, "column": self.end_col},
        }
        return {
            "name": self.name,
            "decl": loc,
            "loc": loc,
            "line": self.start_line,
        }


def slice_range(
    lines: list[CovLine],
    start_col: int,
    end_col: int,
    inclusive: bool = False,
) -> list[CovLine]:
    """Binary search lines overlapping [start_col, end_col] (exact v8-to-istanbul range.js)."""
    start = 0
    end = len(lines)
    if inclusive:
        start_col -= 1

    while start < end:
        mid = (start + end) >> 1
        if start_col >= lines[mid].end_col:
            start = mid + 1
        elif end_col < lines[mid].start_col:
            end = mid - 1
        else:
            end = mid
            while mid >= 0 and start_col < lines[mid].end_col and end_col >= lines[mid].start_col:
                mid -= 1
            start = mid + 1
            break

    while end < len(lines) and start_col < lines[end].end_col and end_col >= lines[end].start_col:
        end += 1

    return lines[start:end]


def _original_position_try_both(
    source_map: SourceMapV3,
    line: int,
    column: int,
) -> OriginalPosition:
    original = source_map.original_position_for(line, column, GREATEST_LOWER_BOUND)
    if original.line is None:
        original = source_map.original_position_for(line, column, LEAST_UPPER_BOUND)
    min_pos = source_map.original_position_for(line, 0, GREATEST_LOWER_BOUND)
    if (
        min_pos.line is not None
        and original.line is not None
        and min_pos.line > original.line
    ):
        original = min_pos
    return original


def _original_end_position_for(
    source_map: SourceMapV3,
    line: int,
    column: int,
) -> OriginalPosition | None:
    before_end = _original_position_try_both(source_map, line, max(column - 1, 1))
    if before_end.source is None or before_end.line is None or before_end.column is None:
        return None

    after_end = source_map.generated_position_for(
        before_end.source,
        before_end.line,
        before_end.column + 1,
        LEAST_UPPER_BOUND,
    )
    if after_end.line is None or after_end.column is None:
        return OriginalPosition(
            source=before_end.source,
            line=before_end.line,
            column=sys.maxsize,
        )
    after_orig = source_map.original_position_for(after_end.line, after_end.column)
    if after_orig.line != before_end.line:
        return OriginalPosition(
            source=before_end.source,
            line=before_end.line,
            column=sys.maxsize,
        )
    return after_orig


class CovSource:
    """Line-indexed source text with ignore-directive parsing and sourcemap offset helpers."""

    def __init__(
        self,
        source_raw: str,
        wrapper_length: int = 0,
        *,
        honor_istanbul_ignore: bool = True,
    ) -> None:
        trimmed = source_raw.rstrip() if source_raw else ""
        self.lines: list[CovLine] = []
        self.eof: int = _utf16_len(trimmed)
        self.wrapper_length: int = wrapper_length
        self._honor_istanbul_ignore = honor_istanbul_ignore
        self._build_lines(trimmed)

    def _build_lines(self, source: str) -> None:
        position = 0
        ignore_count = 0
        ignore_all = False
        ignore_file = False

        for idx, line_str in enumerate(_split_lines_keepends(source)):
            line = CovLine.from_str(idx + 1, position, line_str)
            if ignore_file or ignore_all:
                line.ignore = True
            elif ignore_count > 0:
                line.ignore = True
                ignore_count -= 1
            self.lines.append(line)
            position += _utf16_len(line_str)

            token = self._parse_ignore(line_str)
            if token is None:
                continue
            line.ignore = True
            kind, value = token
            if kind == "file":
                ignore_file = True
                for prev in self.lines:
                    prev.ignore = True
            elif kind == "count":
                ignore_count = value
            elif kind == "start":
                ignore_all = True
                ignore_count = 0
            elif kind == "stop":
                ignore_all = False
                ignore_count = 0

    def _parse_ignore(self, line_str: str) -> tuple[str, int] | None:
        m = _C8_IGNORE_NEXT_COUNT_RE.search(line_str)
        if m:
            return ("count", int(m.group("count")))
        if _C8_IGNORE_NEXT_OWN_LINE_RE.search(line_str):
            return ("count", 1)
        if _C8_IGNORE_NEXT_INLINE_RE.search(line_str):
            return ("count", 0)
        m = _C8_IGNORE_START_STOP_RE.search(line_str)
        if m:
            return (m.group("mode"), 0)
        m = _NODE_IGNORE_START_STOP_RE.search(line_str)
        if m:
            return ("start" if m.group("mode") == "disable" else "stop", 0)

        if self._honor_istanbul_ignore:
            if _ISTANBUL_IGNORE_FILE_RE.search(line_str):
                return ("file", 0)
            if _ISTANBUL_IGNORE_OWN_LINE_RE.search(line_str):
                return ("count", 1)
            if _ISTANBUL_IGNORE_INLINE_RE.search(line_str):
                return ("count", 0)

        return None

    def offset_to_original_relative(
        self,
        source_map: SourceMapV3,
        start_col: int,
        end_col: int,
    ) -> tuple[str, int, int, int, int] | None:
        """Map absolute UTF-16 offset range in transpiled source to original (source, sl, sc, el, ec)."""
        lines = slice_range(self.lines, start_col, end_col, inclusive=True)
        if not lines:
            return None

        start = _original_position_try_both(
            source_map,
            lines[0].line,
            max(0, start_col - lines[0].start_col),
        )
        if start.source is None or start.line is None or start.column is None:
            return None

        end = _original_end_position_for(
            source_map,
            lines[-1].line,
            end_col - lines[-1].start_col,
        )
        if end is None or end.source is None or end.line is None or end.column is None:
            return None
        if start.source != end.source:
            return None

        if start.line == end.line and start.column == end.column:
            end_lub = source_map.original_position_for(
                lines[-1].line,
                end_col - lines[-1].start_col,
                LEAST_UPPER_BOUND,
            )
            if end_lub.line is not None and end_lub.column is not None:
                end = OriginalPosition(
                    source=end_lub.source or start.source,
                    line=end_lub.line,
                    column=end_lub.column - 1,
                )

        assert end.line is not None and end.column is not None
        return (start.source, start.line, start.column, end.line, end.column)

    def relative_to_offset(self, line: int, rel_col: int) -> int:
        line = max(line, 1)
        if line - 1 >= len(self.lines):
            return self.eof
        cov_line = self.lines[line - 1]
        if rel_col >= sys.maxsize // 2:
            return cov_line.end_col
        return min(cov_line.start_col + rel_col, cov_line.end_col)


_MAX_SYNTHETIC_LINE_LEN = 1_000_000
_MAX_SYNTHETIC_LINES = 500_000
_MAX_SYNTHETIC_SOURCE_CHARS = 10_000_000


def _is_within_root(target: Path, root_resolved: Path) -> bool:
    try:
        return target.resolve().is_relative_to(root_resolved)
    except OSError:
        return False


def _strict_nonneg_int(val: Any) -> int | None:
    if type(val) is int:
        return val if val >= 0 else None
    if isinstance(val, float) and math.isfinite(val) and val.is_integer() and val >= 0:
        return int(val)
    return None


class V8ToIstanbul:
    """Convert raw V8 function coverage blocks for one script into Istanbul file data."""

    def __init__(
        self,
        script_path: str,
        *,
        wrapper_length: int = 0,
        source_text: str | None = None,
        original_source: str | None = None,
        raw_source_map: dict[str, Any] | None = None,
        exclude_path: Callable[[str], bool] | None = None,
        honor_istanbul_ignore: bool = True,
        source_root: Path | None = None,
    ) -> None:
        self.path: str = file_url_to_path(script_path)
        self.wrapper_length: int = wrapper_length
        self._source_text_override = source_text
        self._original_source_override = original_source
        self._raw_source_map_override = raw_source_map
        self.exclude_path = exclude_path or (lambda _p: False)
        self._honor_istanbul_ignore = honor_istanbul_ignore
        self._source_root_resolved: Path | None = (
            source_root.resolve() if source_root is not None else None
        )

        self.branches: dict[str, list[CovBranch]] = {}
        self.functions: dict[str, list[CovFunction]] = {}
        self.cov_sources: list[tuple[str, CovSource]] = []
        self.raw_source_map: dict[str, Any] | None = None
        self.source_map: SourceMapV3 | None = None
        self.source_transpiled: CovSource | None = None
        self.all: bool = False

    def _read_contained_text(self, target: Path) -> str:
        if self._source_root_resolved is not None and not _is_within_root(
            target, self._source_root_resolved
        ):
            raise PermissionError(f"Refusing to read path outside source_root: {target}")
        return target.read_text(encoding="utf-8", errors="replace")

    def load(self) -> None:
        """Load script source and optional inline/external Source Map v3."""
        script_file = Path(self.path)
        raw_source = (
            self._source_text_override
            if self._source_text_override is not None
            else self._read_contained_text(script_file)
        )
        self.raw_source_map = (
            self._raw_source_map_override
            if self._raw_source_map_override is not None
            else extract_sourcemap_from_source(
                raw_source,
                script_file,
                source_root=self._source_root_resolved,
            )
        )

        if self.raw_source_map is not None:
            sm = SourceMapV3(self.raw_source_map)
            self.source_map = sm
            self.source_transpiled = CovSource(
                raw_source,
                self.wrapper_length,
                honor_istanbul_ignore=self._honor_istanbul_ignore,
            )
            if len(sm.sources) > 1:
                self.cov_sources = []
                for idx, src_entry in enumerate(sm.sources):
                    content: str | None = None
                    if sm.sources_content is not None and idx < len(sm.sources_content):
                        content = sm.sources_content[idx]
                    if content is None:
                        resolved = resolve_sourcemap_source_path(
                            self.raw_source_map, src_entry, script_file
                        )
                        try:
                            content = self._read_contained_text(Path(resolved))
                        except PermissionError:
                            continue
                        except OSError:
                            content = ""
                    self.cov_sources.append(
                        (
                            src_entry,
                            CovSource(
                                content,
                                self.wrapper_length,
                                honor_istanbul_ignore=self._honor_istanbul_ignore,
                            ),
                        )
                    )
            else:
                candidate = (
                    sm.sources[0]
                    if sm.sources
                    else (sm.file or self.path)
                )
                resolved_path = resolve_sourcemap_source_path(
                    self.raw_source_map, candidate, script_file
                )
                self.path = resolved_path
                orig_raw: str | None = None
                if (
                    self._raw_source_map_override is not None
                    and isinstance(self._raw_source_map_override.get("sourcesContent"), list)
                    and len(self._raw_source_map_override["sourcesContent"]) == 1
                    and isinstance(self._raw_source_map_override["sourcesContent"][0], str)
                ):
                    orig_raw = self._raw_source_map_override["sourcesContent"][0]
                elif self._original_source_override is not None:
                    orig_raw = self._original_source_override
                elif sm.sources_content and sm.sources_content[0] is not None:
                    orig_raw = sm.sources_content[0]
                else:
                    orig_raw = self._read_contained_text(Path(self.path))
                self.cov_sources = [
                    (
                        self.path,
                        CovSource(
                            orig_raw,
                            self.wrapper_length,
                            honor_istanbul_ignore=self._honor_istanbul_ignore,
                        ),
                    )
                ]
        else:
            self.cov_sources = [
                (
                    self.path,
                    CovSource(
                        raw_source,
                        self.wrapper_length,
                        honor_istanbul_ignore=self._honor_istanbul_ignore,
                    ),
                )
            ]

    def _maybe_remap_offsets(
        self,
        rng: V8RangeCov,
        is_empty_coverage: bool,
    ) -> tuple[str, CovSource, int, int] | None:
        if not self.cov_sources:
            return None
        path, cov_source = self.cov_sources[0]
        wrapper_len = 0 if is_empty_coverage else cov_source.wrapper_length
        start_col = max(0, rng.start_offset - wrapper_len)
        end_col = min(cov_source.eof, rng.end_offset - wrapper_len)

        if self.source_map is not None and self.source_transpiled is not None:
            trans_wrap = 0 if is_empty_coverage else self.source_transpiled.wrapper_length
            t_start = max(0, rng.start_offset - trans_wrap)
            t_end = min(self.source_transpiled.eof, rng.end_offset - trans_wrap)
            mapped = self.source_transpiled.offset_to_original_relative(
                self.source_map, t_start, t_end
            )
            if mapped is None:
                return None
            src_name, s_line, s_rel_col, e_line, e_rel_col = mapped
            matched = next(
                ((p, cs) for p, cs in self.cov_sources if p == src_name),
                None,
            )
            if matched is not None:
                path, cov_source = matched
            else:
                path, cov_source = self.cov_sources[0]
            start_col = cov_source.relative_to_offset(s_line, s_rel_col)
            end_col = cov_source.relative_to_offset(e_line, e_rel_col)

        return (path, cov_source, start_col, end_col)

    def apply_coverage(self, blocks: list[V8FunctionCov]) -> None:
        """Project V8 function coverage blocks onto source lines, branches, and functions."""
        for block in blocks:
            is_empty = block.function_name == "(empty-report)"
            for i, rng in enumerate(block.ranges):
                remapped = self._maybe_remap_offsets(rng, is_empty)
                if remapped is None:
                    continue
                path, cov_source, start_col, end_col = remapped
                if self.exclude_path(path):
                    continue
                if is_empty:
                    lines = cov_source.lines
                    for ln in lines:
                        ln.count = 0
                    self.all = len(lines) > 0
                else:
                    lines = slice_range(cov_source.lines, start_col, end_col)
                if not lines:
                    continue

                start_line_inst = lines[0]
                end_line_inst = lines[-1]

                if block.is_block_coverage:
                    self.branches.setdefault(path, []).append(
                        CovBranch(
                            start_line=start_line_inst.line,
                            start_col=start_col - start_line_inst.start_col,
                            end_line=end_line_inst.line,
                            end_col=end_col - end_line_inst.start_col,
                            count=rng.count,
                        )
                    )
                    if block.function_name and i == 0:
                        self.functions.setdefault(path, []).append(
                            CovFunction(
                                name=block.function_name,
                                start_line=start_line_inst.line,
                                start_col=start_col - start_line_inst.start_col,
                                end_line=end_line_inst.line,
                                end_col=end_col - end_line_inst.start_col,
                                count=rng.count,
                            )
                        )
                elif block.function_name:
                    self.functions.setdefault(path, []).append(
                        CovFunction(
                            name=block.function_name,
                            start_line=start_line_inst.line,
                            start_col=start_col - start_line_inst.start_col,
                            end_line=end_line_inst.line,
                            end_col=end_col - end_line_inst.start_col,
                            count=rng.count,
                        )
                    )

                for line in lines:
                    if start_col <= line.start_col and end_col >= line.end_col and not line.ignore:
                        line.count = rng.count

    def to_istanbul(self) -> dict[str, IstanbulFileData]:
        """Emit IstanbulFileData keyed by resolved source path."""
        out: dict[str, IstanbulFileData] = {}
        script_file = Path(self.path)
        multi_source = (
            self.raw_source_map is not None
            and self.source_map is not None
            and len(self.source_map.sources) > 1
        )
        for path, cov_source in self.cov_sources:
            resolved_path = (
                resolve_sourcemap_source_path(self.raw_source_map, path, script_file)
                if multi_source and self.raw_source_map is not None
                else path
            )
            if self.exclude_path(resolved_path):
                continue

            statement_map: dict[str, dict[str, Any]] = {}
            s_counts: dict[str, int] = {}
            for idx, line in enumerate(cov_source.lines):
                key = str(idx)
                statement_map[key] = line.to_istanbul()
                s_counts[key] = 1 if line.ignore else line.count

            branch_map: dict[str, dict[str, Any]] = {}
            b_counts: dict[str, list[int]] = {}
            for idx, br in enumerate(self.branches.get(path, [])):
                key = str(idx)
                src_line = (
                    cov_source.lines[br.start_line - 1]
                    if 1 <= br.start_line <= len(cov_source.lines)
                    else None
                )
                ignore = True if src_line is None else src_line.ignore
                branch_map[key] = br.to_istanbul()
                b_counts[key] = [1 if ignore else br.count]

            fn_map: dict[str, dict[str, Any]] = {}
            f_counts: dict[str, int] = {}
            for idx, fn in enumerate(self.functions.get(path, [])):
                key = str(idx)
                src_line = (
                    cov_source.lines[fn.start_line - 1]
                    if 1 <= fn.start_line <= len(cov_source.lines)
                    else None
                )
                ignore = True if src_line is None else src_line.ignore
                fn_map[key] = fn.to_istanbul()
                f_counts[key] = 1 if ignore else fn.count

            out[resolved_path] = IstanbulFileData(
                path=resolved_path,
                statement_map=statement_map,
                s=s_counts,
                fn_map=fn_map,
                f=f_counts,
                branch_map=branch_map,
                b=b_counts,
                all=self.all,
            )
        return out


def _should_skip_v8_url(url: str, *, exclude_node_modules: bool) -> bool:
    if not url:
        return True
    if url.startswith(("node:", "internal/", "vm:", "eval", "<")):
        return True
    if not url.startswith("file://") and not os.path.isabs(url):
        return True
    path_str = file_url_to_path(url)
    norm = path_str.replace("\\", "/")
    return bool(exclude_node_modules and "/node_modules/" in norm)


def _source_from_cache_entry(
    cache_entry: dict[str, Any] | None,
    *,
    script_url: str = "",
    warnings: list[str] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(cache_entry, dict):
        return (None, None)
    data = cache_entry.get("data")
    if not isinstance(data, dict):
        return (None, None)
    line_lengths = cache_entry.get("lineLengths")
    fake_source: str | None = None
    label = script_url or "<unknown>"
    if isinstance(line_lengths, list):
        if len(line_lengths) > _MAX_SYNTHETIC_LINES:
            if warnings is not None:
                warnings.append(
                    f"v8_synthetic_source_skipped: {label} lineLengths count "
                    f"{len(line_lengths)} exceeds cap ({_MAX_SYNTHETIC_LINES})"
                )
            return (data, None)
        chunks: list[str] = []
        total_chars = 0
        for raw_len in line_lengths:
            length = _strict_nonneg_int(raw_len)
            if length is None or length > _MAX_SYNTHETIC_LINE_LEN:
                if warnings is not None:
                    warnings.append(
                        f"v8_synthetic_source_skipped: {label} line length {raw_len!r} "
                        f"is invalid or exceeds cap ({_MAX_SYNTHETIC_LINE_LEN})"
                    )
                return (data, None)
            total_chars += length + 1
            if total_chars > _MAX_SYNTHETIC_SOURCE_CHARS:
                if warnings is not None:
                    warnings.append(
                        f"v8_synthetic_source_skipped: {label} total synthetic length "
                        f"exceeds cap ({_MAX_SYNTHETIC_SOURCE_CHARS} chars)"
                    )
                return (data, None)
            chunks.append("." * length + "\n")
        fake_source = "".join(chunks)
    return (data, fake_source)


def parse_v8_coverage(
    path_or_dir: Path | str,
    *,
    source_root: Path | None = None,
    exclude_node_modules: bool = True,
    wrapper_length: int = 0,
    honor_istanbul_ignore: bool = True,
) -> CoverageReport:
    """Parse a raw Node V8 coverage JSON file or NODE_V8_COVERAGE directory into a CoverageReport."""
    target = Path(path_or_dir)
    root_resolved = source_root.resolve() if source_root is not None else None
    single_file = False
    json_files: list[Path]
    if target.is_dir():
        dir_resolved = target.resolve()
        enforce_root = root_resolved is not None and _is_within_root(target, root_resolved)
        json_files = sorted(
            p
            for p in target.iterdir()
            if not p.is_symlink()
            and p.is_file()
            and p.suffix == ".json"
            and _is_within_root(p, dir_resolved)
            and (not enforce_root or (root_resolved is not None and _is_within_root(p, root_resolved)))
        )
    elif target.is_file():
        json_files = [target]
        single_file = True
    else:
        raise FileNotFoundError(f"V8 coverage path does not exist: {target}")

    process_covs: list[V8ProcessCov] = []
    source_map_cache: dict[str, dict[str, Any]] = {}

    for jf in json_files:
        try:
            payload = json.loads(jf.read_text(encoding="utf-8-sig"))
        except ValueError as exc:
            if single_file:
                raise ValueError(f"Corrupt V8 coverage JSON file: {jf}") from exc
            continue
        except OSError:
            if single_file:
                raise
            continue
        if not isinstance(payload, dict) or not isinstance(payload.get("result"), list):
            if single_file:
                raise ValueError(f"Not a V8 coverage JSON file (missing 'result' list): {jf}")
            continue
        raw_smc = payload.get("source-map-cache")
        if isinstance(raw_smc, dict):
            for k, v in raw_smc.items():
                if isinstance(k, str) and isinstance(v, dict):
                    norm_k = file_url_to_path(k)
                    source_map_cache[norm_k] = v

        pcov = parse_raw_v8_process_cov(payload)
        filtered_scripts = []
        for sc in pcov.result:
            if _should_skip_v8_url(sc.url, exclude_node_modules=exclude_node_modules):
                continue
            sc.url = file_url_to_path(sc.url)
            in_cache = sc.url in source_map_cache
            if root_resolved is not None and not _is_within_root(Path(sc.url), root_resolved):
                continue
            if not in_cache and not os.path.isfile(sc.url):
                continue
            filtered_scripts.append(sc)
        if filtered_scripts:
            process_covs.append(V8ProcessCov(result=filtered_scripts))

    merged_v8 = merge_process_covs(process_covs)
    istanbul_by_path: dict[str, IstanbulFileData] = {}
    warnings: list[str] = []

    for script_cov in merged_v8.result:
        cache_entry = source_map_cache.get(script_cov.url)
        raw_sm, fake_src = _source_from_cache_entry(
            cache_entry, script_url=script_cov.url, warnings=warnings
        )
        converter = V8ToIstanbul(
            script_cov.url,
            wrapper_length=wrapper_length,
            source_text=fake_src,
            raw_source_map=raw_sm,
            honor_istanbul_ignore=honor_istanbul_ignore,
            source_root=root_resolved,
        )
        try:
            converter.load()
        except OSError:
            continue
        converter.apply_coverage(script_cov.functions)
        for abs_path, ist_data in converter.to_istanbul().items():
            norm_path = normalize_coverage_path(abs_path, source_root=source_root)
            ist_data.path = norm_path
            existing = istanbul_by_path.get(norm_path)
            if existing is None:
                istanbul_by_path[norm_path] = ist_data
            else:
                istanbul_by_path[norm_path] = merge_istanbul_file_data(existing, ist_data)

    files: dict[str, FileCoverage] = {}
    for norm_path, ist_data in sorted(istanbul_by_path.items()):
        files[norm_path] = file_coverage_from_istanbul_data(ist_data)

    report = CoverageReport(
        files=files,
        mode="runtime",
        source_root=source_root,
        artifacts=(str(target),),
        warnings=tuple(warnings),
    )
    report.recompute_summary()
    return report
