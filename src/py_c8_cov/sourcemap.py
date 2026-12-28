"""Pure-Python Source Map v3 VLQ decoder and lookup engine."""

from __future__ import annotations

import base64
import bisect
import json
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from .paths import file_url_to_path


def _strict_nonneg_int(val: Any, default: int = 0) -> int:
    if type(val) is int:
        return val if val >= 0 else default
    if isinstance(val, float) and math.isfinite(val) and val.is_integer() and val >= 0:
        return int(val)
    return default

GREATEST_LOWER_BOUND = 1
LEAST_UPPER_BOUND = -1
MAX_SOURCEMAP_SECTION_DEPTH = 16
MAX_SOURCEMAP_LINE = 2_000_000

_B64_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
_B64_DECODE: dict[str, int] = {ch: idx for idx, ch in enumerate(_B64_CHARS)}

# Match //# sourceMappingURL=... or /*# sourceMappingURL=... */ (or legacy //@)
_SOURCE_MAP_COMMENT_RE = re.compile(
    r"(?:/[*/][#@]\s*sourceMappingURL=([^\s*]+)(?:\s*\*/)?)",
)


def decode_vlq_segment(segment: str) -> list[int]:
    """Decode a single Base64-VLQ segment into signed integers."""
    values: list[int] = []
    i = 0
    n = len(segment)
    while i < n:
        result = 0
        shift = 0
        while True:
            if i >= n:
                raise ValueError(f"Truncated VLQ sequence in segment {segment!r}")
            digit = _B64_DECODE.get(segment[i])
            if digit is None:
                raise ValueError(f"Invalid Base64 VLQ character {segment[i]!r}")
            i += 1
            continuation = digit & 0x20
            result += (digit & 0x1F) << shift
            shift += 5
            if not continuation:
                break
        is_negative = result & 1
        magnitude = result >> 1
        values.append(-magnitude if is_negative else magnitude)
    return values


@dataclass(frozen=True, slots=True)
class OriginalPosition:
    """Mapped position in an original source file (1-indexed line, 0-indexed column)."""

    source: str | None
    line: int | None
    column: int | None
    name: str | None = None


@dataclass(frozen=True, slots=True)
class GeneratedPosition:
    """Mapped position in a generated file (1-indexed line, 0-indexed column)."""

    line: int | None
    column: int | None


# Tuple format for decoded segment:
# (gen_col, source_idx, orig_line_0, orig_col_0, name_idx_or_neg1)
# Or 1-field unmapped segment: (gen_col, -1, -1, -1, -1)
type _Seg = tuple[int, int, int, int, int]


