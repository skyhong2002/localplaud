"""localplaud restarts for updated libraries only through maintenance.

These run the real maintenance CLI and control lock in a temporary control
directory; only needrestart, systemctl and the HTTP health check are faked.
"""

import importlib.util
import json
import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from localplaud import maintenance as m

ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location(
    "localplaud_maintenance_restart", ROOT / "scripts/deploy/localplaud_maintenance_restart.py"
)
restart = importlib.util.module_from_spec(spec)
spec.loader.exec_module(restart)

LISTED = "NEEDRESTART-VER: 3.11\nNEEDRESTART-SVC: dbus.service\nNEEDRESTART-SVC: {units}\n"


class Host:
    """Fake needrestart/systemctl/health around the real maintenance CLI."""

    def __init__(self, monkeypatch, tmp_path, *, units="localplaud.service", healthy=True):
        import pwd

        self.workdir = tmp_path / "app"
        (self.workdir / "data").mkdir(parents=True)
        self.control = self.workdir / "data" / ".maintenance"
        self.state = tmp_path / "state" / "request"
        self.listed = LISTED.format(units=units)
        self.restarts = []
        self.on_restart = None
        self.healthy = healthy
        self.args = [
            "--healthz-url", "http://127.0.0.1:1/healthz",
            "--workdir", str(self.workdir),
            "--python", sys.executable,
            "--user", pwd.getpwuid(os.geteuid()).pw_name,
            "--state", str(self.state),
            "--poll-seconds", "0",
        ]
        src = str(ROOT / "src")

        def run(args, timeout=120):
            if args[0] == "needrestart":
                return SimpleNamespace(returncode=0, stdout=self.listed)
            if args[:2] == ["systemctl", "restart"]:
                self.restarts.append(args[2])
                if self.on_restart:
                    self.on_restart()
            return SimpleNamespace(returncode=0, stdout="")

        def unit_property(unit, name):
            # Quoted with a space, as systemd prints such a value.
            return {
                "MainPID": str(os.getpid()),
                "ActiveState": "active",
                "Environment": f'"PYTHONPATH={src}" "OTHER=a b"',
            }[name]

        monkeypatch.setattr(restart, "run", run)
        monkeypatch.setattr(restart, "unit_property", unit_property)
        monkeypatch.setattr(restart, "healthy", lambda url, **_: self.healthy)
        monkeypatch.setattr(restart.time, "sleep", lambda seconds: None)
        # Fresh service receipts before each status, as the services' reporters
        # would write them while maintenance is paused and nothing is running.
        real_quiescent = restart.Maintenance.quiescent

        def quiescent(maintenance, request_id):
            self.write_receipts(request_id)
            return real_quiescent(maintenance, request_id)

        monkeypatch.setattr(restart.Maintenance, "quiescent", quiescent)

    def write_receipts(self, request_id):
        value = {
            "request_id": request_id, "paused": True, "active": 0, "serving": True,
            "quiescent": True, "pid": os.getpid(),
            "process_birth": m.process_birth(os.getpid()),
            "observed_at_utc": m.datetime.now(m.UTC).isoformat(),
        }
        with m.directory(self.control) as fd:
            for role in ("main", "voice"):
                m.write_json(fd, role + ".json", value | {"role": role})

    def request(self):
        try:
            return json.loads((self.control / "request.json").read_text())
        except FileNotFoundError:
            return None

    def main(self, *extra):
        return restart.main([*self.args, *extra])

    def maintenance(self):
        args = restart.argparse.Namespace(
            workdir=str(self.workdir), control_dir="data/.maintenance",
            python=sys.executable, user=self.args[self.args.index("--user") + 1],
        )
        return restart.Maintenance(args)


def test_full_restart_under_real_maintenance_and_lock(monkeypatch, tmp_path):
    host = Host(monkeypatch, tmp_path)
    assert host.main() == 0
    assert host.restarts == ["localplaud.service"]
    assert host.request() is None  # resumed
    assert not host.state.exists()


def test_nothing_listed_touches_nothing(monkeypatch, tmp_path, capsys):
    host = Host(monkeypatch, tmp_path, units="other.service")
    assert host.main() == 0
    assert host.restarts == [] and host.request() is None
    assert "nothing to do" in capsys.readouterr().out


