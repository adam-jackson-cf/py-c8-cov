"""TypeScript/JavaScript workspace, tsconfig paths, package.json exports, and barrel resolver."""

from __future__ import annotations

import contextlib
import json
import posixpath
import re
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from .models import ReachabilityKind
from .paths import SKIP_WALK_DIRS

_RESOLVE_EXTS: tuple[str, ...] = (
    ".ts",
    ".tsx",
    ".mts",
    ".cts",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
)

_EXT_SWAP: dict[str, tuple[str, ...]] = {
    ".js": (".ts", ".tsx", ".js", ".jsx"),
    ".jsx": (".tsx", ".ts", ".jsx", ".js"),
    ".mjs": (".mts", ".mjs", ".ts"),
    ".cjs": (".cts", ".cjs", ".ts"),
}

_DIST_PREFIXES: tuple[str, ...] = (
    "dist/",
    "esm/",
    "cjs/",
    "lib/",
    "build/",
    "out/",
    "types/",
)

# Fast literal-prefix import/re-export extraction (enables C Boyer-Moore skipping)
_IMPORT_COMBINED_RE = re.compile(
    r"""import(?:[ \t]+(?:type[ \t]+)?(?:(?:\*(?:[ \t]+as[ \t]+[A-Za-z_$][\w$]*)?|\{[^}]{0,8000}\}|[A-Za-z_$][\w$]*(?:[ \t]*,[ \t]*(?:\{[^}]{0,8000}\}|\*[ \t]+as[ \t]+[A-Za-z_$][\w$]*))?)\s+from[ \t]+)?['"]([^'"]+)['"]|\s*\(\s*['"]([^'"]+)['"]\s*[,)])"""
)
_STATIC_REEXPORT_LIT_RE = re.compile(
    r"""export[ \t]+(?:type[ \t]+)?(?:\*(?:[ \t]+as[ \t]+[A-Za-z_$][\w$]*)?|\{[^}]{0,8000}\})\s+from[ \t]+['"]([^'"]+)['"]"""
)
_DYN_REQUIRE_CALL_RE = re.compile(r"""require(?:\.resolve)?\s*\(\s*['"]([^'"]+)['"]\s*[,)]""")
_DYN_MOCK_CALL_RE = re.compile(r"""(?:(?:vi|jest)\.mock|mock\.module)\s*\(\s*['"]([^'"]+)['"]\s*[,)]""")
_SAME_DIR_TEST_SUFFIX_RE = re.compile(
    r"(?:\.(?:test|spec|e2e|e2e-spec|integration|integration-test|unit|test-d)|-(?:test|spec))\.[cm]?[jt]sx?$"
)


