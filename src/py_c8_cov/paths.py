"""Path normalization, CI/Docker path remapping, and TS/JS file classification."""

from __future__ import annotations

import os
import posixpath
import re
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlparse

from .models import FileRole

TS_JS_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".ts",
        ".tsx",
        ".mts",
        ".cts",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
    }
)

DECLARATION_SUFFIXES: tuple[str, ...] = (".d.ts", ".d.mts", ".d.cts")

SKIP_WALK_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        ".pnpm",
        ".yarn",
        "dist",
        "build",
        "out",
        ".next",
        ".nuxt",
        ".turbo",
        ".cache",
        ".parcel-cache",
        ".svelte-kit",
        ".vite",
        "coverage",
        ".nyc_output",
        ".venv",
        "venv",
        "__pycache__",
        "target",
        "vendor",
        ".repo-test-suite",
    }
)

_CI_PREFIX_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^/github/workspace/"),
    re.compile(r"^/home/runner/work/[^/]+/[^/]+/"),
    re.compile(r"^/workspace/"),
    re.compile(r"^/workspaces/[^/]+/"),
    re.compile(r"^/builds/[^/]+/[^/]+/"),
    re.compile(r"^/app/"),
    re.compile(r"^/usr/src/app/"),
    re.compile(r"^/src/"),
    re.compile(r"^[A-Za-z]:/(?:a|D|home/runner/work)/[^/]+/[^/]+/"),
)

_TEST_FILENAME_RE = re.compile(
    r"(?:"
    r"\.(?:test|spec|test-d|spec-d|e2e|e2e-spec|e2e-test|integration|integration-test|integration-spec|unit|cy|pw)"
    r"|-(?:test|spec|e2e|e2e-spec)"
    r")\.[cm]?[jt]sx?$",
    re.IGNORECASE,
)

_BENCHMARK_FILENAME_RE = re.compile(
    r"\.(?:bench|benchmark|perf)\.[cm]?[jt]sx?$",
    re.IGNORECASE,
)

_STORY_FILENAME_RE = re.compile(
    r"\.(?:stories|story|mdx)\.[cm]?[jt]sx?$",
    re.IGNORECASE,
)

_CONFIG_FILENAME_RE = re.compile(
    r"(?:^|/)(?:"
    r"(?:vite|vitest|jest|babel|eslint|oxlint|prettier|rollup|webpack|postcss|tailwind|next|nuxt|tsup|esbuild|playwright|cypress|karma|ava|nyc|metro|turbo|drizzle|prisma|storybook|docusaurus|astro|rspack|rsbuild|farm|uno|windi)"
    r"\.config(?:\.[^/]+)?\.[cm]?[jt]sx?"
    r"|\.(?:eslintrc|prettierrc|babelrc|mocharc)\.[cm]?js"
    r"|jest\.setup\.[cm]?[jt]sx?"
    r"|vitest\.setup\.[cm]?[jt]sx?"
    r"|setupTests\.[cm]?[jt]sx?"
    r")$",
    re.IGNORECASE,
)

_GENERATED_FILENAME_RE = re.compile(
    r"(?:\.generated\.|\.gen\.|\.g\.|_pb\.[cm]?[jt]s$|\.pb\.[cm]?[jt]s$)",
    re.IGNORECASE,
)

_GENERATED_HEADER_RE = re.compile(
    r"(?:@generated|Code generated .* DO NOT EDIT|DO NOT EDIT\.|This file was automatically generated|AUTO-GENERATED)",
    re.IGNORECASE,
)

_TEST_DIR_NAMES: frozenset[str] = frozenset(
    {
        "__tests__",
        "test",
        "tests",
        "e2e",
        "playwright",
        "cypress",
        "test-utils",
        "testing",
        "__mocks__",
        "__fixtures__",
    }
)

_DOCS_TOP_DIRS: frozenset[str] = frozenset(
    {
        "www",
        "docs",
        "doc",
        "website",
        "site",
        "examples",
        "example",
        "storybook",
        ".storybook",
        "demos",
        "demo",
    }
)

_NON_PROD_DIR_NAMES: frozenset[str] = frozenset(
    {
        "benchmarks",
        "benchmark",
        "bench",
        "benches",
        "tooling",
        "scripts",
        "treeshake",
        "fixtures",
        "test-fixtures",
        "__fixtures__",
        "__mocks__",
        "__snapshots__",
        "migrations",
    }
)