def test_dry_run_and_failed_health_precheck_begin_nothing(monkeypatch, tmp_path, capsys):
    host = Host(monkeypatch, tmp_path)
    assert host.main("--dry-run") == 0
    assert host.request() is None and host.restarts == []
    host.healthy = False
    assert host.main() == 2
    assert host.request() is None and host.restarts == []
    assert "does not answer before restarting" in capsys.readouterr().out


def test_a_resume_after_quiescence_is_caught_by_the_fence(monkeypatch, tmp_path, capsys):
    host = Host(monkeypatch, tmp_path)
    real_quiescent = restart.Maintenance.quiescent

    def quiescent_then_operator_resumes(maintenance, request_id):
        result = real_quiescent(maintenance, request_id)
        assert maintenance.cli("resume", "--request-id", request_id).returncode == 0
        return result

    monkeypatch.setattr(restart.Maintenance, "quiescent", quiescent_then_operator_resumes)
    assert host.main() == 2
    assert host.restarts == []  # never restarted after maintenance was lifted
    assert "request changed before the restart" in capsys.readouterr().out
    assert host.request() is None and not host.state.exists()


def test_the_fence_blocks_a_concurrent_resume_during_the_restart(monkeypatch, tmp_path):
    host = Host(monkeypatch, tmp_path)
    blocked = []

    def operator_tries_to_resume():
        request_id = host.request()["request_id"]
        result = host.maintenance().cli("resume", "--request-id", request_id)
        blocked.append((result.returncode, host.request() is not None))

    host.on_restart = operator_tries_to_resume
    assert host.main() == 0
    # The CLI could not take the control lock while the units restarted.
    assert blocked and blocked[0][0] != 0 and blocked[0][1] is True
    assert host.request() is None


def test_resume_is_retried(monkeypatch, tmp_path):
    host = Host(monkeypatch, tmp_path)
    real_cli = restart.Maintenance.cli
    failures = {"resume": 2}

    def flaky(maintenance, *action):
        if action[0] == "resume" and failures["resume"]:
            failures["resume"] -= 1
            return SimpleNamespace(returncode=2, stdout="")
        return real_cli(maintenance, *action)

    monkeypatch.setattr(restart.Maintenance, "cli", flaky)
    assert host.main() == 0
    assert host.request() is None and not host.state.exists()


def test_a_failed_resume_is_recovered_by_the_next_run(monkeypatch, tmp_path, capsys):
    host = Host(monkeypatch, tmp_path)
    real_cli = restart.Maintenance.cli

    def resume_always_fails(maintenance, *action):
        if action[0] == "resume":
            return SimpleNamespace(returncode=2, stdout="")
        return real_cli(maintenance, *action)

    monkeypatch.setattr(restart.Maintenance, "cli", resume_always_fails)
    assert host.main() == 5
    pending = host.request()["request_id"]
    assert host.state.read_text() == pending
    assert "RESUME FAILED" in capsys.readouterr().out

    monkeypatch.setattr(restart.Maintenance, "cli", real_cli)
    host.listed = LISTED.format(units="other.service")
    assert host.main() == 0
    assert host.request() is None and not host.state.exists()


def test_a_stop_signal_while_waiting_still_resumes(monkeypatch, tmp_path):
    host = Host(monkeypatch, tmp_path)

    def stopped(*_args):
        raise SystemExit(143)

    monkeypatch.setattr(restart.Maintenance, "quiescent", lambda *a: (False, None))
    monkeypatch.setattr(restart.time, "sleep", stopped)
    with pytest.raises(SystemExit):
        host.main()
    assert host.restarts == []
    assert host.request() is None and not host.state.exists()


def test_not_quiescent_in_time_exits_3_after_resuming(monkeypatch, tmp_path, capsys):
    host = Host(monkeypatch, tmp_path)
    monkeypatch.setattr(restart.Maintenance, "quiescent", lambda *a: (False, None))
    assert host.main("--wait-minutes", "0") == 3
    assert host.restarts == []
    assert host.request() is None and not host.state.exists()
    assert "not quiescent in time" in capsys.readouterr().out


