"""Pure-Python V8 nested range-tree merging (clean-room port of @bcoe/v8-coverage)."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class V8RangeCov:
    """Single V8 coverage range."""

    start_offset: int
    end_offset: int
    count: int


@dataclass(slots=True)
class V8FunctionCov:
    """Single V8 function coverage block."""

    function_name: str
    ranges: list[V8RangeCov]
    is_block_coverage: bool


@dataclass(slots=True)
class V8ScriptCov:
    """Single V8 script coverage record."""

    script_id: str
    url: str
    functions: list[V8FunctionCov]


@dataclass(slots=True)
class V8ProcessCov:
    """Collection of V8 script coverage records."""

    result: list[V8ScriptCov]


def _range_sort_key(r: V8RangeCov) -> tuple[int, int]:
    # Pre-order: smaller startOffset first; on tie, larger endOffset first
    return (r.start_offset, -r.end_offset)


def _func_sort_key(f: V8FunctionCov) -> tuple[int, int]:
    if not f.ranges:
        return (0, 0)
    root = f.ranges[0]
    return (root.start_offset, -root.end_offset)


@dataclass(slots=True)
class RangeTree:
    """Nested delta-encoded V8 coverage range tree."""

    start: int
    end: int
    delta: int
    children: list[RangeTree] = field(default_factory=list)

    @classmethod
    def from_sorted_ranges(cls, ranges: list[V8RangeCov]) -> RangeTree | None:
        """Build a RangeTree from pre-order sorted V8 ranges, ignoring degenerate spans."""
        root: RangeTree | None = None
        stack: list[tuple[RangeTree, int]] = []
        for rng in ranges:
            if rng.end_offset <= rng.start_offset:
                continue
            node = cls(rng.start_offset, rng.end_offset, rng.count, [])
            if root is None:
                root = node
                stack.append((node, rng.count))
                continue
            parent: RangeTree
            parent_count: int
            while True:
                parent, parent_count = stack[-1]
                if rng.start_offset < parent.end:
                    break
                stack.pop()
                if not stack:
                    break
            if not stack:
                continue
            node.delta -= parent_count
            parent.children.append(node)
            stack.append((node, rng.count))
        return root

    def normalize(self) -> None:
        """Merge adjacent siblings with identical deltas and collapse full-span single children."""
        children: list[RangeTree] = []
        cur_end: int | None = None
        head: RangeTree | None = None
        tail: list[RangeTree] = []

        def end_chain() -> None:
            nonlocal head
            assert head is not None
            if tail:
                head.end = tail[-1].end
                for tail_tree in tail:
                    for sub_child in tail_tree.children:
                        sub_child.delta += tail_tree.delta - head.delta
                        head.children.append(sub_child)
                tail.clear()
            head.normalize()
            children.append(head)

        for child in self.children:
            if head is None:
                head = child
            elif child.delta == head.delta and child.start == cur_end:
                tail.append(child)
            else:
                end_chain()
                head = child
            cur_end = child.end
        if head is not None:
            end_chain()

        if len(children) == 1:
            only = children[0]
            if only.start == self.start and only.end == self.end:
                self.delta += only.delta
                self.children = only.children
                return

        self.children = children

    def split(self, value: int) -> RangeTree:
        """Split this tree at `value` (start < value < end), mutating left and returning right."""
        left_child_len = len(self.children)
        mid: RangeTree | None = None
        for idx, child in enumerate(self.children):
            if child.start < value < child.end:
                mid = child.split(value)
                left_child_len = idx + 1
                break
            if child.start >= value:
                left_child_len = idx
                break

        right_children = self.children[left_child_len:]
        del self.children[left_child_len:]
        if mid is not None:
            right_children.insert(0, mid)
        right = RangeTree(value, self.end, self.delta, right_children)
        self.end = value
        return right

    def to_ranges(self) -> list[V8RangeCov]:
        """Flatten the RangeTree back into pre-order sorted V8RangeCov objects."""
        ranges: list[V8RangeCov] = []
        stack: list[tuple[RangeTree, int]] = [(self, 0)]
        while stack:
            cur, parent_count = stack.pop()
            count = parent_count + cur.delta
            ranges.append(V8RangeCov(cur.start, cur.end, count))
            for child in reversed(cur.children):
                stack.append((child, count))
        return ranges


class _StartEventQueue:
    def __init__(self, queue: list[tuple[int, list[tuple[int, RangeTree]]]]) -> None:
        self._queue = queue
        self._next_idx = 0
        self._pending_offset = 0
        self._pending_trees: list[tuple[int, RangeTree]] | None = None

    @classmethod
    def from_parent_trees(cls, parent_trees: list[RangeTree]) -> _StartEventQueue:
        start_to_trees: dict[int, list[tuple[int, RangeTree]]] = {}
        for parent_idx, parent_tree in enumerate(parent_trees):
            for child in parent_tree.children:
                start_to_trees.setdefault(child.start, []).append((parent_idx, child))
        queue = sorted(start_to_trees.items(), key=lambda kv: kv[0])
        return cls(queue)

    def set_pending_offset(self, offset: int) -> None:
        self._pending_offset = offset

    def push_pending_tree(self, item: tuple[int, RangeTree]) -> None:
        if self._pending_trees is None:
            self._pending_trees = []
        self._pending_trees.append(item)

    def next_event(self) -> tuple[int, list[tuple[int, RangeTree]]] | None:
        pending = self._pending_trees
        nxt = self._queue[self._next_idx] if self._next_idx < len(self._queue) else None
        if pending is None:
            self._next_idx += 1
            return nxt
        if nxt is None:
            self._pending_trees = None
            return (self._pending_offset, pending)
        if self._pending_offset < nxt[0]:
            self._pending_trees = None
            return (self._pending_offset, pending)
        if self._pending_offset == nxt[0]:
            self._pending_trees = None
            nxt[1].extend(pending)
        self._next_idx += 1
        return nxt


def _merge_range_trees(trees: list[RangeTree]) -> RangeTree:
    if len(trees) <= 1:
        return trees[0]
    first = trees[0]
    delta = sum(t.delta for t in trees)
    children = _merge_range_tree_children(trees, parent_span=(first.start, first.end))
    return RangeTree(first.start, first.end, delta, children)


def _merge_range_tree_children(
    parent_trees: list[RangeTree],
    *,
    parent_span: tuple[int, int] | None = None,
) -> list[RangeTree]:
    result: list[RangeTree] = []
    queue = _StartEventQueue.from_parent_trees(parent_trees)
    parent_to_nested: dict[int, list[RangeTree]] = {}
    open_start: int | None = None
    open_end: int | None = None

    def flush_open() -> None:
        nonlocal open_start, open_end
        assert open_start is not None and open_end is not None
        if open_end <= open_start:
            parent_to_nested.clear()
            open_start = None
            open_end = None
            return
        matching: list[RangeTree] = []
        for nested in parent_to_nested.values():
            if (
                len(nested) == 1
                and nested[0].start == open_start
                and nested[0].end == open_end
            ):
                matching.append(nested[0])
            else:
                matching.append(RangeTree(open_start, open_end, 0, nested))
        parent_to_nested.clear()
        # Guard against non-shrinking intervals that would otherwise recurse infinitely
        if (
            parent_span is not None
            and open_start <= parent_span[0]
            and open_end >= parent_span[1]
        ):
            total_delta = sum(t.delta for t in matching)
            result.append(RangeTree(open_start, open_end, total_delta, []))
        else:
            result.append(_merge_range_trees(matching))
        open_start = None
        open_end = None

    while True:
        event = queue.next_event()
        if event is None:
            break
        ev_offset, raw_ev_trees = event
        # Skip zero-length or inverted child intervals
        ev_trees = [(p_idx, t) for p_idx, t in raw_ev_trees if t.end > t.start]
        if not ev_trees:
            continue
        if open_end is not None and open_end <= ev_offset:
            flush_open()
        if open_start is None:
            end_val = max(tree.end for _, tree in ev_trees)
            if end_val <= ev_offset:
                continue
            for parent_idx, tree in ev_trees:
                parent_to_nested.setdefault(parent_idx, []).append(tree)
            queue.set_pending_offset(end_val)
            open_start = ev_offset
            open_end = end_val
        else:
            assert open_end is not None
            for parent_idx, tree in ev_trees:
                if tree.end > open_end and tree.start < open_end:
                    right = tree.split(open_end)
                    queue.push_pending_tree((parent_idx, right))
                parent_to_nested.setdefault(parent_idx, []).append(tree)

    if open_start is not None:
        flush_open()
    return result


def normalize_function_cov(func_cov: V8FunctionCov) -> None:
    """Sort and normalize a function's V8 coverage ranges."""
    valid = [r for r in func_cov.ranges if r.end_offset > r.start_offset]
    if not valid:
        func_cov.ranges = []
        return
    valid.sort(key=_range_sort_key)
    tree = RangeTree.from_sorted_ranges(valid)
    if tree is None:
        func_cov.ranges = []
        return
    tree.normalize()
    func_cov.ranges = tree.to_ranges()


