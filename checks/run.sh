#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

TIER="edit"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --tier)
      TIER="${2:-edit}"
      shift 2
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

echo "[py-c8-cov] Running ruff check (tier=${TIER})..."
uv run ruff check src tests

echo "[py-c8-cov] Running mypy --strict (tier=${TIER})..."
uv run mypy --strict src tests

if [[ "${TIER}" == "edit" ]]; then
  echo "[py-c8-cov] Running fast hermetic unit test suite (tier=edit)..."
  uv run pytest -q -m "not oracle and not corpus"
elif [[ "${TIER}" == "commit" || "${TIER}" == "ci" ]]; then
  echo "[py-c8-cov] Running full unit + live c8/Bun oracle + 8-repo corpus parity suite (tier=${TIER})..."
  uv run pytest -v

  echo "[py-c8-cov] Building pure-Python wheel + sdist and validating PyPI metadata (twine check --strict)..."
  TMP_DIST="$(mktemp -d)"
  TMP_VENV_WHL="$(mktemp -d)"
  TMP_VENV_SDIST="$(mktemp -d)"
  trap 'rm -rf "${TMP_DIST}" "${TMP_VENV_WHL}" "${TMP_VENV_SDIST}"' EXIT

  uv build --out-dir "${TMP_DIST}"
  uv run twine check --strict "${TMP_DIST}"/*

  echo "[py-c8-cov] Verifying wheel and sdist archive hygiene..."
  TMP_DIST="${TMP_DIST}" uv run python - <<'PY'
import os
import tarfile
import zipfile
from pathlib import Path

dist_dir = Path(os.environ["TMP_DIST"])
whl = next(dist_dir.glob("py_c8_cov-*.whl"))
with zipfile.ZipFile(whl) as zf:
    names = set(zf.namelist())
    assert "py_c8_cov/py.typed" in names, "Missing py.typed in wheel"
    assert any(n.endswith("licenses/LICENSE") for n in names), "Missing LICENSE in wheel"
    assert any(n.endswith("licenses/THIRD_PARTY_NOTICES.md") for n in names), "Missing THIRD_PARTY_NOTICES.md in wheel"
    assert not any("HANDOFF.md" in n for n in names), "HANDOFF.md leaked into wheel"

sdist = next(dist_dir.glob("py_c8_cov-*.tar.gz"))
with tarfile.open(sdist, "r:gz") as tf:
    names = tf.getnames()
    assert any(n.endswith("/LICENSE") for n in names), "Missing LICENSE in sdist"
    assert any(n.endswith("/THIRD_PARTY_NOTICES.md") for n in names), "Missing THIRD_PARTY_NOTICES.md in sdist"
    assert any(n.endswith("/README.md") for n in names), "Missing README.md in sdist"
    assert any(n.endswith("/CHANGELOG.md") for n in names), "Missing CHANGELOG.md in sdist"
    assert not any("HANDOFF.md" in n for n in names), "HANDOFF.md leaked into sdist"
print("Archive verification passed:", whl.name, sdist.name)
PY

  WHEEL_PATH="$(ls "${TMP_DIST}"/py_c8_cov-*.whl | head -n 1)"
  SDIST_PATH="$(ls "${TMP_DIST}"/py_c8_cov-*.tar.gz | head -n 1)"

  echo "[py-c8-cov] Running isolated --no-deps wheel + CLI smoke test..."
  uv venv --no-project "${TMP_VENV_WHL}" >/dev/null 2>&1
  uv pip install --python "${TMP_VENV_WHL}/bin/python" --no-deps "${WHEEL_PATH}" >/dev/null
  "${TMP_VENV_WHL}/bin/py-c8-cov" --version
  "${TMP_VENV_WHL}/bin/python" -m py_c8_cov --version
  "${TMP_VENV_WHL}/bin/python" - <<'PY'
import tempfile
from pathlib import Path
import py_c8_cov

with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    (root / "src").mkdir()
    (root / "src" / "a.ts").write_text("export const a = () => 1;\n", encoding="utf-8")
    (root / "src" / "a.test.ts").write_text("import { a } from './a';\na();\n", encoding="utf-8")
    (root / "src" / "types.d.ts").write_text("export type T = string;\n", encoding="utf-8")

    lcov = root / "lcov.info"
    lcov.write_text("SF:src/a.ts\nDA:1,2\nLF:1\nLH:1\nend_of_record\n", encoding="utf-8")

    rep = py_c8_cov.parse_lcov(lcov, source_root=root)
    assert rep.summary.lines.pct == 100.0
    assert py_c8_cov.to_istanbul_summary_json(rep)["total"]["lines"]["pct"] == 100.0

    hybrid = py_c8_cov.analyze_repository(root, artifacts=[lcov])
    payload = py_c8_cov.to_enaible_json(hybrid)
    assert payload["tool"] == "py-c8-cov"
    assert payload["mode"] == "hybrid"
    by_path = {f["path"]: f for f in payload["files"]}
    assert by_path["src/a.ts"]["status"] == "measured"
    assert by_path["src/types.d.ts"]["status"] == "non_executable"
    assert by_path["src/types.d.ts"]["coverage_pct"] is None

print(f"Isolated --no-deps wheel smoke passed: py-c8-cov v{py_c8_cov.__version__}")
PY

  echo "[py-c8-cov] Running isolated --no-deps sdist build + CLI smoke test..."
  uv venv --no-project "${TMP_VENV_SDIST}" >/dev/null 2>&1
  uv pip install --python "${TMP_VENV_SDIST}/bin/python" --no-deps "${SDIST_PATH}" >/dev/null
  "${TMP_VENV_SDIST}/bin/py-c8-cov" --version
  "${TMP_VENV_SDIST}/bin/python" -c "import py_c8_cov; assert py_c8_cov.__version__"
else
  echo "Unknown tier: ${TIER} (expected edit, commit, or ci)" >&2
  exit 2
fi

echo "[py-c8-cov] All checks passed (tier=${TIER})."