_TYPE_TEST_CONTENT_RE = re.compile(
    r"\b(?:expectTypeOf|expectType|assertType|Equal<|Expect<)\b"
)
_PLAYWRIGHT_CONTENT_RE = re.compile(
    r"""from\s+['"]@playwright/test['"]|require\(['"]@playwright/test['"]\)"""
)
_SUPERTEST_CONTENT_RE = re.compile(
    r"""from\s+['"]supertest['"]|require\(['"]supertest['"]\)"""
)
_NODE_VM_CONTENT_RE = re.compile(
    r"""from\s+['"](?:node:)?vm['"]|require\(['"](?:node:)?vm['"]\)"""
)
_TEST_RUNNER_MODULES: frozenset[str] = frozenset(
    {"vitest", "@jest/globals", "@playwright/test", "node:test", "bun:test"}
)
_TEST_RUNNER_IMPORT_RE = re.compile(
    r"""(?:^[ \t]*import\s+(?!type\b)[^;\n]*?\bfrom\s+|require\s*\(\s*)['"](?:vitest|@jest/globals|@playwright/test|node:test|bun:test)['"]""",
    re.MULTILINE,
)


def file_url_to_path(url_or_path: str) -> str:
    """Convert a file:// URL into a filesystem path; pass normal paths through."""
    if not url_or_path.startswith("file://"):
        return url_or_path
    parsed = urlparse(url_or_path)
    raw_path = unquote(parsed.path)
    if parsed.netloc and parsed.netloc not in ("", "localhost"):
        raw_path = f"//{parsed.netloc}{raw_path}"
    # Handle Windows file:///C:/...
    if len(raw_path) >= 3 and raw_path[0] == "/" and raw_path[2] == ":":
        raw_path = raw_path[1:]
    return raw_path


def _safe_contained_candidate(
    raw_candidate: str,
    root_resolved: Path,
) -> tuple[str, Path] | None:
    """Collapse `..`/`.` segments and verify the candidate stays strictly inside root_resolved."""
    if not raw_candidate:
        return None
    norm = posixpath.normpath(raw_candidate.lstrip("/"))
    if norm in ("", ".", "..") or norm.startswith("../") or ".." in norm.split("/"):
        return None
    try:
        probe = (root_resolved / norm).resolve()
    except OSError:
        return None
    if not probe.is_relative_to(root_resolved):
        return None
    return (norm, probe)


def normalize_coverage_path(
    raw_path: str,
    *,
    source_root: Path | None = None,
    known_rel_paths: set[str] | None = None,
) -> str:
    """Normalize a coverage path (file://, CI/Docker absolute, Windows) to a clean POSIX path."""
    cleaned = file_url_to_path(raw_path.strip())
    cleaned = cleaned.replace("\\", "/")

    # Strip webpack:// or vite prefix schemes if present
    if cleaned.startswith("webpack://"):
        cleaned = cleaned[len("webpack://") :]
        if cleaned.startswith("/"):
            cleaned = cleaned.lstrip("/")

    if source_root is not None:
        root_resolved = source_root.resolve()
        root_posix = root_resolved.as_posix().rstrip("/")
        # Collapse `..` in absolute POSIX paths before prefix matching
        norm_cleaned = posixpath.normpath(cleaned) if cleaned.startswith("/") else cleaned
        # Direct absolute match against source_root (or unresolved source_root)
        raw_root_posix = source_root.as_posix().rstrip("/")
        for prefix in (root_posix, raw_root_posix):
            if norm_cleaned == prefix:
                return "."
            if norm_cleaned.startswith(prefix + "/"):
                rel_tail = norm_cleaned[len(prefix) + 1 :]
                if ".." not in rel_tail.split("/"):
                    return rel_tail

        # Try resolving symlinked local paths
        if norm_cleaned.startswith("/") and os.path.exists(norm_cleaned):
            try:
                resolved_file = Path(norm_cleaned).resolve()
                rel = resolved_file.relative_to(root_resolved)
                return rel.as_posix()
            except ValueError:
                pass

        # Strip well-known CI / Docker prefixes and verify strictly inside source_root
        for pattern in _CI_PREFIX_PATTERNS:
            m = pattern.match(norm_cleaned)
            if m:
                raw_cand = norm_cleaned[m.end() :]
                # Reject explicit traversal segments inside raw CI candidate
                if ".." in raw_cand.split("/"):
                    continue
                safe = _safe_contained_candidate(raw_cand, root_resolved)
                if safe is None:
                    continue
                cand_norm, probe = safe
                if (
                    (known_rel_paths is not None and cand_norm in known_rel_paths)
                    or probe.exists()
                ):
                    return cand_norm

        # Tail-matching fallback for arbitrary Docker/CI absolute paths
        if norm_cleaned.startswith("/") or (len(norm_cleaned) >= 3 and norm_cleaned[1:3] == ":/"):
            # Strip Windows drive letter if present before normalizing
            drive_stripped = norm_cleaned
            if len(drive_stripped) >= 3 and drive_stripped[1:3] == ":/":
                drive_stripped = "/" + drive_stripped[3:]
            collapsed = posixpath.normpath(drive_stripped)
            parts = [p for p in collapsed.split("/") if p and p not in (".", "..")]
            # Try suffixes from longest to shortest
            for idx in range(len(parts)):
                candidate = "/".join(parts[idx:])
                if known_rel_paths is not None:
                    if candidate in known_rel_paths:
                        return candidate
                else:
                    safe = _safe_contained_candidate(candidate, root_resolved)
                    if safe is not None and safe[1].is_file():
                        return safe[0]

    # Relative path cleanup
    if cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned.startswith("/"):
        norm = PurePosixPath(cleaned).as_posix()
        return norm
    return cleaned