def test_unhealthy_after_restart_exits_4_after_resuming(monkeypatch, tmp_path, capsys):
    host = Host(monkeypatch, tmp_path)

    def goes_down():
        host.healthy = False

    host.on_restart = goes_down
    assert host.main() == 4
    assert host.restarts == ["localplaud.service"]
    assert host.request() is None and not host.state.exists()
    assert "did not answer 200 after restart" in capsys.readouterr().out


def test_a_live_repair_runner_is_waited_for(monkeypatch, tmp_path):
    import contextlib

    host = Host(monkeypatch, tmp_path)
    runner = contextlib.ExitStack()
    runner.enter_context(m.registered_runner(host.control, "recording"))
    seen = []
    real_quiescent = restart.Maintenance.quiescent

    def quiescent(maintenance, request_id):
        quiet, report = real_quiescent(maintenance, request_id)
        seen.append((quiet, [r["alive"] for r in report["runners"]]))
        if len(seen) == 2:
            runner.close()  # the runner finishes its recording
        return quiet, report

    monkeypatch.setattr(restart.Maintenance, "quiescent", quiescent)
    assert host.main() == 0
    assert seen == [(False, [True]), (False, [True]), (True, [])]
    assert host.restarts == ["localplaud.service"]
    assert host.request() is None and not host.state.exists()


def test_a_stop_signal_while_the_fence_waits_releases_it(monkeypatch, tmp_path):
    import signal
    import threading

    host = Host(monkeypatch, tmp_path)
    spawned = []
    real_popen = restart.subprocess.Popen

    def popen(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        spawned.append((args[0], process))
        return process

    monkeypatch.setattr(restart.subprocess, "Popen", popen)
    held = {}
    real_quiescent = restart.Maintenance.quiescent

    def quiescent(maintenance, request_id):
        quiet, report = real_quiescent(maintenance, request_id)
        if quiet:
            # Someone holds the control lock, so the fence helper waits for it.
            held["fd"] = os.open(host.control, os.O_RDONLY)
            held["lock"] = m.control_lock(held["fd"], blocking=True)
            held["lock"].__enter__()
            threading.Timer(1.0, os.kill, (os.getpid(), signal.SIGTERM)).start()
        return quiet, report

    def stopped(signum, _frame):
        held["lock"].__exit__(None, None, None)  # the other holder lets go
        os.close(held["fd"])
        raise SystemExit(128 + signum)

    monkeypatch.setattr(restart.Maintenance, "quiescent", quiescent)
    monkeypatch.setattr(restart, "_terminate", stopped)
    previous = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP)}
    try:
        with pytest.raises(SystemExit):
            host.main()
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
    fences = [p for args, p in spawned if restart._FENCE in args]
    assert len(fences) == 1 and fences[0].poll() is not None  # not left holding the lock
    assert host.restarts == []
    assert host.request() is None and not host.state.exists()


def test_a_stop_signal_during_begin_waits_until_the_request_is_written(monkeypatch, tmp_path):
    import signal
    import threading

    host = Host(monkeypatch, tmp_path)
    # A slow begin helper: the signal arrives while it is still writing.
    monkeypatch.setattr(restart, "_BEGIN", "import time; time.sleep(1.5)\n" + restart._BEGIN)
    real_begin = restart.Maintenance.begin

    def begin(maintenance, request_id):
        threading.Timer(0.5, os.kill, (os.getpid(), signal.SIGTERM)).start()
        return real_begin(maintenance, request_id)

    seen = []
    real_resume = restart.Maintenance.resume

    def resume(maintenance, request_id, **kwargs):
        seen.append((host.request() or {}).get("request_id") == request_id)
        return real_resume(maintenance, request_id, **kwargs)

    monkeypatch.setattr(restart.Maintenance, "begin", begin)
    monkeypatch.setattr(restart.Maintenance, "resume", resume)
    previous = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP)}
    try:
        with pytest.raises(SystemExit):
            host.main()
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
    assert seen == [True]  # begun whole, then resumed on the way out
    assert host.restarts == []
    assert host.request() is None and not host.state.exists()


def test_state_is_written_whole_and_private(tmp_path):
    state = restart.State(str(tmp_path / "state" / "request"))
    state.save("a" * 32)
    assert state.load() == "a" * 32
    assert stat_mode(state.path) == 0o600
    assert not state.path.with_suffix(".tmp").exists()


