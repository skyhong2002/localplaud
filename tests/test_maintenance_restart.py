"""localplaud restarts for updated libraries only through maintenance."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

spec = importlib.util.spec_from_file_location(
    "localplaud_maintenance_restart",
    Path(__file__).parents[1] / "scripts/deploy/localplaud_maintenance_restart.py",
)
restart = importlib.util.module_from_spec(spec)
spec.loader.exec_module(restart)

NEEDRESTART = """\
NEEDRESTART-VER: 3.11
NEEDRESTART-KSTA: 3
NEEDRESTART-SVC: dbus.service
NEEDRESTART-SVC: localplaud.service
NEEDRESTART-SESS: sky @ user manager
"""


class World:
    """Fake host: needrestart output, systemctl, maintenance CLI, health."""

    def __init__(self, monkeypatch, *, listed=NEEDRESTART, quiet_after=0, healthy=True,
                 begin_fails=False, voice_active=True):
        self.commands = []
        self.events = []
        self.status_calls = 0
        self.now = 0.0
        self.listed = listed
        self.quiet_after = quiet_after
        self.begin_fails = begin_fails
        self.voice_active = voice_active

        def run(args, timeout=120, check=True):
            self.commands.append(args)
            if args[0] == "needrestart":
                return SimpleNamespace(returncode=0, stdout=self.listed)
            if args[:2] == ["systemctl", "restart"]:
                self.events.append(("restart", args[2]))
            return SimpleNamespace(returncode=0, stdout="")

        def unit_property(unit, name):
            if name == "ActiveState":
                if unit == restart.VOICE and not self.voice_active:
                    return "failed"
                return "active"
            return {"MainPID": "4242"}.get(name, "")

        world = self

        class Maintenance:
            def __init__(self, args):
                pass

            def begin(self):
                if world.begin_fails:
                    raise RuntimeError("maintenance begin failed")
                world.events.append(("begin",))
                return "a" * 32

            def quiescent(self):
                world.status_calls += 1
                quiet = world.status_calls > world.quiet_after
                runners = [] if quiet else [{"pid": 1, "file_id": "x", "alive": True}]
                return quiet, {"quiescent": quiet, "runners": runners}

            def resume(self, request_id):
                world.events.append(("resume", request_id))

        def sleep(seconds):
            self.now += seconds

        monkeypatch.setattr(restart, "run", run)
        monkeypatch.setattr(restart, "unit_property", unit_property)
        monkeypatch.setattr(restart, "Maintenance", Maintenance)
        monkeypatch.setattr(restart, "healthy", lambda url, **_: healthy)
        monkeypatch.setattr(restart.time, "sleep", sleep)
        monkeypatch.setattr(restart.time, "monotonic", lambda: self.now)


def _main(*extra):
    return restart.main(["--healthz-url", "http://127.0.0.1:18093/healthz",
                         "--poll-seconds", "10", *extra])


def test_parses_needrestart_batch_output(monkeypatch):
    World(monkeypatch)
    assert restart.units_needing_restart() == ["localplaud.service"]


def test_nothing_to_do_touches_nothing(monkeypatch, capsys):
    world = World(monkeypatch, listed="NEEDRESTART-SVC: dbus.service\n")
    assert _main() == 0
    assert world.events == []
    assert "nothing to do" in capsys.readouterr().out


def test_dry_run_decides_without_maintenance_or_restart(monkeypatch, capsys):
    world = World(monkeypatch)
    assert _main("--dry-run") == 0
    assert world.events == []
    assert "dry run: would begin maintenance" in capsys.readouterr().out


def test_restarts_only_the_listed_unit_after_quiescence(monkeypatch):
    listed = NEEDRESTART + "NEEDRESTART-SVC: localplaud-voice.service\n"
    world = World(monkeypatch, listed=listed, quiet_after=2)
    assert _main() == 0
    assert world.events == [
        ("begin",),
        ("restart", "localplaud.service"),
        ("restart", "localplaud-voice.service"),
        ("resume", "a" * 32),
    ]
    # It waited, polling, while a repair runner was still alive.
    assert world.status_calls == 3


def test_waiting_too_long_resumes_without_restarting(monkeypatch, capsys):
    world = World(monkeypatch, quiet_after=10_000)
    assert _main("--wait-minutes", "1") == 3
    assert ("restart", "localplaud.service") not in world.events
    assert world.events[-1] == ("resume", "a" * 32)
    assert "not quiescent in time" in capsys.readouterr().out


def test_failed_health_check_resumes_and_exits_non_zero(monkeypatch):
    world = World(monkeypatch, healthy=False)
    assert _main() == 4
    assert world.events[-1] == ("resume", "a" * 32)


def test_voice_unit_that_does_not_come_back_fails(monkeypatch):
    listed = "NEEDRESTART-SVC: localplaud-voice.service\n"
    world = World(monkeypatch, listed=listed, voice_active=False)
    assert _main() == 4
    assert world.events[-1] == ("resume", "a" * 32)


def test_maintenance_already_running_is_left_alone(monkeypatch, capsys):
    world = World(monkeypatch, begin_fails=True)
    assert _main() == 2
    # Never resumes (or restarts under) someone else's maintenance request.
    assert world.events == []
    assert "failed: maintenance begin failed" in capsys.readouterr().out


def test_status_that_cannot_be_read_is_never_quiescent(monkeypatch):
    args = SimpleNamespace(user="sky", python="/venv/python", control_dir="data/.maintenance",
                           workdir="/srv/app")
    monkeypatch.setattr(restart, "service_environment", lambda: {"PYTHONPATH": "/rel/src"})
    monkeypatch.setattr(restart, "unit_property", lambda unit, name: "4242")
    seen = []

    def fake_run(command, **kwargs):
        seen.append(command)
        return SimpleNamespace(returncode=2, stdout="Maintenance precondition unconfirmed")

    monkeypatch.setattr(restart.subprocess, "run", fake_run)
    quiet, report = restart.Maintenance(args).quiescent()
    assert (quiet, report) == (False, None)
    # Runs as the service user with the deployed release's code.
    assert seen[0][:5] == ["runuser", "-u", "sky", "--", "env"]
    assert "PYTHONPATH=/rel/src" in seen[0]


@pytest.mark.parametrize("name", ["localplaud.service", "localplaud-voice.service"])
def test_needrestart_config_excludes_both_units(name):
    import re

    conf = (Path(__file__).parents[1] / "scripts/deploy/needrestart-91-localplaud.conf").read_text()
    pattern = re.search(r"qr\((.+)\)\}", conf).group(1)
    assert re.fullmatch(pattern, name)
    assert not re.fullmatch(pattern, "localplaud-maintenance-restart.service")
