"""8-repository TypeScript/JavaScript corpus structural parity and performance harness."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from py_c8_cov import analyze_repository, to_enaible_json

CORPUS_ROOT = Path("/Users/adamjackson/Projects/work/enaible-analyzers/.repo-test-suite")
REPOS: dict[str, Path] = {
    "agent-introspection": Path("/Users/adamjackson/Projects/work/agent-introspection"),
    "zustand": CORPUS_ROOT / "public-corpus" / "typescript" / "zustand",
    "hono": CORPUS_ROOT / "public-corpus" / "typescript" / "hono",
    "zod": CORPUS_ROOT / "public-corpus" / "typescript" / "zod",
    "trpc": CORPUS_ROOT / "public-corpus" / "typescript" / "trpc",
    "nest": CORPUS_ROOT / "public-corpus" / "typescript" / "nest",
    "cal.com": CORPUS_ROOT / "large-corpus" / "typescript" / "cal.com",
    "vscode": CORPUS_ROOT / "large-corpus" / "typescript" / "vscode",
}


def _require_repo(name: str) -> Path:
    path = REPOS[name]
    if not path.is_dir():
        pytest.skip(f"Corpus repository {name} not available at {path}")
    return path


def _assert_epistemic_invariants(report_dict: dict[str, object]) -> None:
    files = report_dict["files"]
    assert isinstance(files, list)
    for rec in files:
        assert isinstance(rec, dict)
        status = rec["status"]
        assert status in ("measured", "unmeasured", "non_executable")
        if status != "measured":
            assert rec["coverage_pct"] is None, f"Fabricated % on {status} file: {rec}"


@pytest.mark.corpus
def test_corpus_agent_introspection_parity() -> None:
    root = _require_repo("agent-introspection")
    rep = analyze_repository(root, discover_artifacts=False)
    data = to_enaible_json(rep)
    _assert_epistemic_invariants(data)

    exec_prod = [fc for fc in rep.files.values() if fc.status != "non_executable"]
    reached = [fc for fc in exec_prod if fc.reachability != "unreached"]
    assert len(exec_prod) >= 500
    assert len(reached) / len(exec_prod) >= 0.85


@pytest.mark.corpus
def test_corpus_zustand_aliases_and_barrels() -> None:
    root = _require_repo("zustand")
    rep = analyze_repository(root, discover_artifacts=False)
    data = to_enaible_json(rep)
    _assert_epistemic_invariants(data)

    exec_prod = [fc for fc in rep.files.values() if fc.status != "non_executable"]
    reached = [fc for fc in exec_prod if fc.reachability != "unreached"]
    assert len(exec_prod) >= 8
    assert len(reached) / len(exec_prod) >= 0.90
    assert "typecheck" in rep.test_harnesses


@pytest.mark.corpus
def test_corpus_hono_directory_index_resolution() -> None:
    root = _require_repo("hono")
    rep = analyze_repository(root, discover_artifacts=False)
    data = to_enaible_json(rep)
    _assert_epistemic_invariants(data)

    exec_prod = [fc for fc in rep.files.values() if fc.status != "non_executable"]
    reached = [fc for fc in exec_prod if fc.reachability != "unreached"]
    assert len(reached) / len(exec_prod) >= 0.90

    # Verify hono's `src/**/index.ts` files with sibling `index.test.ts` resolve cleanly
    index_files = [
        fc for p, fc in rep.files.items() if p.endswith("/index.ts") and fc.status != "non_executable"
    ]
    assert len(index_files) >= 20
    index_reached = [fc for fc in index_files if fc.reachability != "unreached"]
    assert len(index_reached) / len(index_files) >= 0.90


@pytest.mark.corpus
def test_corpus_zod_exports_and_non_prod_exclusion() -> None:
    root = _require_repo("zod")
    rep = analyze_repository(root, discover_artifacts=False)
    data = to_enaible_json(rep)
    _assert_epistemic_invariants(data)

    exec_prod = [fc for fc in rep.files.values() if fc.status != "non_executable"]
    reached = [fc for fc in exec_prod if fc.reachability != "unreached"]
    assert len(reached) / len(exec_prod) >= 0.85
    # Benchmarks and tooling/treeshake excluded from executable prod
    assert len(rep.non_production_files) >= 50
    assert not any("bench" in p.lower() for p in rep.files)


@pytest.mark.corpus
def test_corpus_trpc_www_exclusion_and_workspace_aliases() -> None:
    root = _require_repo("trpc")
    rep = analyze_repository(root, discover_artifacts=False)
    data = to_enaible_json(rep)
    _assert_epistemic_invariants(data)

    # www/ documentation site MUST be 100% excluded from executable prod denominator
    assert not any(p.startswith("www/") for p in rep.files)
    assert any(p.startswith("www/") for p in rep.non_production_files)

    exec_prod = [fc for fc in rep.files.values() if fc.status != "non_executable"]
    reached = [fc for fc in exec_prod if fc.reachability != "unreached"]
    assert len(reached) / len(exec_prod) >= 0.85


@pytest.mark.corpus
def test_corpus_nest_interfaces_barrels_and_integration_fixtures() -> None:
    root = _require_repo("nest")
    rep = analyze_repository(root, discover_artifacts=False)
    data = to_enaible_json(rep)
    _assert_epistemic_invariants(data)

    # integration/*/src/** fixtures must NOT leak into executable prod denominator
    assert not any(
        p.startswith("integration/") and "/src/" in p for p in rep.files
    )
    assert any(
        p.startswith("integration/") and "/src/" in p for p in rep.non_production_files
    )

    # Pure type-only .interface.ts and barrels must be classified as non_executable
    # (while .interface.ts files emitting runtime classes/enums remain executable)
    assert rep.summary.files_non_executable >= 150
    iface_files = [fc for p, fc in rep.files.items() if p.endswith(".interface.ts")]
    iface_non_exec = [fc for fc in iface_files if fc.status == "non_executable"]
    assert len(iface_non_exec) >= 120
    assert len(iface_non_exec) / len(iface_files) >= 0.90

    exec_prod = [fc for fc in rep.files.values() if fc.status != "non_executable"]
    reached = [fc for fc in exec_prod if fc.reachability != "unreached"]
    assert len(reached) / len(exec_prod) >= 0.80


@pytest.mark.corpus
def test_corpus_calcom_e2e_playwright_classification() -> None:
    root = _require_repo("cal.com")
    rep = analyze_repository(root, discover_artifacts=False)
    data = to_enaible_json(rep)
    _assert_epistemic_invariants(data)

    # Zero *.e2e*, *.integration-test*, or playwright/** files leaked into prod!
    for path in rep.files:
        low = path.lower()
        assert ".e2e." not in low and ".e2e-spec." not in low, f"E2E leaked into prod: {path}"
        assert ".integration-test." not in low, f"Integration test leaked into prod: {path}"
        assert "/playwright/" not in f"/{low}/", f"Playwright leaked into prod: {path}"

    # Verify E2E / Playwright tests are present in test_files
    assert any(".e2e" in t.lower() or "playwright" in t.lower() for t in rep.test_files)
    assert "playwright" in rep.test_harnesses


@pytest.mark.corpus
def test_corpus_vscode_zero_truncation_and_fast_performance() -> None:
    root = _require_repo("vscode")
    t0 = time.perf_counter()
    rep = analyze_repository(root, discover_artifacts=False)
    elapsed = time.perf_counter() - t0

    data = to_enaible_json(rep)
    _assert_epistemic_invariants(data)

    # Must complete quickly (< 5.0s on 15k+ files!)
    assert elapsed < 5.0, f"vscode analysis took {elapsed:.2f}s (budget < 5.0s)"

    # .d.ts files must be classified as non_executable (244+ in vscode)
    dts_non_exec = [
        p for p, fc in rep.files.items() if p.endswith(".d.ts") and fc.status == "non_executable"
    ]
    assert len(dts_non_exec) >= 200

    # Prove zero [:12] edge truncation: count how many prod files each test reaches
    test_fanout: dict[str, int] = {}
    for fc in rep.files.values():
        if fc.status != "non_executable":
            for t in fc.linked_tests:
                test_fanout[t] = test_fanout.get(t, 0) + 1
    assert max(test_fanout.values(), default=0) > 12, "Expected tests reaching > 12 prod files"

    exec_prod = [fc for fc in rep.files.values() if fc.status != "non_executable"]
    reached = [fc for fc in exec_prod if fc.reachability != "unreached"]
    assert len(reached) / len(exec_prod) >= 0.75