def stat_mode(path):
    import stat

    return stat.S_IMODE(os.stat(path).st_mode)


def test_maintenance_begun_by_someone_else_is_left_alone(monkeypatch, tmp_path, capsys):
    host = Host(monkeypatch, tmp_path)
    assert host.maintenance().cli("begin").returncode == 0
    theirs = host.request()["request_id"]
    assert host.main() == 2
    assert host.request()["request_id"] == theirs
    assert host.restarts == [] and not host.state.exists()
    assert "already begun by someone else" in capsys.readouterr().out


def test_a_begin_whose_output_is_lost_still_owns_its_request(monkeypatch, tmp_path):
    host = Host(monkeypatch, tmp_path)
    # The helper writes the request but its answer never arrives.
    monkeypatch.setattr(restart, "_BEGIN", restart._BEGIN.replace(
        'print("BEGUN", flush=True)', "pass"))
    assert host.main() == 0
    assert host.restarts == ["localplaud.service"]
    assert host.request() is None and not host.state.exists()


def test_a_concurrent_operator_begin_is_never_adopted(monkeypatch, tmp_path, capsys):
    host = Host(monkeypatch, tmp_path)
    real_begin = restart.Maintenance.begin

    def operator_begins_first(maintenance, request_id):
        assert maintenance.cli("begin").returncode == 0  # someone else, a moment earlier
        return real_begin(maintenance, request_id)

    monkeypatch.setattr(restart.Maintenance, "begin", operator_begins_first)
    assert host.main() == 2
    theirs = host.request()
    assert theirs is not None  # their maintenance is untouched
    assert host.restarts == [] and not host.state.exists()
    assert "already begun by someone else" in capsys.readouterr().out


def test_a_failure_to_record_the_request_begins_nothing(monkeypatch, tmp_path):
    host = Host(monkeypatch, tmp_path)

    def disk_full(self, request_id):
        raise OSError("No space left on device")

    monkeypatch.setattr(restart.State, "save", disk_full)
    assert host.main() == 2
    assert host.request() is None and host.restarts == []


def test_dry_run_never_resumes_a_leftover_request(monkeypatch, tmp_path, capsys):
    host = Host(monkeypatch, tmp_path)
    request_id = "c" * 32
    host.maintenance()  # control directory helpers
    m_begin = restart._BEGIN
    import subprocess

    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
    subprocess.run([sys.executable, "-c", m_begin, request_id, str(host.control)],
                   check=True, env=env, capture_output=True)
    host.state.parent.mkdir(parents=True, exist_ok=True)
    host.state.write_text(request_id)
    assert host.main("--dry-run") == 0
    assert host.request()["request_id"] == request_id  # still paused: dry run only reports
    assert host.state.read_text() == request_id
    assert "a real run resumes it first" in capsys.readouterr().out
    # --recover-only (ExecStopPost) resumes it, and touches nothing else.
    host.listed = "unused"
    assert host.main("--recover-only") == 0
    assert host.request() is None and not host.state.exists() and host.restarts == []


def test_only_one_run_at_a_time(monkeypatch, tmp_path, capsys):
    host = Host(monkeypatch, tmp_path)
    holder = restart.State(str(host.state))
    assert holder.lock()
    try:
        assert host.main() == 2
        assert host.main("--dry-run") == 0
        assert host.request() is None and host.restarts == []
        assert "another run is in progress" in capsys.readouterr().out
    finally:
        os.close(holder._lock)


def test_an_unreadable_request_file_is_a_failed_resume_not_a_success(monkeypatch, tmp_path):
    host = Host(monkeypatch, tmp_path)
    maintenance = host.maintenance()
    with m.directory(host.control, create=True):
        pass
    # A link (here to a FIFO-like special file) must never be followed by root.
    (host.control / "request.json").symlink_to("/dev/zero")
    assert maintenance.current_request() is restart._UNREADABLE
    assert maintenance.owns("a" * 32) is None
    assert maintenance.resume("a" * 32, attempts=2, delay=0) is False