def merge_function_covs(func_covs: list[V8FunctionCov]) -> V8FunctionCov:
    """Merge function coverages sharing the same root offset span."""
    if len(func_covs) == 1:
        merged = func_covs[0]
        normalize_function_cov(merged)
        return merged

    trees: list[RangeTree] = []
    for fc in func_covs:
        valid = [r for r in fc.ranges if r.end_offset > r.start_offset]
        if not valid:
            continue
        valid.sort(key=_range_sort_key)
        tree = RangeTree.from_sorted_ranges(valid)
        if tree is not None:
            trees.append(tree)

    if not trees:
        return V8FunctionCov(
            function_name=func_covs[0].function_name,
            ranges=[],
            is_block_coverage=False,
        )

    merged_tree = _merge_range_trees(trees)
    merged_tree.normalize()
    ranges = merged_tree.to_ranges()
    is_block = not (len(ranges) == 1 and ranges[0].count == 0)
    return V8FunctionCov(
        function_name=func_covs[0].function_name,
        ranges=ranges,
        is_block_coverage=is_block,
    )


def merge_script_covs(script_covs: list[V8ScriptCov]) -> V8ScriptCov:
    """Merge script coverages sharing the same URL."""
    if len(script_covs) == 1:
        merged = script_covs[0]
        kept: list[V8FunctionCov] = []
        for fn in merged.functions:
            normalize_function_cov(fn)
            if fn.ranges:
                kept.append(fn)
        kept.sort(key=_func_sort_key)
        merged.functions = kept
        return merged

    first = script_covs[0]
    range_to_funcs: dict[tuple[int, int], list[V8FunctionCov]] = {}
    for sc in script_covs:
        for fn in sc.functions:
            valid = [r for r in fn.ranges if r.end_offset > r.start_offset]
            if not valid:
                continue
            valid.sort(key=_range_sort_key)
            fn.ranges = valid
            key = (valid[0].start_offset, valid[0].end_offset)
            existing = range_to_funcs.get(key)
            if existing is None or (not existing[0].is_block_coverage and fn.is_block_coverage):
                range_to_funcs[key] = [fn]
            elif existing[0].is_block_coverage and not fn.is_block_coverage:
                continue
            else:
                existing.append(fn)

    merged_funcs = [
        mf for group in range_to_funcs.values() if (mf := merge_function_covs(group)).ranges
    ]
    merged_funcs.sort(key=_func_sort_key)
    return V8ScriptCov(script_id=first.script_id, url=first.url, functions=merged_funcs)


