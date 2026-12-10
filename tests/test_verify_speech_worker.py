"""A pinned worker image that predates a requirement is caught before cutover."""

import importlib.util
import json
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "verify_speech_worker",
    Path(__file__).parents[1] / "scripts/maintenance/verify_speech_worker.py",
)
verify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verify)

REQUIREMENTS = """\
# Qwen forced alignment's Korean/Japanese tokenizers.
DyNet38==2.2
nagisa==0.3.0
soynlp==0.0.493
hydra-core==1.3.8
nemo-toolkit @ https://example.test/speech/archive/abc.tar.gz#sha256=00ff
"""

# What `pip freeze` reported in the production image built before nagisa was added.
OLD_IMAGE_FREEZE = """\
hydra-core==1.3.2
nemo-toolkit @ https://example.test/speech/archive/old.tar.gz
transformers==5.0.0
"""


def test_the_shipped_requirements_pin_both_alignment_tokenizers():
    pins = verify.parse_pins(verify.DEFAULT_REQUIREMENTS.read_text(encoding="utf-8"))
    assert pins["nagisa"] == "0.3.0"
    assert pins["soynlp"]
    assert pins["dynet38"]


def test_parse_pins_normalizes_names_and_strips_url_hashes():
    pins = verify.parse_pins(REQUIREMENTS)
    assert pins["dynet38"] == "2.2"
    assert pins["nemo-toolkit"] == "https://example.test/speech/archive/abc.tar.gz"
    assert verify.parse_pins("Foo_Bar.baz==1  # pinned\n-e .\n") == {"foo-bar-baz": "1"}


def test_compare_separates_missing_packages_from_version_drift():
    result = verify.compare(verify.parse_pins(REQUIREMENTS), verify.parse_pins(OLD_IMAGE_FREEZE))
    assert result["missing"] == ["dynet38", "nagisa", "soynlp"]
    assert [name for name, _want, _have in result["drift"]] == ["hydra-core", "nemo-toolkit"]


def _fake_docker(monkeypatch, freeze, smoke):
    commands = []

    def run(args, timeout):
        commands.append(args)
        if "freeze" in args:
            return freeze
        return json.dumps(smoke)

    monkeypatch.setattr(verify, "_run", run)
    return commands


def _requirements(tmp_path):
    path = tmp_path / "speech.txt"
    path.write_text(REQUIREMENTS)
    return str(path)


def test_missing_tokenizer_fails_the_running_container(monkeypatch, tmp_path, capsys):
    commands = _fake_docker(
        monkeypatch, OLD_IMAGE_FREEZE, {"Korean": "ImportError", "Japanese": "ImportError"}
    )
    assert verify.main(["--requirements", _requirements(tmp_path)]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "failed"
    assert report["missing"] == ["dynet38", "nagisa", "soynlp"]
    assert commands[0][:3] == ["docker", "exec", verify.DEFAULT_CONTAINER]


def test_drift_alone_passes_unless_strict(monkeypatch, tmp_path, capsys):
    overlay = OLD_IMAGE_FREEZE + "DyNet38==2.2\nnagisa==0.3.0\nsoynlp==0.0.493\n"
    commands = _fake_docker(monkeypatch, overlay, {"Korean": True, "Japanese": True})
    requirements = _requirements(tmp_path)

    assert verify.main(["--image", "candidate:tag", "--requirements", requirements]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "ok" and report["missing"] == []
    assert {item["package"] for item in report["drift"]} == {"hydra-core", "nemo-toolkit"}
    # A candidate image runs without network access and without the worker service.
    assert commands[0][:5] == ["docker", "run", "--rm", "--network", "none"]

    assert verify.main(["--image", "candidate:tag", "--requirements", requirements, "--strict"]) == 1


def test_installed_but_broken_tokenizer_still_fails(monkeypatch, tmp_path, capsys):
    complete = OLD_IMAGE_FREEZE + "DyNet38==2.2\nnagisa==0.3.0\nsoynlp==0.0.493\n"
    _fake_docker(monkeypatch, complete, {"Korean": True, "Japanese": "ImportError"})
    assert verify.main(["--requirements", _requirements(tmp_path)]) == 1
    assert json.loads(capsys.readouterr().out)["tokenizers"]["Japanese"] == "ImportError"


def test_docker_failure_is_reported_without_its_output(monkeypatch, tmp_path, capsys):
    def fail(args, timeout):
        raise verify.CheckFailed("command exited with status 1")

    monkeypatch.setattr(verify, "_run", fail)
    assert verify.main(["--requirements", _requirements(tmp_path)]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "error"


def test_a_broken_smoke_check_keeps_the_missing_package_report(monkeypatch, tmp_path, capsys):
    def run(args, timeout):
        if "freeze" in args:
            return OLD_IMAGE_FREEZE
        raise verify.CheckFailed("command exited with status 1")

    monkeypatch.setattr(verify, "_run", run)
    assert verify.main(["--requirements", _requirements(tmp_path)]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "failed"
    assert report["missing"] == ["dynet38", "nagisa", "soynlp"]
    assert "error" in report["tokenizers"]


def test_unreadable_smoke_output_fails_without_a_traceback(monkeypatch, tmp_path, capsys):
    complete = OLD_IMAGE_FREEZE + "DyNet38==2.2\nnagisa==0.3.0\nsoynlp==0.0.493\n"
    monkeypatch.setattr(
        verify, "_run", lambda args, timeout: complete if "freeze" in args else "not json"
    )
    assert verify.main(["--requirements", _requirements(tmp_path)]) == 1
    assert json.loads(capsys.readouterr().out)["tokenizers"] == {"error": "unreadable output"}


def test_the_smoke_check_reports_a_missing_processor_per_language():
    # The import sits inside the per-language try, so an image without the Qwen3
    # processor still prints a result instead of exiting non-zero.
    assert verify.SMOKE_CHECK.index("try:") < verify.SMOKE_CHECK.index("from transformers")