def test_the_fence_blocks_repair_runner_registration(monkeypatch, tmp_path):
    import threading

    host = Host(monkeypatch, tmp_path)
    seen = []

    def runner_tries_to_register():
        outcome = {}

        def register():
            try:
                with m.registered_runner(host.control, "recording"):
                    outcome["result"] = "registered"
            except m.MaintenancePaused:
                outcome["result"] = "paused"

        thread = threading.Thread(target=register)
        thread.start()
        thread.join(timeout=1.0)
        seen.append(thread.is_alive())  # still waiting for the control lock
        host.waiting = (thread, outcome)

    host.on_restart = runner_tries_to_register
    assert host.main() == 0
    thread, outcome = host.waiting
    thread.join(timeout=10)
    assert seen == [True]
    # It never registered while the fence held the lock during the restart.
    assert outcome["result"] in {"paused", "registered"}


def test_strict_status_checks_without_receipt_helper(monkeypatch, tmp_path):
    spec2 = importlib.util.spec_from_file_location(
        "lmr_plain", ROOT / "scripts/deploy/localplaud_maintenance_restart.py"
    )
    plain = importlib.util.module_from_spec(spec2)
    spec2.loader.exec_module(plain)
    monkeypatch.setattr(plain, "unit_property", lambda unit, name: "1" if name == "MainPID" else "")
    maintenance = plain.Maintenance(plain.argparse.Namespace(
        workdir=str(tmp_path), control_dir="c", python=sys.executable, user="nobody"))
    good = {
        "quiescent": True, "request_id": "a" * 32,
        "services": {"main": {"current_and_quiescent": True},
                     "voice": {"current_and_quiescent": True}},
        "runners": [],
    }
    for report, code, expected in [
        (good, 0, True),
        (good, 2, False),
        (good | {"request_id": "b" * 32}, 0, False),
        (good | {"runners": [{"alive": True}]}, 0, False),
        (good | {"runners": "none"}, 0, False),
        ({"quiescent": True}, 0, False),
    ]:
        monkeypatch.setattr(
            plain.Maintenance, "cli",
            lambda self, *a, r=report, c=code: SimpleNamespace(returncode=c, stdout=json.dumps(r)),
        )
        assert maintenance.quiescent("a" * 32)[0] is expected
    monkeypatch.setattr(plain.Maintenance, "cli",
                        lambda self, *a: SimpleNamespace(returncode=2, stdout="not json"))
    assert maintenance.quiescent("a" * 32) == (False, None)


def test_environment_parsing_keeps_quoted_values():
    env = restart.parse_environment('"PYTHONPATH=/srv/rel a/src:/srv/b" HOME=/x "Q=c d"')
    assert env == {"PYTHONPATH": "/srv/rel a/src:/srv/b", "HOME": "/x", "Q": "c d"}


def test_unit_timeout_covers_the_worst_case():
    unit = (ROOT / "scripts/deploy/localplaud-maintenance-restart.service").read_text()
    minutes = int(re.search(r"TimeoutStartSec=(\d+)min", unit).group(1))
    # Counts the maintenance calls; needrestart, systemctl show and the fence's
    # wait for a lock others hold only briefly are left out, inside the margin.
    cli = 120  # every maintenance CLI call or helper may run to its timeout
    resume = 5 * cli + sum(2.0 * 2 ** i for i in range(5))  # retries with backoff
    worst = (
        resume  # recovering an earlier run's request
        + 5  # health precheck
        + cli  # begin
        + 30 * 60 + cli  # quiescence wait, plus the status call in flight
        + 2 * restart.RESTART_TIMEOUT
        + restart.HEALTH_ATTEMPTS * (restart.HEALTH_DELAY + 5)
        + 60  # fence release
        + resume
    )
    assert minutes * 60 > worst
    assert "EnvironmentFile=" in unit and "--healthz-url" not in unit


@pytest.mark.parametrize("name", ["localplaud.service", "localplaud-voice.service"])
def test_needrestart_config_excludes_both_units(name):
    conf = (ROOT / "scripts/deploy/needrestart-91-localplaud.conf").read_text()
    pattern = re.search(r"qr\((.+)\)\}", conf).group(1)
    assert re.fullmatch(pattern, name)
    assert not re.fullmatch(pattern, "localplaud-maintenance-restart.service")