def is_ts_js_file(rel_path: str) -> bool:
    """Return True if path has a TypeScript or JavaScript source extension."""
    lower = rel_path.lower()
    return any(lower.endswith(ext) for ext in TS_JS_EXTENSIONS)


def is_declaration_file(rel_path: str) -> bool:
    """Return True for .d.ts / .d.mts / .d.cts TypeScript declaration files."""
    lower = rel_path.lower()
    return any(lower.endswith(sfx) for sfx in DECLARATION_SUFFIXES)


_BLOCK_COMMENT_RE = re.compile(r"/\*[\s\S]*?\*/")
_TS_JS_STRIP_RE = re.compile(
    r"""(?:"(?:\\.|[^"\\\r\n])*"|'(?:\\.|[^'\\\r\n])*'|`(?:\\.|[^`\\])*`)|//[^\n]*|/\*[\s\S]*?\*/"""
)
_RUNTIME_QUICK_RE = re.compile(
    r"""^[ \t]*(?:export[ \t]+(?:default[ \t]+)?)?(?:async[ \t]+)?(?:function|class|const|let|var|enum)\b""",
    re.MULTILINE,
)


def strip_ts_js_comments(source: str) -> str:
    """Strip // and /* */ comments from TS/JS source while preserving string literals and line count."""
    if "/" not in source:
        return source

    def _repl(match: re.Match[str]) -> str:
        tok = match.group(0)
        if tok[0] == "/":
            if tok[1] == "*":
                nl = tok.count("\n")
                return "\n" * nl if nl else " "
            return ""
        return tok

    return _TS_JS_STRIP_RE.sub(_repl, source)


_DIRECTIVE_PROLOGUE_RE = re.compile(
    r"""^\s*['"]use (?:strict|client|server)['"]\s*;?""",
    re.MULTILINE,
)
_PURE_REEXPORT_LINE_RE = re.compile(
    r"""^\s*export\s+(?:type\s+)?(?:\*(?:\s+as\s+[A-Za-z_$][\w$]*)?|\{[^}]*\})\s+from\s+['"][^'"]+['"]\s*;?\s*$""",
    re.MULTILINE | re.DOTALL,
)
_IMPORT_TYPE_LINE_RE = re.compile(
    r"""^\s*import\s+type\s+[^;]+from\s+['"][^'"]+['"]\s*;?\s*$""",
    re.MULTILINE,
)
_EXPORT_TYPE_LIST_RE = re.compile(
    r"""^\s*export\s+type\s+\{[^}]*\}\s*;?\s*$""",
    re.MULTILINE,
)


def is_pure_barrel_source(source: str, *, stripped: str | None = None) -> bool:
    """Return True if non-comment TS/JS content consists solely of re-exports / type exports."""
    if "export" not in source or "from" not in source:
        return False
    if stripped is None:
        # Fast C-engine check before full comment strip
        no_block = _BLOCK_COMMENT_RE.sub("", source) if "/*" in source else source
        if _RUNTIME_QUICK_RE.search(no_block):
            return False
        text = strip_ts_js_comments(source)
    else:
        text = stripped
        if _RUNTIME_QUICK_RE.search(text):
            return False
    cleaned = _DIRECTIVE_PROLOGUE_RE.sub("", text).strip()
    if not cleaned:
        return False

    if not _PURE_REEXPORT_LINE_RE.search(cleaned):
        return False

    remainder = _PURE_REEXPORT_LINE_RE.sub("", cleaned)
    remainder = _IMPORT_TYPE_LINE_RE.sub("", remainder)
    remainder = _EXPORT_TYPE_LIST_RE.sub("", remainder)
    return remainder.strip() == ""


