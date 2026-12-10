#!/usr/bin/env python3
"""Verify a speech worker's runtime against requirements/speech-cuda.txt.

Run on the worker's Docker host before and after a cutover. It checks the
``/opt/speech`` virtualenv of a running container (``--container``) or of a
candidate image (``--image``):

* every package pinned in the requirements file must be installed; a missing
  package fails the check, because a pinned image can predate a requirement
  (for example Qwen forced alignment's Japanese ``nagisa`` tokenizer);
* a pinned package at another version is reported as drift, and fails only
  with ``--strict`` (a deployment may deliberately keep an older validated
  stack while adding a missing package);
* the Korean and Japanese alignment tokenizers must actually run, because
  importing the Transformers auto classes does not load them.

The check is read-only. It prints package names, versions and pass/fail codes
only, never container environment, job payloads, or arbitrary runtime output.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

# The repository root; a copy outside a checkout must pass --requirements.
REPOSITORY = Path(__file__).resolve().parent.parent.parent
DEFAULT_REQUIREMENTS = REPOSITORY / "requirements/speech-cuda.txt"
DEFAULT_CONTAINER = "localplaud-localplaud-gpu-1"
DEFAULT_PYTHON = "/opt/speech/bin/python"

# The same checks Dockerfile.speech runs at build time.
SMOKE_CHECK = """
import json
result = {}
for language, text in (("Korean", "안녕하세요 세계"), ("Japanese", "こんにちは世界")):
    try:
        from transformers.models.qwen3_asr.processing_qwen3_asr import Qwen3ASRProcessor as P
        result[language] = bool(P.split_words_for_alignment(None, text, language))
    except Exception as exc:
        result[language] = type(exc).__name__
print(json.dumps(result))
"""

_REQUIREMENT = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:==\s*([^\s#;]+)|@\s*(\S+))")


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_pins(text: str) -> dict[str, str]:
    """Return ``{normalized name: version or direct URL}`` for pinned lines."""
    pins: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = _REQUIREMENT.match(line)
        if match:
            name, version, url = match.groups()
            pins[normalize(name)] = version or url.split("#", 1)[0]
    return pins


def compare(required: dict[str, str], installed: dict[str, str]) -> dict[str, list]:
    missing = sorted(name for name in required if name not in installed)
    drift = sorted(
        (name, want, installed[name])
        for name, want in required.items()
        if name in installed and installed[name] != want
    )
    return {"missing": missing, "drift": drift}


class CheckFailed(RuntimeError):
    pass


def _run(args: list[str], timeout: int) -> str:
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CheckFailed(f"{args[0]} unavailable or timed out") from exc
    if result.returncode:
        raise CheckFailed(f"command exited with status {result.returncode}")
    return result.stdout


def python_command(args, *python_args: str) -> list[str]:
    if args.image:
        return [
            "docker", "run", "--rm", "--network", "none",
            "--entrypoint", args.python, args.image, *python_args,
        ]
    return ["docker", "exec", args.container, args.python, *python_args]


def verify(args) -> int:
    required = parse_pins(Path(args.requirements).read_text(encoding="utf-8"))
    installed = parse_pins(
        _run(python_command(args, "-m", "pip", "freeze", "--all"), args.timeout)
    )
    result = compare(required, installed)
    try:
        smoke = json.loads(_run(python_command(args, "-c", SMOKE_CHECK), args.timeout))
    except (CheckFailed, ValueError) as exc:
        # Keep the package report: a runtime too broken to run the check is
        # exactly when the missing list matters most.
        smoke = {"error": str(exc) if isinstance(exc, CheckFailed) else "unreadable output"}
    if not isinstance(smoke, dict):
        smoke = {"error": "unreadable output"}
    report = {
        "target": args.image or args.container,
        "required_packages": len(required),
        "missing": result["missing"],
        "drift": [
            {"package": name, "required": want, "installed": have}
            for name, want, have in result["drift"]
        ],
        "tokenizers": smoke,
    }
    tokenizers_ok = all(value is True for value in smoke.values())
    ok = not result["missing"] and tokenizers_ok and not (args.strict and result["drift"])
    report["status"] = "ok" if ok else "failed"
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--container", default=DEFAULT_CONTAINER)
    target.add_argument("--image", help="check a candidate image without starting the worker")
    parser.add_argument("--requirements", default=str(DEFAULT_REQUIREMENTS))
    parser.add_argument("--python", default=DEFAULT_PYTHON)
    parser.add_argument("--strict", action="store_true", help="also fail on version drift")
    parser.add_argument("--timeout", type=int, default=180)
    args = parser.parse_args(argv)
    try:
        return verify(args)
    except CheckFailed as exc:
        print(json.dumps({"status": "error", "error": str(exc)}))
        return 2


if __name__ == "__main__":
    sys.exit(main())
