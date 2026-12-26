"""Guard the pypdf floor for GHSA-vxwm-8m4v-3m2w (crafted CMap memory use, fixed in 7.2.0)."""

from __future__ import annotations

import tomllib
from pathlib import Path

from packaging.version import Version

ROOT = Path(__file__).resolve().parents[1]
FLOOR = Version("7.2.0")


def test_dev_extra_requires_patched_pypdf() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert f"pypdf>={FLOOR}" in pyproject["project"]["optional-dependencies"]["dev"]


def test_uv_lock_resolves_patched_pypdf() -> None:
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    versions = [p["version"] for p in lock["package"] if p["name"] == "pypdf"]
    assert versions
    assert all(Version(v) >= FLOOR for v in versions)


def test_installed_pypdf_is_patched() -> None:
    import pypdf

    assert Version(pypdf.__version__) >= FLOOR