class SourceMapV3:
    """Source Map v3 decoder supporting original & generated position lookups."""

    def __init__(self, raw_map: dict[str, Any], *, _depth: int = 0) -> None:
        if _depth > MAX_SOURCEMAP_SECTION_DEPTH:
            raise ValueError(
                f"Source map section nesting exceeds maximum depth ({MAX_SOURCEMAP_SECTION_DEPTH})"
            )
        self.raw: dict[str, Any] = raw_map
        self.file: str | None = (
            str(raw_map["file"]) if raw_map.get("file") is not None else None
        )
        self.source_root: str = str(raw_map.get("sourceRoot") or "")
        self.sources: list[str] = []
        self.sources_content: list[str | None] | None = None
        self.names: list[str] = []
        # 0-indexed generated line -> sorted list of _Seg
        self._lines: list[list[_Seg]] = []
        # Lazy reverse index: source_idx -> (keys_list, entries_list)
        # where entries are (orig_line_0, orig_col_0, gen_line_0, gen_col_0)
        self._by_source: dict[int, tuple[list[tuple[int, int]], list[tuple[int, int, int, int]]]] | None = None

        if "sections" in raw_map and isinstance(raw_map["sections"], list):
            self._load_indexed(raw_map["sections"], _depth=_depth)
        else:
            self._load_standard(raw_map)

    def _load_standard(self, raw_map: dict[str, Any]) -> None:
        raw_sources = raw_map.get("sources")
        if not isinstance(raw_sources, list):
            raw_sources = []
        self.sources = [str(s) if s is not None else "" for s in raw_sources]
        raw_sc = raw_map.get("sourcesContent")
        if isinstance(raw_sc, list):
            self.sources_content = [
                str(c) if isinstance(c, str) else None for c in raw_sc
            ]
        raw_names = raw_map.get("names")
        if not isinstance(raw_names, list):
            raw_names = []
        self.names = [str(nm) for nm in raw_names]
        mappings_str = str(raw_map.get("mappings") or "")
        if mappings_str.count(";") > MAX_SOURCEMAP_LINE:
            raise ValueError(
                f"Source map line count exceeds maximum ({MAX_SOURCEMAP_LINE})"
            )
        self._lines = self._decode_mappings(mappings_str)

    def _load_indexed(self, sections: list[Any], *, _depth: int = 0) -> None:
        has_any_content = False
        sc_accum: list[str | None] = []
        for section in sections:
            if not isinstance(section, dict):
                continue
            raw_offset = section.get("offset")
            offset = raw_offset if isinstance(raw_offset, dict) else {}
            line_off = _strict_nonneg_int(offset.get("line"), 0)
            col_off = _strict_nonneg_int(offset.get("column"), 0)
            if line_off > MAX_SOURCEMAP_LINE:
                raise ValueError(
                    f"Source map section offset.line ({line_off}) exceeds maximum ({MAX_SOURCEMAP_LINE})"
                )
            sub = section.get("map")
            if not isinstance(sub, dict):
                continue
            sub_map = SourceMapV3(sub, _depth=_depth + 1)
            src_base = len(self.sources)
            name_base = len(self.names)
            self.sources.extend(sub_map.sources)
            self.names.extend(sub_map.names)
            if sub_map.sources_content is not None:
                has_any_content = True
                sc_accum.extend(sub_map.sources_content)
            else:
                sc_accum.extend([None] * len(sub_map.sources))

            for rel_line, segs in enumerate(sub_map._lines):
                target_line = line_off + rel_line
                if target_line > MAX_SOURCEMAP_LINE:
                    raise ValueError(
                        f"Source map target line ({target_line}) exceeds maximum ({MAX_SOURCEMAP_LINE})"
                    )
                while len(self._lines) <= target_line:
                    self._lines.append([])
                extra_col = col_off if rel_line == 0 else 0
                for gen_col, s_idx, o_line, o_col, n_idx in segs:
                    self._lines[target_line].append(
                        (
                            gen_col + extra_col,
                            s_idx + src_base if s_idx >= 0 else -1,
                            o_line,
                            o_col,
                            n_idx + name_base if n_idx >= 0 else -1,
                        )
                    )
        if has_any_content:
            self.sources_content = sc_accum
        for segs in self._lines:
            segs.sort(key=lambda s: s[0])

    @staticmethod
    def _decode_mappings(mappings: str) -> list[list[_Seg]]:
        lines: list[list[_Seg]] = []
        if not mappings:
            return lines

        source_idx = 0
        orig_line = 0
        orig_col = 0
        name_idx = 0

        for line_str in mappings.split(";"):
            gen_col = 0
            segs: list[_Seg] = []
            if line_str:
                for seg_str in line_str.split(","):
                    if not seg_str:
                        continue
                    fields = decode_vlq_segment(seg_str)
                    if not fields:
                        continue
                    gen_col += fields[0]
                    if len(fields) >= 4:
                        source_idx += fields[1]
                        orig_line += fields[2]
                        orig_col += fields[3]
                        if len(fields) >= 5:
                            name_idx += fields[4]
                            segs.append((gen_col, source_idx, orig_line, orig_col, name_idx))
                        else:
                            segs.append((gen_col, source_idx, orig_line, orig_col, -1))
                    else:
                        segs.append((gen_col, -1, -1, -1, -1))
                # Ensure generated columns are sorted ascending
                if len(segs) > 1:
                    segs.sort(key=lambda s: s[0])
            lines.append(segs)
        return lines

    def _ensure_reverse_index(self) -> dict[int, tuple[list[tuple[int, int]], list[tuple[int, int, int, int]]]]:
        if self._by_source is not None:
            return self._by_source
        buckets: dict[int, list[tuple[int, int, int, int]]] = {}
        for gen_line, segs in enumerate(self._lines):
            for gen_col, s_idx, o_line, o_col, _ in segs:
                if s_idx < 0:
                    continue
                buckets.setdefault(s_idx, []).append((o_line, o_col, gen_line, gen_col))
        index: dict[int, tuple[list[tuple[int, int]], list[tuple[int, int, int, int]]]] = {}
        for s_idx, entries in buckets.items():
            entries.sort()
            keys = [(e[0], e[1]) for e in entries]
            index[s_idx] = (keys, entries)
        self._by_source = index
        return index

    def original_position_for(
        self,
        line: int,
        column: int,
        bias: int = GREATEST_LOWER_BOUND,
    ) -> OriginalPosition:
        """Map generated (1-indexed line, 0-indexed column) to original position."""
        if line < 1 or column < 0:
            return OriginalPosition(None, None, None, None)
        line_idx = line - 1
        if line_idx >= len(self._lines):
            return OriginalPosition(None, None, None, None)
        segs = self._lines[line_idx]
        if not segs:
            return OriginalPosition(None, None, None, None)

        # Binary search on gen_col (segs[i][0])
        lo = 0
        hi = len(segs)
        if bias == LEAST_UPPER_BOUND:
            # First segment with gen_col >= column
            while lo < hi:
                mid = (lo + hi) >> 1
                if segs[mid][0] < column:
                    lo = mid + 1
                else:
                    hi = mid
            idx = lo
            if idx >= len(segs):
                return OriginalPosition(None, None, None, None)
        else:
            # GREATEST_LOWER_BOUND: last segment with gen_col <= column
            while lo < hi:
                mid = (lo + hi) >> 1
                if segs[mid][0] <= column:
                    lo = mid + 1
                else:
                    hi = mid
            idx = lo - 1
            if idx < 0:
                return OriginalPosition(None, None, None, None)

        _, s_idx, o_line, o_col, n_idx = segs[idx]
        if s_idx < 0 or s_idx >= len(self.sources):
            return OriginalPosition(None, None, None, None)
        name = self.names[n_idx] if 0 <= n_idx < len(self.names) else None
        return OriginalPosition(
            source=self.sources[s_idx],
            line=o_line + 1,
            column=o_col,
            name=name,
        )

    def generated_position_for(
        self,
        source: str,
        line: int,
        column: int,
        bias: int = GREATEST_LOWER_BOUND,
    ) -> GeneratedPosition:
        """Map original (source, 1-indexed line, 0-indexed column) to generated position."""
        if line < 1 or column < 0:
            return GeneratedPosition(None, None)
        try:
            s_idx = self.sources.index(source)
        except ValueError:
            return GeneratedPosition(None, None)
        rev = self._ensure_reverse_index()
        bucket = rev.get(s_idx)
        if bucket is None:
            return GeneratedPosition(None, None)
        keys, entries = bucket
        target = (line - 1, column)
        if bias == LEAST_UPPER_BOUND:
            pos = bisect.bisect_left(keys, target)
            if pos >= len(entries):
                return GeneratedPosition(None, None)
            _, _, g_line, g_col = entries[pos]
            return GeneratedPosition(g_line + 1, g_col)
        pos = bisect.bisect_right(keys, target) - 1
        if pos < 0:
            return GeneratedPosition(None, None)
        _, _, g_line, g_col = entries[pos]
        return GeneratedPosition(g_line + 1, g_col)