def merge_process_covs(process_covs: list[V8ProcessCov]) -> V8ProcessCov:
    """Merge multiple V8 process coverages into a single normalized V8ProcessCov."""
    if not process_covs:
        return V8ProcessCov(result=[])

    url_to_scripts: dict[str, list[V8ScriptCov]] = {}
    for pcov in process_covs:
        for sc in pcov.result:
            url_to_scripts.setdefault(sc.url, []).append(sc)

    result = [merge_script_covs(group) for group in url_to_scripts.values()]
    result.sort(key=lambda sc: sc.url)
    for idx, sc in enumerate(result):
        sc.script_id = str(idx)
    return V8ProcessCov(result=result)


def _strict_nonneg_int(val: Any) -> int | None:
    if type(val) is int:
        return val if val >= 0 else None
    if isinstance(val, float) and math.isfinite(val) and val.is_integer() and val >= 0:
        return int(val)
    return None


def parse_raw_v8_process_cov(payload: dict[str, Any]) -> V8ProcessCov:
    """Parse a raw Node V8 coverage JSON dict into a V8ProcessCov."""
    raw_results = payload.get("result")
    if not isinstance(raw_results, list):
        return V8ProcessCov(result=[])
    scripts: list[V8ScriptCov] = []
    for item in raw_results:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "")
        script_id = str(item.get("scriptId") or "0")
        raw_funcs = item.get("functions")
        if not isinstance(raw_funcs, list):
            raw_funcs = []
        funcs: list[V8FunctionCov] = []
        for fn in raw_funcs:
            if not isinstance(fn, dict):
                continue
            raw_ranges = fn.get("ranges")
            if not isinstance(raw_ranges, list):
                raw_ranges = []
            ranges: list[V8RangeCov] = []
            for rng in raw_ranges:
                if not isinstance(rng, dict):
                    continue
                s_off = _strict_nonneg_int(rng.get("startOffset", 0))
                e_off = _strict_nonneg_int(rng.get("endOffset", 0))
                cnt = _strict_nonneg_int(rng.get("count", 0))
                if s_off is None or e_off is None or cnt is None or e_off <= s_off:
                    continue
                ranges.append(
                    V8RangeCov(
                        start_offset=s_off,
                        end_offset=e_off,
                        count=cnt,
                    )
                )
            if ranges:
                funcs.append(
                    V8FunctionCov(
                        function_name=str(fn.get("functionName") or ""),
                        ranges=ranges,
                        is_block_coverage=bool(fn.get("isBlockCoverage", False)),
                    )
                )
        scripts.append(V8ScriptCov(script_id=script_id, url=url, functions=funcs))
    return V8ProcessCov(result=scripts)
