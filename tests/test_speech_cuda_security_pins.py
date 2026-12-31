"""Guard security floors for the --no-deps speech worker pins in requirements/speech-cuda.txt."""

from __future__ import annotations

from pathlib import Path

from packaging.version import Version

REQUIREMENTS = Path(__file__).resolve().parents[1] / "requirements" / "speech-cuda.txt"

# GHSA-9v8h-qqgm-4m35 / CVE-2026-111497: bundled Brotli decoder out-of-bounds write,
# fixed in pyarrow 26.0.1.
FLOORS = {"pyarrow": "26.0.1"}


def _pins() -> dict[str, str]:
    pins: dict[str, str] = {}
    for raw in REQUIREMENTS.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if "==" in line:
            name, version = line.split("==", 1)
            pins[name.strip().lower()] = version.strip()
    return pins


def test_speech_cuda_pins_meet_security_floors() -> None:
    pins = _pins()
    for name, floor in FLOORS.items():
        assert name in pins, f"{name} is no longer pinned in {REQUIREMENTS.name}"
        assert Version(pins[name]) >= Version(floor), f"{name}=={pins[name]} < {floor}"