def is_type_only_ts_source(
    source: str,
    rel_path: str,
    *,
    stripped: str | None = None,
) -> bool:
    """Return True if a .ts/.tsx/.mts/.cts file contains only TS types, interfaces, declarations, and comments."""
    lower = rel_path.lower()
    if not (
        lower.endswith(".ts")
        or lower.endswith(".tsx")
        or lower.endswith(".mts")
        or lower.endswith(".cts")
    ):
        return False

    if stripped is None:
        no_block = _BLOCK_COMMENT_RE.sub("", source) if "/*" in source else source
        if _RUNTIME_QUICK_RE.search(no_block):
            return False
        text = strip_ts_js_comments(source)
    else:
        text = stripped
        if _RUNTIME_QUICK_RE.search(text):
            return False
    stripped_text = text.strip()
    if not stripped_text:
        return True
    stripped = stripped_text

    # Fast check: runtime keywords/constructs immediately disqualify type-only
    # Note: 'const enum' or 'enum' emits JS unless 'declare enum' or 'const enum' (still runtime in many configs),
    # and 'function', 'class', 'const ', 'let ', 'var ', 'return ', 'throw ', 'new ', 'console.' are runtime.
    lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
    if not lines:
        return True

    # Walk balanced blocks for `interface`, `type`, `declare`, `import type`, `export type`
    # Check top-level tokens via a lightweight brace-depth scanner.
    depth = 0
    i = 0
    n = len(stripped)
    while i < n:
        # Skip whitespace and semicolons
        while i < n and stripped[i] in " \t\r\n;":
            i += 1
        if i >= n:
            break

        if depth > 0:
            ch = stripped[i]
            if ch in ("'", '"', "`"):
                q = ch
                i += 1
                while i < n:
                    if stripped[i] == "\\":
                        i += 2
                        continue
                    if stripped[i] == q:
                        i += 1
                        break
                    i += 1
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            i += 1
            continue

        # At top level (depth == 0), every statement must begin with a type-only construct
        rest = stripped[i:]
        if re.match(r"^(?:export\s+)?(?:default\s+)?interface\b", rest):
            # Advance to opening brace or semicolon
            j = i
            while j < n and stripped[j] not in "{;":
                j += 1
            if j < n and stripped[j] == "{":
                depth = 1
                i = j + 1
            else:
                i = j + 1
            continue
        if re.match(r"^(?:export\s+)?declare\b", rest):
            j = i
            while j < n and stripped[j] not in "{;":
                j += 1
            if j < n and stripped[j] == "{":
                depth = 1
                i = j + 1
            else:
                i = j + 1
            continue
        if re.match(r"^(?:export\s+)?type\s+[A-Za-z_$][\w$]*", rest):
            # Type alias: advance across balanced {}, (), <>, [] until semicolon or top-level newline
            j = i
            b_depth = 0
            p_depth = 0
            sq_depth = 0
            while j < n:
                c = stripped[j]
                if c in ("'", '"', "`"):
                    q = c
                    j += 1
                    while j < n:
                        if stripped[j] == "\\":
                            j += 2
                            continue
                        if stripped[j] == q:
                            j += 1
                            break
                        j += 1
                    continue
                if c == "{":
                    b_depth += 1
                elif c == "}":
                    b_depth = max(0, b_depth - 1)
                elif c == "(":
                    p_depth += 1
                elif c == ")":
                    p_depth = max(0, p_depth - 1)
                elif c == "[":
                    sq_depth += 1
                elif c == "]":
                    sq_depth = max(0, sq_depth - 1)
                elif b_depth == 0 and p_depth == 0 and sq_depth == 0 and (
                    c == ";"
                    or (
                        c == "\n"
                        and re.match(
                            r"^\s*(?:export\b|import\b|interface\b|type\b|declare\b|const\b|let\b|var\b|function\b|class\b|enum\b)",
                            stripped[j + 1 :],
                        )
                    )
                ):
                    j += 1
                    break
                j += 1
            i = j
            continue
        if re.match(r"^import\s+type\b", rest) or re.match(r"^export\s+type\s*\{", rest):
            j = i
            while j < n and stripped[j] not in ";\n":
                if stripped[j] == "{":
                    while j < n and stripped[j] != "}":
                        j += 1
                j += 1
            i = j + 1
            continue
        # Plain `import { Foo } from '...'` in a file that ONLY defines interfaces/types
        # (TypeScript erases unused value imports used only in type positions!)
        if re.match(r"^import\s+(?:\{[^}]*\}|[A-Za-z_$][\w$]*|\*\s+as\s+[A-Za-z_$][\w$]*)(?:\s*,\s*\{[^}]*\})?\s+from\s+['\"][^'\"]+['\"]", rest):
            m = re.match(
                r"^import\s+(?:\{[^}]*\}|[A-Za-z_$][\w$]*|\*\s+as\s+[A-Za-z_$][\w$]*)(?:\s*,\s*\{[^}]*\})?\s+from\s+['\"][^'\"]+['\"]\s*;?",
                rest,
                re.DOTALL,
            )
            if m:
                i += m.end()
                continue
        if re.match(r"""^['"]use (?:strict|client|server)['"]\s*;?""", rest):
            m = re.match(r"""^['"]use (?:strict|client|server)['"]\s*;?""", rest)
            if m:
                i += m.end()
                continue

        # Anything else at top level is executable runtime code
        return False

    return True