def parse_data_url_sourcemap(url: str) -> dict[str, Any] | None:
    """Decode an inline data:application/json source map URL."""
    if not url.startswith("data:"):
        return None
    body = url[5:]
    comma_idx = body.find(",")
    if comma_idx < 0:
        return None
    header = body[:comma_idx].lower()
    payload = body[comma_idx + 1 :]
    if not header.startswith("application/json"):
        return None
    is_base64 = header.endswith(";base64") or ";base64" in header.split(";")
    try:
        decoded = (
            base64.b64decode(payload).decode("utf-8") if is_base64 else unquote(payload)
        )
        parsed = json.loads(decoded)
        return parsed if isinstance(parsed, dict) else None
    except (ValueError, UnicodeDecodeError):
        return None


def extract_sourcemap_from_source(
    source_text: str,
    script_path: Path,
    *,
    source_root: Path | None = None,
) -> dict[str, Any] | None:
    """Find and load inline or external Source Map v3 referenced by source_text."""
    matches = list(_SOURCE_MAP_COMMENT_RE.finditer(source_text))
    if not matches:
        return None
    url = matches[-1].group(1).strip()
    if url.startswith("data:"):
        return parse_data_url_sourcemap(url)
    if url.startswith("file://"):
        map_path = Path(file_url_to_path(url)).resolve()
    else:
        map_path = (script_path.parent / unquote(url)).resolve()
    if source_root is not None:
        root_resolved = source_root.resolve()
        if not map_path.is_relative_to(root_resolved):
            return None
    try:
        raw = json.loads(map_path.read_text(encoding="utf-8-sig"))
        return raw if isinstance(raw, dict) else None
    except (OSError, ValueError):
        return None


def resolve_sourcemap_source_path(
    raw_map: dict[str, Any],
    source_entry: str,
    script_path: Path,
) -> str:
    """Resolve a source map's `sources[i]` entry relative to `sourceRoot` and `script_path`."""
    if source_entry.startswith("file://"):
        return file_url_to_path(source_entry)
    cleaned = re.sub(r"^webpack://", "", source_entry)
    source_root = str(raw_map.get("sourceRoot") or "")
    if source_root.startswith("file://"):
        source_root = file_url_to_path(source_root)
    candidate = os.path.join(source_root, cleaned) if source_root else cleaned
    if os.path.isabs(candidate):
        return os.path.normpath(candidate)
    return str((script_path.parent / candidate).resolve())