def strip_jsonc(text: str) -> str:
    """Strip // comments, /* */ comments, and trailing commas from JSONC text."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == '"':
            out.append(ch)
            i += 1
            while i < n:
                c = text[i]
                out.append(c)
                if c == "\\":
                    i += 1
                    if i < n:
                        out.append(text[i])
                    i += 1
                    continue
                if c == '"':
                    i += 1
                    break
                i += 1
            continue
        if ch == "/" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "/":
                i += 2
                while i < n and text[i] != "\n":
                    i += 1
                continue
            if nxt == "*":
                i += 2
                while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                    i += 1
                i += 2
                continue
        out.append(ch)
        i += 1

    no_comments = "".join(out)
    # Remove trailing commas before } or ] outside strings
    res: list[str] = []
    i = 0
    n = len(no_comments)
    while i < n:
        ch = no_comments[i]
        if ch == '"':
            res.append(ch)
            i += 1
            while i < n:
                c = no_comments[i]
                res.append(c)
                if c == "\\":
                    i += 1
                    if i < n:
                        res.append(no_comments[i])
                    i += 1
                    continue
                if c == '"':
                    i += 1
                    break
                i += 1
            continue
        if ch == ",":
            j = i + 1
            while j < n and no_comments[j] in " \t\r\n":
                j += 1
            if j < n and no_comments[j] in ("}", "]"):
                i += 1
                continue
        res.append(ch)
        i += 1
    return "".join(res)


def parse_jsonc(text: str) -> dict[str, Any]:
    """Parse a JSONC string (tsconfig.json) into a dict."""
    cleaned = strip_jsonc(text.lstrip("\ufeff"))
    data = json.loads(cleaned)
    return data if isinstance(data, dict) else {}


def parse_pnpm_workspace_yaml(text: str) -> list[str]:
    """Minimal zero-dep extractor for `packages:` glob list in pnpm-workspace.yaml."""
    patterns: list[str] = []
    in_packages = False
    packages_indent = 0
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        m_header = re.match(r"^(\s*)packages\s*:\s*$", line)
        if m_header:
            in_packages = True
            packages_indent = len(m_header.group(1))
            continue
        if in_packages:
            indent = len(line) - len(line.lstrip())
            if indent <= packages_indent and not line.lstrip().startswith("-"):
                in_packages = False
                continue
            m = re.match(r"^\s*-\s*['\"]?([^'\"]+)['\"]?\s*$", line)
            if m:
                pat = m.group(1).strip()
                if pat and not pat.startswith("!"):
                    patterns.append(pat)
    return patterns


@dataclass(slots=True)
class TsConfigPaths:
    """Resolved tsconfig baseUrl and path alias mappings."""

    config_dir: str  # POSIX path relative to repo_root ("" for root)
    base_url: str | None = None  # POSIX path relative to repo_root
    paths: dict[str, list[str]] = field(default_factory=dict)


@dataclass(slots=True)
class WorkspacePackage:
    """Metadata for a workspace package discovered via package.json."""

    name: str
    rel_dir: str  # POSIX path relative to repo_root ("" for root)
    exports: dict[str, list[str]] = field(default_factory=dict)
    imports: dict[str, list[str]] = field(default_factory=dict)
    main: str | None = None
    module: str | None = None
    source: str | None = None


def _flatten_export_target(target: Any) -> list[str]:
    """Extract ordered candidate relative paths from a package.json exports/imports condition value."""
    if isinstance(target, str):
        return [target]
    if isinstance(target, list):
        out: list[str] = []
        for item in target:
            out.extend(_flatten_export_target(item))
        return out
    if isinstance(target, dict):
        # Prefer source/import/default/module/development/require/types in order
        priority = (
            "source",
            "development",
            "import",
            "module",
            "default",
            "require",
            "node",
            "browser",
            "types",
        )
        out = []
        seen: set[str] = set()
        for key in priority:
            if key in target:
                for p in _flatten_export_target(target[key]):
                    if p not in seen:
                        seen.add(p)
                        out.append(p)
        for key, val in target.items():
            if key not in priority:
                for p in _flatten_export_target(val):
                    if p not in seen:
                        seen.add(p)
                        out.append(p)
        return out
    return []


def _parse_exports_map(raw_exports: Any) -> dict[str, list[str]]:
    if isinstance(raw_exports, str):
        return {".": [raw_exports]}
    if not isinstance(raw_exports, dict):
        return {}
    # Conditional root exports (keys don't start with '.')
    if raw_exports and all(not str(k).startswith(".") for k in raw_exports):
        targets = _flatten_export_target(raw_exports)
        return {".": targets} if targets else {}
    result: dict[str, list[str]] = {}
    for subpath, val in raw_exports.items():
        if not isinstance(subpath, str):
            continue
        targets = _flatten_export_target(val)
        if targets:
            result[subpath] = targets
    return result


def _parse_imports_map(raw_imports: Any) -> dict[str, list[str]]:
    if not isinstance(raw_imports, dict):
        return {}
    result: dict[str, list[str]] = {}
    for subpath, val in raw_imports.items():
        if not isinstance(subpath, str):
            continue
        targets = _flatten_export_target(val)
        if targets:
            result[subpath] = targets
    return result


def _posix_join(base: str, rel: str) -> str:
    cleaned_rel = rel.replace("\\", "/")
    while cleaned_rel.startswith("./"):
        cleaned_rel = cleaned_rel[2:]
    combined = f"{base}/{cleaned_rel}" if base else cleaned_rel
    norm = posixpath.normpath(combined)
    if norm == ".":
        return ""
    if norm == ".." or norm.startswith("../"):
        return norm
    return norm.lstrip("/")


_MAX_CONFIG_FILE_BYTES = 2 * 1024 * 1024  # 2 MiB cap for manifest/tsconfig reads
_MAX_TSCONFIG_EXTENDS_DEPTH = 16


def _resolve_safe_in_repo(
    target: Path,
    resolved_root: Path,
    *,
    expect_file: bool = True,
) -> Path | None:
    """Resolve `target` strictly inside `resolved_root` without traversing any symlinks."""
    try:
        if target.is_symlink():
            return None
        # Check intermediate path segments under resolved_root for symlinks
        probe = target if target.is_absolute() else (resolved_root / target)
        cur = probe
        # Walk up until we reach resolved_root or filesystem root
        for _ in range(128):
            if cur == resolved_root:
                break
            if cur.is_symlink():
                return None
            parent = cur.parent
            if parent == cur:
                break
            cur = parent
        resolved = probe.resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_relative_to(resolved_root):
        return None
    if expect_file:
        return resolved if resolved.is_file() else None
    return resolved if resolved.is_dir() else None


def _read_bounded_config_text(
    target: Path,
    resolved_root: Path,
    *,
    allowed_rel_files: frozenset[str] | None = None,
    max_bytes: int = _MAX_CONFIG_FILE_BYTES,
    warnings: list[str] | None = None,
) -> tuple[Path, str] | None:
    """Safely read a bounded in-repo config file after checking containment and allowlist."""
    resolved = _resolve_safe_in_repo(target, resolved_root, expect_file=True)
    if resolved is None:
        return None
    try:
        rel = resolved.relative_to(resolved_root).as_posix()
    except ValueError:
        return None
    if allowed_rel_files is not None and rel not in allowed_rel_files:
        return None
    try:
        with resolved.open("rb") as fh:
            raw = fh.read(max_bytes + 1)
    except OSError:
        return None
    if len(raw) > max_bytes:
        if warnings is not None:
            warnings.append(
                f"config_file_too_large: {rel} exceeded {max_bytes} bytes and was skipped"
            )
        return None
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    return (resolved, raw.decode("utf-8", errors="replace"))


def _normalize_allowed_config_files(
    allowed: Iterable[str] | None,
) -> frozenset[str] | None:
    if allowed is None:
        return None
    normalized: set[str] = set()
    for item in allowed:
        cleaned = str(item).replace("\\", "/").strip()
        while cleaned.startswith("./"):
            cleaned = cleaned[2:]
        if not cleaned or cleaned.startswith("/"):
            continue
        parts = cleaned.split("/")
        if ".." in parts:
            continue
        normalized.add(PurePosixPath(cleaned).as_posix())
    return frozenset(normalized)


_CONFIG_FILE_NAMES: tuple[str, ...] = (
    "tsconfig.json",
    "tsconfig.base.json",
    "tsconfig.app.json",
    "jsconfig.json",
)


def _resolve_config_candidate(candidate: Path, resolved_root: Path) -> Path | None:
    """Resolve a tsconfig/jsconfig `extends` or `references` path strictly inside resolved_root."""
    if _resolve_safe_in_repo(candidate, resolved_root, expect_file=True) is not None:
        return candidate
    if (
        candidate.suffix.lower() != ".json"
        and _resolve_safe_in_repo(
            candidate.with_suffix(".json"), resolved_root, expect_file=True
        )
        is not None
    ):
        return candidate.with_suffix(".json")
    if _resolve_safe_in_repo(candidate, resolved_root, expect_file=False) is not None:
        for cfg_name in ("tsconfig.json", "jsconfig.json"):
            nested = candidate / cfg_name
            if _resolve_safe_in_repo(nested, resolved_root, expect_file=True) is not None:
                return nested
    return None


def _merge_tsconfig_paths(
    dest: dict[str, list[str]],
    incoming: dict[str, list[str]],
    *,
    override: bool = True,
) -> None:
    for pattern, targets in incoming.items():
        if override or pattern not in dest:
            dest[pattern] = list(targets)
        else:
            existing = dest[pattern]
            for t in targets:
                if t not in existing:
                    existing.append(t)


def _load_tsconfig_recursive(
    cfg_path: Path,
    repo_root: Path,
    visited: set[Path],
    *,
    allowed_rel_files: frozenset[str] | None = None,
    max_config_bytes: int = _MAX_CONFIG_FILE_BYTES,
    max_depth: int = _MAX_TSCONFIG_EXTENDS_DEPTH,
    warnings: list[str] | None = None,
    _depth: int = 0,
) -> tuple[str | None, dict[str, list[str]]]:
    """Load baseUrl and paths from tsconfig/jsconfig following `extends` and `references` strictly inside repo_root."""
    resolved_root = repo_root.resolve()
    if _depth > max_depth:
        if warnings is not None:
            try:
                label = cfg_path.resolve().relative_to(resolved_root).as_posix()
            except (OSError, ValueError):
                label = str(cfg_path)
            warnings.append(
                f"tsconfig_depth_limit: {label} exceeded max inheritance depth ({max_depth})"
            )
        return (None, {})
    loaded = _read_bounded_config_text(
        cfg_path,
        resolved_root,
        allowed_rel_files=allowed_rel_files,
        max_bytes=max_config_bytes,
        warnings=warnings,
    )
    if loaded is None:
        return (None, {})
    resolved, raw_text = loaded
    if resolved in visited:
        return (None, {})
    visited.add(resolved)

    try:
        data = parse_jsonc(raw_text)
    except ValueError:
        return (None, {})

    base_url: str | None = None
    paths: dict[str, list[str]] = {}

    # 1. Follow `extends` (string or list of strings in TS 5+), strictly contained within repo_root
    extends_val = data.get("extends")
    extends_list: list[str] = []
    if isinstance(extends_val, str):
        extends_list = [extends_val]
    elif isinstance(extends_val, list):
        extends_list = [str(e) for e in extends_val if isinstance(e, str)]

    for ext in extends_list:
        if ext.startswith("."):
            parent_cfg = _resolve_config_candidate(resolved.parent / ext, resolved_root)
            if parent_cfg is not None:
                p_base, p_paths = _load_tsconfig_recursive(
                    parent_cfg,
                    resolved_root,
                    visited,
                    allowed_rel_files=allowed_rel_files,
                    max_config_bytes=max_config_bytes,
                    max_depth=max_depth,
                    warnings=warnings,
                    _depth=_depth + 1,
                )
                if p_base is not None:
                    base_url = p_base
                _merge_tsconfig_paths(paths, p_paths, override=True)

    # 2. Follow solution-style `references` (e.g., {"files": [], "references": [{"path": "./tsconfig.app.json"}]})
    refs_val = data.get("references")
    if isinstance(refs_val, list):
        for ref in refs_val:
            if not isinstance(ref, dict):
                continue
            ref_raw = ref.get("path")
            if not isinstance(ref_raw, str) or not ref_raw.strip():
                continue
            ref_str = ref_raw.strip()
            if ref_str.startswith("/"):
                continue
            ref_cfg = _resolve_config_candidate(resolved.parent / ref_str, resolved_root)
            if ref_cfg is not None:
                r_base, r_paths = _load_tsconfig_recursive(
                    ref_cfg,
                    resolved_root,
                    visited,
                    allowed_rel_files=allowed_rel_files,
                    max_config_bytes=max_config_bytes,
                    max_depth=max_depth,
                    warnings=warnings,
                    _depth=_depth + 1,
                )
                if base_url is None and r_base is not None:
                    base_url = r_base
                _merge_tsconfig_paths(paths, r_paths, override=False)

    # 3. Apply current config's own compilerOptions (overrides extends and references)
    compiler_opts = data.get("compilerOptions")
    if isinstance(compiler_opts, dict):
        try:
            cfg_rel_dir = resolved.parent.relative_to(resolved_root).as_posix()
            if cfg_rel_dir == ".":
                cfg_rel_dir = ""
        except ValueError:
            cfg_rel_dir = ""

        raw_base = compiler_opts.get("baseUrl")
        if isinstance(raw_base, str) and raw_base.strip():
            base_url = _posix_join(cfg_rel_dir, raw_base.strip())

        raw_paths = compiler_opts.get("paths")
        if isinstance(raw_paths, dict):
            anchor = base_url if base_url is not None else cfg_rel_dir
            for pattern, targets in raw_paths.items():
                if not isinstance(pattern, str) or not isinstance(targets, list):
                    continue
                resolved_targets: list[str] = []
                for t in targets:
                    if isinstance(t, str) and t.strip():
                        resolved_targets.append(_posix_join(anchor, t.strip()))
                if resolved_targets:
                    paths[pattern] = resolved_targets

    return (base_url, paths)


class WorkspaceResolver:
    """Fast TS/JS module resolver backed by in-memory file set, package.json, and tsconfig."""

    def __init__(
        self,
        repo_root: Path,
        all_files: set[str],
        *,
        allowed_config_files: Iterable[str] | None = None,
        load_disk_manifests: bool = True,
        max_config_bytes: int = _MAX_CONFIG_FILE_BYTES,
        max_extends_depth: int = _MAX_TSCONFIG_EXTENDS_DEPTH,
    ) -> None:
        self.repo_root = repo_root.resolve()
        self.all_files = all_files
        self._allowed_config_files: frozenset[str] | None = _normalize_allowed_config_files(
            allowed_config_files
        )
        self._load_disk_manifests = load_disk_manifests
        self._max_config_bytes = max_config_bytes
        self._max_extends_depth = max_extends_depth
        self.warnings: list[str] = []
        self.packages_by_name: dict[str, WorkspacePackage] = {}
        self.packages_by_dir: dict[str, WorkspacePackage] = {}
        self.tsconfigs_by_dir: dict[str, TsConfigPaths] = {}
        self._resolve_cache: dict[tuple[str, str], str | None] = {}
        self._index_workspace()

    def _add_warning(self, msg: str) -> None:
        if msg not in self.warnings:
            self.warnings.append(msg)

    def _index_workspace(self) -> None:
        if not self._load_disk_manifests:
            return

        if self._allowed_config_files is not None:
            self._index_from_allowlist(self._allowed_config_files)
            return

        pkg_dirs: set[Path] = {self.repo_root}

        # Check root package.json workspaces and pnpm-workspace.yaml (strictly contained & bounded)
        workspace_globs: list[str] = []
        root_warnings: list[str] = []
        root_pkg_loaded = _read_bounded_config_text(
            self.repo_root / "package.json",
            self.repo_root,
            max_bytes=self._max_config_bytes,
            warnings=root_warnings,
        )
        for w in root_warnings:
            self._add_warning(w)
        if root_pkg_loaded is not None:
            try:
                data = json.loads(root_pkg_loaded[1])
                if isinstance(data, dict):
                    ws = data.get("workspaces")
                    if isinstance(ws, list):
                        workspace_globs.extend(str(g) for g in ws if isinstance(g, str))
                    elif isinstance(ws, dict) and isinstance(ws.get("packages"), list):
                        workspace_globs.extend(
                            str(g) for g in ws["packages"] if isinstance(g, str)
                        )
            except ValueError:
                pass

        pnpm_warnings: list[str] = []
        pnpm_loaded = _read_bounded_config_text(
            self.repo_root / "pnpm-workspace.yaml",
            self.repo_root,
            max_bytes=self._max_config_bytes,
            warnings=pnpm_warnings,
        )
        for w in pnpm_warnings:
            self._add_warning(w)
        if pnpm_loaded is not None:
            workspace_globs.extend(parse_pnpm_workspace_yaml(pnpm_loaded[1]))

        for pat in workspace_globs:
            pat_clean = pat.strip().replace("\\", "/").rstrip("/")
            while pat_clean.startswith("./"):
                pat_clean = pat_clean[2:]
            pat_parts = [p for p in pat_clean.split("/") if p]
            if (
                not pat_clean
                or pat_clean in (".", "..")
                or pat_clean.startswith(("!", "/"))
                or ".." in pat_parts
                or any(seg in SKIP_WALK_DIRS for seg in pat_parts)
            ):
                continue
            try:
                for match in self.repo_root.glob(pat_clean):
                    safe_dir = _resolve_safe_in_repo(match, self.repo_root, expect_file=False)
                    if safe_dir is None:
                        continue
                    rel_parts = safe_dir.relative_to(self.repo_root).parts
                    if any(seg in SKIP_WALK_DIRS for seg in rel_parts):
                        continue
                    if (
                        _resolve_safe_in_repo(
                            safe_dir / "package.json", self.repo_root, expect_file=True
                        )
                        is not None
                    ):
                        pkg_dirs.add(safe_dir)
            except ValueError:
                continue

        # Also scan shallow monorepo folders (packages/, apps/, libs/, modules/, extensions/)
        for parent_name in ("packages", "apps", "libs", "modules", "extensions"):
            parent_dir = _resolve_safe_in_repo(
                self.repo_root / parent_name, self.repo_root, expect_file=False
            )
            if parent_dir is None:
                continue
            try:
                for entry in parent_dir.iterdir():
                    if entry.name in SKIP_WALK_DIRS:
                        continue
                    safe_entry = _resolve_safe_in_repo(entry, self.repo_root, expect_file=False)
                    if safe_entry is None:
                        continue
                    if (
                        _resolve_safe_in_repo(
                            safe_entry / "package.json", self.repo_root, expect_file=True
                        )
                        is not None
                    ):
                        pkg_dirs.add(safe_entry)
                    # One extra level for scoped dirs (e.g., packages/@scope/pkg)
                    try:
                        for sub in safe_entry.iterdir():
                            if sub.name in SKIP_WALK_DIRS:
                                continue
                            safe_sub = _resolve_safe_in_repo(
                                sub, self.repo_root, expect_file=False
                            )
                            if (
                                safe_sub is not None
                                and _resolve_safe_in_repo(
                                    safe_sub / "package.json",
                                    self.repo_root,
                                    expect_file=True,
                                )
                                is not None
                            ):
                                pkg_dirs.add(safe_sub)
                    except OSError:
                        pass
            except OSError:
                pass

        for pkg_dir in sorted(pkg_dirs):
            self._register_package_dir(pkg_dir)

        # Register root and package tsconfig.json / jsconfig.json files
        for pkg_dir in sorted(pkg_dirs):
            rel_dir = ""
            with contextlib.suppress(ValueError):
                rel_dir = pkg_dir.relative_to(self.repo_root).as_posix()
                if rel_dir == ".":
                    rel_dir = ""
            for cfg_name in _CONFIG_FILE_NAMES:
                cfg_path = pkg_dir / cfg_name
                if (
                    _resolve_safe_in_repo(cfg_path, self.repo_root, expect_file=True)
                    is not None
                ):
                    self._register_tsconfig(pkg_dir, cfg_path)
                    if rel_dir in self.tsconfigs_by_dir:
                        break

    def _index_from_allowlist(self, allowed: frozenset[str]) -> None:
        """Index packages and tsconfig/jsconfig exclusively from caller-vetted in-repo relative paths."""
        pkg_dirs: set[Path] = set()
        tsconfig_candidates: dict[str, dict[str, Path]] = {}

        for rel in sorted(allowed):
            posix = PurePosixPath(rel)
            name = posix.name
            parent_rel = "" if posix.parent.as_posix() == "." else posix.parent.as_posix()
            parent_dir = self.repo_root / parent_rel if parent_rel else self.repo_root
            if name == "package.json":
                pkg_dirs.add(parent_dir)
            elif name in _CONFIG_FILE_NAMES:
                tsconfig_candidates.setdefault(parent_rel, {})[name] = self.repo_root / rel

        for pkg_dir in sorted(pkg_dirs):
            self._register_package_dir(pkg_dir)

        for parent_rel, by_name in sorted(tsconfig_candidates.items()):
            parent_dir = self.repo_root / parent_rel if parent_rel else self.repo_root
            for cfg_name in _CONFIG_FILE_NAMES:
                if cfg_name in by_name:
                    self._register_tsconfig(parent_dir, by_name[cfg_name])
                    if parent_rel in self.tsconfigs_by_dir:
                        break

    def _register_package_dir(self, pkg_dir: Path) -> None:
        safe_dir = _resolve_safe_in_repo(pkg_dir, self.repo_root, expect_file=False)
        if safe_dir is None:
            return
        pkg_warnings: list[str] = []
        loaded = _read_bounded_config_text(
            safe_dir / "package.json",
            self.repo_root,
            allowed_rel_files=self._allowed_config_files,
            max_bytes=self._max_config_bytes,
            warnings=pkg_warnings,
        )
        for w in pkg_warnings:
            self._add_warning(w)
        if loaded is None:
            return
        try:
            data = json.loads(loaded[1])
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        try:
            rel_dir = safe_dir.relative_to(self.repo_root).as_posix()
            if rel_dir == ".":
                rel_dir = ""
        except ValueError:
            return

        name = str(data.get("name") or "")
        pkg = WorkspacePackage(
            name=name,
            rel_dir=rel_dir,
            exports=_parse_exports_map(data.get("exports")),
            imports=_parse_imports_map(data.get("imports")),
            main=str(data["main"]) if isinstance(data.get("main"), str) else None,
            module=str(data["module"]) if isinstance(data.get("module"), str) else None,
            source=str(data["source"]) if isinstance(data.get("source"), str) else None,
        )
        self.packages_by_dir[rel_dir] = pkg
        if name:
            self.packages_by_name[name] = pkg

    def _register_tsconfig(self, pkg_dir: Path, cfg_path: Path) -> None:
        safe_dir = _resolve_safe_in_repo(pkg_dir, self.repo_root, expect_file=False)
        if safe_dir is None:
            return
        try:
            rel_dir = safe_dir.relative_to(self.repo_root).as_posix()
            if rel_dir == ".":
                rel_dir = ""
        except ValueError:
            return
        ts_warnings: list[str] = []
        base_url, paths = _load_tsconfig_recursive(
            cfg_path,
            self.repo_root,
            set(),
            allowed_rel_files=self._allowed_config_files,
            max_config_bytes=self._max_config_bytes,
            max_depth=self._max_extends_depth,
            warnings=ts_warnings,
        )
        for w in ts_warnings:
            self._add_warning(w)
        if base_url is not None or paths:
            self.tsconfigs_by_dir[rel_dir] = TsConfigPaths(
                config_dir=rel_dir,
                base_url=base_url,
                paths=paths,
            )

    def _probe_file(self, candidate: str) -> str | None:
        """Probe candidate path against all_files (exact, ext swap, ext append, directory index)."""
        norm = candidate.replace("\\", "/")
        if norm.startswith("/"):
            return None
        while norm.startswith("./"):
            norm = norm.removeprefix("./")
        if norm:
            norm = posixpath.normpath(norm)
            if norm == ".":
                norm = ""
            elif norm == ".." or norm.startswith("../") or ".." in norm.split("/"):
                return None

        # 1. Exact file match
        if norm in self.all_files:
            return norm

        # 2. TypeScript ESM extension swap (.js -> .ts/.tsx, .mjs -> .mts, .cjs -> .cts)
        for js_ext, replacements in _EXT_SWAP.items():
            if norm.endswith(js_ext):
                stem = norm[: -len(js_ext)]
                for rep in replacements:
                    cand = stem + rep
                    if cand in self.all_files:
                        return cand

        # 3. Extension append
        for ext in _RESOLVE_EXTS:
            cand = norm + ext
            if cand in self.all_files:
                return cand

        # 4. Directory index resolution (e.g., `from '.'` -> `index.ts`)
        dir_prefix = f"{norm}/" if norm else ""
        for ext in _RESOLVE_EXTS:
            cand = f"{dir_prefix}index{ext}"
            if cand in self.all_files:
                return cand

        return None

    def _probe_with_source_fallback(self, pkg_rel_dir: str, rel_target: str) -> str | None:
        """Probe a package.json target path, falling back from dist/esm/cjs/lib to src/ or package root."""
        cleaned = rel_target.replace("\\", "/")
        if cleaned.startswith("./"):
            cleaned = cleaned[2:]

        direct = self._probe_file(_posix_join(pkg_rel_dir, cleaned))
        if direct is not None:
            return direct

        # Map dist/esm/cjs/lib/build build output targets back to src/ or root when unbuilt
        for prefix in _DIST_PREFIXES:
            if cleaned.startswith(prefix):
                tail = cleaned[len(prefix) :]
                # Strip nested esm/ or cjs/ (e.g., dist/esm/middleware.js -> middleware.js)
                for inner in ("esm/", "cjs/", "mjs/", "umd/", "system/"):
                    if tail.startswith(inner):
                        tail = tail[len(inner) :]
                for base_sub in ("src/", ""):
                    hit = self._probe_file(_posix_join(pkg_rel_dir, f"{base_sub}{tail}"))
                    if hit is not None:
                        return hit
        return None

    def _nearest_tsconfigs(self, importer_dir: str) -> list[TsConfigPaths]:
        configs: list[TsConfigPaths] = []
        cur = importer_dir
        while True:
            cfg = self.tsconfigs_by_dir.get(cur)
            if cfg is not None:
                configs.append(cfg)
            if not cur:
                break
            cur = cur.rsplit("/", 1)[0] if "/" in cur else ""
        return configs

    def _nearest_package(self, importer_dir: str) -> WorkspacePackage | None:
        cur = importer_dir
        while True:
            pkg = self.packages_by_dir.get(cur)
            if pkg is not None:
                return pkg
            if not cur:
                break
            cur = cur.rsplit("/", 1)[0] if "/" in cur else ""
        return None

    def _match_wildcard(self, pattern: str, spec: str) -> str | None:
        if "*" not in pattern:
            return "" if pattern == spec else None
        prefix, suffix = pattern.split("*", 1)
        if spec.startswith(prefix) and spec.endswith(suffix) and len(spec) >= len(prefix) + len(suffix):
            return spec[len(prefix) : len(spec) - len(suffix) if suffix else len(spec)]
        return None

    def _resolve_package_specifier(self, spec: str) -> str | None:
        # Match longest workspace package name prefix
        pkg: WorkspacePackage | None = None
        subpath = ""
        if spec in self.packages_by_name:
            pkg = self.packages_by_name[spec]
            subpath = "."
        else:
            # Handle scoped (@scope/name/sub) or unscoped (name/sub)
            parts = spec.split("/")
            if spec.startswith("@") and len(parts) >= 2:
                pkg_name = f"{parts[0]}/{parts[1]}"
                pkg = self.packages_by_name.get(pkg_name)
                if pkg is not None:
                    subpath = "./" + "/".join(parts[2:]) if len(parts) > 2 else "."
            elif len(parts) >= 1:
                pkg_name = parts[0]
                pkg = self.packages_by_name.get(pkg_name)
                if pkg is not None:
                    subpath = "./" + "/".join(parts[1:]) if len(parts) > 1 else "."

        if pkg is None:
            return None

        # 1. Exact or wildcard match in package.json `exports`
        if pkg.exports:
            if subpath in pkg.exports:
                for target in pkg.exports[subpath]:
                    hit = self._probe_with_source_fallback(pkg.rel_dir, target)
                    if hit is not None:
                        return hit
            # Wildcard exports (sorted by specificity: longest prefix first)
            wildcard_entries = [
                (pat, targets) for pat, targets in pkg.exports.items() if "*" in pat
            ]
            wildcard_entries.sort(key=lambda kv: len(kv[0]), reverse=True)
            for pat, targets in wildcard_entries:
                matched = self._match_wildcard(pat, subpath)
                if matched is not None:
                    for target in targets:
                        expanded = target.replace("*", matched)
                        hit = self._probe_with_source_fallback(pkg.rel_dir, expanded)
                        if hit is not None:
                            return hit

        # 2. Root import: check `source`, `module`, `main`, `src/index`, `index`
        if subpath == ".":
            for entry in (pkg.source, pkg.module, pkg.main):
                if entry:
                    hit = self._probe_with_source_fallback(pkg.rel_dir, entry)
                    if hit is not None:
                        return hit
            for fallback in ("src/index", "index", "src"):
                hit = self._probe_file(_posix_join(pkg.rel_dir, fallback))
                if hit is not None:
                    return hit
        else:
            # Subpath fallback directly inside pkg/src/<subpath> or pkg/<subpath>
            clean_sub = subpath[2:] if subpath.startswith("./") else subpath
            for base_sub in ("src/", ""):
                hit = self._probe_file(_posix_join(pkg.rel_dir, f"{base_sub}{clean_sub}"))
                if hit is not None:
                    return hit

        return None

    def resolve(self, importer_rel: str, specifier: str) -> str | None:
        """Resolve an import/export specifier from `importer_rel` to a repo-relative file path."""
        spec = specifier.strip()
        if not spec or spec.startswith(("node:", "http:", "https:", "data:")):
            return None
        # Strip query/hash suffixes (e.g., `./foo.ts?raw`)
        for sep in ("?", "#"):
            if sep in spec and not spec.startswith("#"):
                spec = spec.split(sep, 1)[0]

        importer_dir = importer_rel.rsplit("/", 1)[0] if "/" in importer_rel else ""
        cache_key = (importer_dir, spec)
        if cache_key in self._resolve_cache:
            return self._resolve_cache[cache_key]

        resolved = self._resolve_uncached(importer_dir, spec)
        self._resolve_cache[cache_key] = resolved
        return resolved

    def _resolve_uncached(self, importer_dir: str, spec: str) -> str | None:
        # 1. Relative imports (./foo, ../bar, ., ..)
        if spec in (".", "..") or spec.startswith(("./", "../")):
            joined = _posix_join(importer_dir, spec)
            return self._probe_file(joined)

        # 2. Package.json subpath #imports
        if spec.startswith("#"):
            pkg = self._nearest_package(importer_dir)
            if pkg is not None and pkg.imports:
                if spec in pkg.imports:
                    for target in pkg.imports[spec]:
                        hit = self._probe_with_source_fallback(pkg.rel_dir, target)
                        if hit is not None:
                            return hit
                for pat, targets in pkg.imports.items():
                    if "*" in pat:
                        matched = self._match_wildcard(pat, spec)
                        if matched is not None:
                            for target in targets:
                                hit = self._probe_with_source_fallback(
                                    pkg.rel_dir, target.replace("*", matched)
                                )
                                if hit is not None:
                                    return hit

        # 3. tsconfig paths & baseUrl (nearest tsconfig up to repo root)
        for cfg in self._nearest_tsconfigs(importer_dir):
            if spec in cfg.paths:
                for target in cfg.paths[spec]:
                    hit = self._probe_file(target)
                    if hit is not None:
                        return hit
            for pat, targets in cfg.paths.items():
                if "*" in pat:
                    matched = self._match_wildcard(pat, spec)
                    if matched is not None:
                        for target in targets:
                            hit = self._probe_file(target.replace("*", matched))
                            if hit is not None:
                                return hit
            if cfg.base_url is not None:
                hit = self._probe_file(_posix_join(cfg.base_url, spec))
                if hit is not None:
                    return hit

        # 4. Workspace package names & conditional exports
        pkg_hit = self._resolve_package_specifier(spec)
        if pkg_hit is not None:
            return pkg_hit

        # 5. Root-relative alias fallback (e.g., `src/foo` or `vs/...` in vscode)
        if not spec.startswith("@"):
            hit = self._probe_file(spec)
            if hit is not None:
                return hit
            hit_src = self._probe_file(f"src/{spec}")
            if hit_src is not None:
                return hit_src

        return None


def extract_import_and_reexport_specifiers(
    source: str,
    *,
    stripped: str | None = None,
) -> tuple[list[str], list[str]]:
    """Extract (import_specifiers, reexport_specifiers) from TS/JS source with zero caps."""
    cleaned = stripped if stripped is not None else source
    reexports: list[str] = []
    seen_re: set[str] = set()
    imports: list[str] = []
    seen_imp: set[str] = set()

    for m in _IMPORT_COMBINED_RE.finditer(cleaned):
        static_spec = m.group(1)
        if static_spec is not None:
            pos = m.start()
            nl = cleaned.rfind("\n", 0, pos)
            prefix = cleaned[nl + 1 : pos]
            if (not prefix or not prefix.strip(" \t")) and static_spec not in seen_imp:
                seen_imp.add(static_spec)
                imports.append(static_spec)
        else:
            dyn_spec = m.group(2)
            if dyn_spec is not None and dyn_spec not in seen_imp:
                seen_imp.add(dyn_spec)
                imports.append(dyn_spec)

    for m in _STATIC_REEXPORT_LIT_RE.finditer(cleaned):
        pos = m.start()
        nl = cleaned.rfind("\n", 0, pos)
        prefix = cleaned[nl + 1 : pos]
        if not prefix or not prefix.strip(" \t"):
            spec = m.group(1)
            if spec not in seen_re:
                seen_re.add(spec)
                reexports.append(spec)

    for m in _DYN_REQUIRE_CALL_RE.finditer(cleaned):
        spec = m.group(1)
        if spec not in seen_imp:
            seen_imp.add(spec)
            imports.append(spec)

    if ".mock(" in cleaned or "mock.module(" in cleaned:
        for m in _DYN_MOCK_CALL_RE.finditer(cleaned):
            spec = m.group(1)
            if spec not in seen_imp:
                seen_imp.add(spec)
                imports.append(spec)

    return (imports, reexports)


def compute_static_reachability(
    *,
    prod_files: set[str],
    barrel_files: set[str],
    test_files: set[str],
    file_imports: dict[str, list[str]],
    file_reexports: dict[str, list[str]],
    max_transitive_depth: int = 3,
) -> dict[str, tuple[ReachabilityKind, tuple[str, ...]]]:
    """Compute categorical reachability & linked tests with full barrel traversal and zero edge caps."""
    # Precompute transitive barrel expansion: barrel -> all non-barrel prod files it re-exports
    barrel_cache: dict[str, set[str]] = {}

    def expand_barrel(start: str) -> set[str]:
        cached = barrel_cache.get(start)
        if cached is not None:
            return cached
        reached: set[str] = set()
        visited: set[str] = {start}
        queue: deque[str] = deque([start])
        while queue:
            cur = queue.popleft()
            for nxt in file_reexports.get(cur, ()):
                if nxt in visited:
                    continue
                visited.add(nxt)
                if nxt in prod_files:
                    reached.add(nxt)
                if nxt in barrel_files or nxt in file_reexports:
                    queue.append(nxt)
        barrel_cache[start] = reached
        return reached

    # Track best reachability rank (0=direct, 1=barrel, 2=transitive, 3=same_dir, 4=unreached)
    rank_to_kind: tuple[ReachabilityKind, ...] = (
        "direct",
        "barrel",
        "transitive",
        "same_dir",
        "unreached",
    )
    best_rank: dict[str, int] = dict.fromkeys(prod_files, 4)
    linked_tests: dict[str, set[str]] = {p: set() for p in prod_files}

    # Precompute bounded transitive closure from any prod node (depth 1..max_transitive_depth - 1)
    # so shared utilities (e.g. lifecycle.ts) are traversed once instead of once per test file.
    transitive_cache: dict[str, tuple[str, ...]] = {}

    def expand_transitive(start: str) -> tuple[str, ...]:
        cached = transitive_cache.get(start)
        if cached is not None:
            return cached
        if max_transitive_depth <= 1:
            transitive_cache[start] = ()
            return ()
        reached: list[str] = []
        visited_t: set[str] = {start}
        queue_t: deque[tuple[str, int]] = deque([(start, 1)])
        while queue_t:
            node, depth = queue_t.popleft()
            next_depth = depth + 1
            for nxt in file_imports.get(node, ()):
                if nxt in visited_t:
                    continue
                visited_t.add(nxt)
                if nxt in prod_files:
                    reached.append(nxt)
                    if next_depth < max_transitive_depth:
                        queue_t.append((nxt, next_depth))
                    if nxt in file_reexports:
                        for re_target in expand_barrel(nxt):
                            if re_target not in visited_t:
                                visited_t.add(re_target)
                                reached.append(re_target)
                                if next_depth < max_transitive_depth:
                                    queue_t.append((re_target, next_depth))
                elif nxt in barrel_files or nxt in file_reexports:
                    for re_target in expand_barrel(nxt):
                        if re_target not in visited_t:
                            visited_t.add(re_target)
                            reached.append(re_target)
                            if next_depth < max_transitive_depth:
                                queue_t.append((re_target, next_depth))
        result = tuple(reached)
        transitive_cache[start] = result
        return result

    # 1. Direct imports and barrel expansions from every test
    frontier_tests: dict[str, set[str]] = {}
    for test_path in sorted(test_files):
        direct_targets = file_imports.get(test_path, ())
        for target in direct_targets:
            if target in prod_files:
                best_rank[target] = 0
                linked_tests[target].add(test_path)
                ft = frontier_tests.get(target)
                if ft is None:
                    frontier_tests[target] = {test_path}
                else:
                    ft.add(test_path)
                # Also follow any re-exports emitted by a hybrid prod+reexport module
                if target in file_reexports:
                    for re_target in expand_barrel(target):
                        if re_target != target:
                            if best_rank[re_target] > 1:
                                best_rank[re_target] = 1
                            linked_tests[re_target].add(test_path)
                            ft_re = frontier_tests.get(re_target)
                            if ft_re is None:
                                frontier_tests[re_target] = {test_path}
                            else:
                                ft_re.add(test_path)
            elif target in barrel_files or target in file_reexports:
                for re_target in expand_barrel(target):
                    if best_rank[re_target] > 1:
                        best_rank[re_target] = 1
                    linked_tests[re_target].add(test_path)
                    ft_re = frontier_tests.get(re_target)
                    if ft_re is None:
                        frontier_tests[re_target] = {test_path}
                    else:
                        ft_re.add(test_path)

    # 1b. Bounded transitive import closure (depth 1..max_transitive_depth) via bulk set.update
    if max_transitive_depth > 1:
        for node, node_tests in frontier_tests.items():
            for nxt in expand_transitive(node):
                if best_rank[nxt] > 2:
                    best_rank[nxt] = 2
                linked_tests[nxt].update(node_tests)

    # 2. Same-directory / co-located stem fallback (strictly scoped to same dir or sibling __tests__/)
    tests_by_dir: dict[str, list[str]] = {}
    for t in test_files:
        t_posix = PurePosixPath(t)
        parent = t_posix.parent.as_posix()
        if parent == ".":
            parent = ""
        tests_by_dir.setdefault(parent, []).append(t)
        # Also map foo/__tests__/bar.test.ts -> foo
        if t_posix.parent.name in ("__tests__", "test", "tests"):
            gp = t_posix.parent.parent.as_posix()
            if gp == ".":
                gp = ""
            tests_by_dir.setdefault(gp, []).append(t)

    for prod_path in prod_files:
        if best_rank[prod_path] != 4:
            continue
        p_posix = PurePosixPath(prod_path)
        p_dir = p_posix.parent.as_posix()
        if p_dir == ".":
            p_dir = ""
        p_stem = p_posix.stem.lower()
        if p_stem in ("index", "types", "constants", "utils"):
            continue
        for cand_test in tests_by_dir.get(p_dir, ()):
            t_stem = PurePosixPath(cand_test).name.lower()
            t_base = _SAME_DIR_TEST_SUFFIX_RE.sub("", t_stem)
            if t_base == p_stem:
                if best_rank[prod_path] > 3:
                    best_rank[prod_path] = 3
                linked_tests[prod_path].add(cand_test)

    return {
        p: (rank_to_kind[best_rank[p]], tuple(sorted(linked_tests[p])))
        for p in sorted(prod_files)
    }