def detect_test_harnesses(
    rel_path: str,
    source: str,
    *,
    imported_specifiers: frozenset[str] | set[str] | None = None,
) -> list[str]:
    """Detect specialized test harnesses (typecheck, playwright, supertest, node:vm)."""
    harnesses: list[str] = []
    lower = rel_path.lower()
    if lower.endswith((".test-d.ts", ".spec-d.ts")) or (
        ("expectType" in source or "assertType" in source or "Equal<" in source or "Expect<" in source)
        and _TYPE_TEST_CONTENT_RE.search(source)
    ):
        harnesses.append("typecheck")
    if "playwright" in lower.split("/") or (
        (
            (imported_specifiers is None and "@playwright/test" in source)
            or (imported_specifiers is not None and "@playwright/test" in imported_specifiers)
        )
        and _PLAYWRIGHT_CONTENT_RE.search(source)
    ):
        harnesses.append("playwright")
    if (
        (imported_specifiers is None and "supertest" in source)
        or (imported_specifiers is not None and "supertest" in imported_specifiers)
    ) and _SUPERTEST_CONTENT_RE.search(source):
        harnesses.append("supertest")
    if (
        (
            imported_specifiers is None
            and ("vm'" in source or 'vm"' in source)
        )
        or (
            imported_specifiers is not None
            and ("vm" in imported_specifiers or "node:vm" in imported_specifiers)
        )
    ) and _NODE_VM_CONTENT_RE.search(source):
        harnesses.append("node:vm")
    return harnesses


