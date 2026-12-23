"""Guard Dependabot security floors for transitive packages in uv.lock."""

from __future__ import annotations

import tomllib
from pathlib import Path

from packaging.version import Version

ROOT = Path(__file__).resolve().parents[1]

# GHSA-p9cj-vqc4-6qf6 (transformers serve model-pin bypass) is fixed in 5.25.0.
FLOORS = {"transformers": "5.25.0", "torch": "2.13.0"}


def _locked_versions() -> dict[str, list[str]]:
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    versions: dict[str, list[str]] = {}
    for pkg in lock.get("package", []):
        if "version" in pkg:
            versions.setdefault(pkg["name"], []).append(pkg["version"])
    return versions


def test_uv_constraints_declare_security_floors() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    constraints = pyproject["tool"]["uv"]["constraint-dependencies"]
    for name, floor in FLOORS.items():
        assert f"{name}>={floor}" in constraints


def test_uv_lock_resolves_patched_versions() -> None:
    locked = _locked_versions()
    for name, floor in FLOORS.items():
        for version in locked.get(name, []):
            assert Version(version) >= Version(floor), f"{name} {version} < {floor}"