def classify_ts_js_file(
    rel_path: str,
    source: str | None = None,
    *,
    stripped_source: str | None = None,
    imported_specifiers: frozenset[str] | set[str] | None = None,
) -> tuple[FileRole, str | None]:
    """Classify a TS/JS file into (role, reason) with anchored rules.

    Roles:
    - 'test': unit, integration, E2E, Playwright, type-level test suites
    - 'non_production': docs sites (www/), integration fixture apps (integration/*/src/),
      benchmarks, tooling/scripts, storybook stories, configs, generated files
    - 'non_executable': .d.ts declarations, *.interface.ts / pure type-only TS modules,
      pure barrel re-export files
    - 'prod': executable production runtime module
    """
    norm = rel_path.replace("\\", "/").lstrip("./")
    parts = [p for p in norm.split("/") if p]
    lower_parts = [p.lower() for p in parts]
    filename = parts[-1] if parts else ""
    lower_name = filename.lower()

    # 1. Anchored non-production directories (checked before .d.ts so www/*.d.ts stays non_production)
    # Top-level docs/website/examples/www (e.g., trpc www/**)
    if lower_parts and lower_parts[0] in _DOCS_TOP_DIRS:
        return ("non_production", f"docs_dir:{lower_parts[0]}")
    # Monorepo docs apps (e.g., apps/docs/**, packages/docs/**, packages/www/**)
    if len(lower_parts) >= 2 and lower_parts[0] in ("apps", "packages") and lower_parts[1] in (
        "docs",
        "www",
        "website",
        "storybook",
        "examples",
    ):
        return ("non_production", f"docs_workspace:{lower_parts[0]}/{lower_parts[1]}")
    # Nest-style integration/*/src/** test-app fixtures (anchored at repo root)
    if len(lower_parts) >= 3 and lower_parts[0] == "integration" and "src" in lower_parts[2:]:
        return ("non_production", "integration_fixture_app")
    # Benchmarks, tooling, scripts, fixtures, treeshake directories
    for idx, seg in enumerate(lower_parts[:-1]):
        if seg in ("benchmarks", "benchmark", "bench", "benches", "treeshake"):
            return ("non_production", f"non_prod_dir:{seg}")
        if seg in ("__fixtures__", "test-fixtures", "fixtures", "__snapshots__"):
            return ("non_production", f"fixture_dir:{seg}")
        if seg in ("tooling", "scripts") and idx <= 1:
            return ("non_production", f"tooling_dir:{seg}")
        if seg in ("examples", "example", "docs", "website", "storybook", ".storybook") and idx <= 1:
            return ("non_production", f"docs_dir:{seg}")
        if seg == "migrations" and idx <= 2:
            return ("non_production", "migrations")

    # 2. Benchmarks & stories & build configs -> non_production (never counted as prod or test)
    if _BENCHMARK_FILENAME_RE.search(lower_name):
        return ("non_production", "benchmark")
    if _STORY_FILENAME_RE.search(lower_name):
        return ("non_production", "storybook")
    if _CONFIG_FILENAME_RE.search(norm):
        return ("non_production", "config_file")
    if _GENERATED_FILENAME_RE.search(lower_name):
        return ("non_production", "generated_file")

    # 3. Declaration files (.d.ts / .d.mts / .d.cts) are always non-executable
    if is_declaration_file(norm):
        return ("non_executable", "type_declaration")

    # 4. Explicit test files & test directories (including E2E, Playwright, integration tests)
    if _TEST_FILENAME_RE.search(lower_name):
        if ".e2e" in lower_name:
            return ("test", "e2e_test")
        if ".integration" in lower_name:
            return ("test", "integration_test")
        if ".test-d." in lower_name or ".spec-d." in lower_name:
            return ("test", "type_test")
        return ("test", "test_file")

    for idx, seg in enumerate(lower_parts[:-1]):
        if seg in ("playwright", "cypress", "e2e"):
            return ("test", f"{seg}_test_dir")
        if seg in ("__tests__", "__mocks__", "test-utils"):
            return ("test", f"test_dir:{seg}")
        # Anchor `test` / `tests` so `src/test/...` inside a package is still test,
        # while avoiding false positives on unrelated names.
        if seg in ("test", "tests"):
            return ("test", f"test_dir:{seg}")
        # Root-level `integration/` test files (non-src fixture files)
        if seg == "integration" and idx == 0:
            return ("test", "integration_test_dir")

    # 4b. Content-based test-runner import detection for unconventional test paths (e.g., qa/checks/verify.ts)
    if source is not None and (
        (
            imported_specifiers is not None
            and not _TEST_RUNNER_MODULES.isdisjoint(imported_specifiers)
        )
        or (
            imported_specifiers is None
            and (
                "vitest" in source
                or "@jest/globals" in source
                or "@playwright/test" in source
                or "node:test" in source
                or "bun:test" in source
            )
        )
    ) and _TEST_RUNNER_IMPORT_RE.search(source):
        return ("test", "test_runner_import")

    # 5. Non-executable production TS/JS modules (interfaces, pure types, pure barrels, generated headers)
    if (
        lower_name.endswith(".interface.ts") or lower_name.endswith(".interfaces.ts")
    ) and (source is None or is_type_only_ts_source(source, norm, stripped=stripped_source)):
        return ("non_executable", "interface_module")
    if (
        lower_name.endswith(".types.ts") or lower_name.endswith(".type.ts")
    ) and (source is None or is_type_only_ts_source(source, norm, stripped=stripped_source)):
        return ("non_executable", "type_only_module")

    if source is not None:
        header = source[:512]
        if _GENERATED_HEADER_RE.search(header):
            return ("non_production", "generated_header")
        if stripped_source is None:
            no_block = _BLOCK_COMMENT_RE.sub("", source) if "/*" in source else source
            if _RUNTIME_QUICK_RE.search(no_block):
                return ("prod", None)
        if is_pure_barrel_source(source, stripped=stripped_source):
            return ("non_executable", "barrel_reexport")
        if is_type_only_ts_source(source, norm, stripped=stripped_source):
            return ("non_executable", "type_only_module")

    return ("prod", None)
