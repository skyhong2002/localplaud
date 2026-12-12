#!/usr/bin/env python3
"""Restart localplaud for updated libraries only through maintenance.

needrestart is configured not to restart localplaud automatically
(needrestart-91-localplaud.conf), because a package-triggered restart would
stop recording work mid-flight. This runs daily from a system timer instead:

1. Recover: if a previous run of this script left its own maintenance request
   behind (it was killed), resume it.
2. ``needrestart -b -r l`` lists services on outdated libraries; if neither
   localplaud unit is listed, exit 0. The health endpoint must answer before
   anything else happens, so a wrong URL never leads to a restart.
3. ``maintenance begin`` as the service user; its request id is saved to a
   root-owned state file first thing, so a crash at any later point can be
   recovered by the next run.
4. Wait until ``maintenance status`` is strictly quiescent for this request
   (both services current and drained, no live repair runner), at most
   ``--wait-minutes``.
5. Fence: a helper running as the service user takes the maintenance control
   lock, confirms the request is still this one, and holds the lock while the
   units restart. A concurrent ``resume`` or repair-runner registration cannot
   happen in between, so nothing is restarted after maintenance was lifted.
6. Restart only the listed units, check health, release the fence, resume
   (retried with backoff).

Work is never aborted. A timeout (3), failed health check (4), failed resume
(5) or any other failure (2) exits non-zero after resuming, so ``systemctl
status`` shows it. A request begun by someone else is never touched.
SIGTERM/SIGHUP finish through the same cleanup. ``--dry-run`` only decides.
Run as root.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import signal
import stat
import subprocess
import sys
import time
import urllib.request
import uuid
from pathlib import Path

UNITS = ("localplaud.service", "localplaud-voice.service")
MAIN, VOICE = UNITS
# Worst case per restart: TimeoutStopSec (5 min) plus start-up.
RESTART_TIMEOUT = 420
HEALTH_ATTEMPTS, HEALTH_DELAY = 30, 2.0

# Runs as the service user under the release's code: take the control lock,
# confirm the request, report, then hold the lock until stdin closes.
_FENCE = """
import json, sys
from localplaud.maintenance import control_lock, directory, read_json
expected = sys.argv[1]
with directory(sys.argv[2]) as fd, control_lock(fd, blocking=True):
    try:
        current = read_json(fd, "request.json").get("request_id")
    except FileNotFoundError:
        current = None
    print("LOCKED" if current == expected else "MISMATCH", flush=True)
    if current == expected:
        sys.stdin.read()
"""


# Runs as the service user: under the control lock, write this run's own
# request (id chosen by the caller) unless any request already exists.
_BEGIN = """
import sys
from datetime import UTC, datetime
from localplaud.maintenance import control_lock, directory, write_json
request_id, control = sys.argv[1], sys.argv[2]
with directory(control, create=True) as fd, control_lock(fd, blocking=True):
    try:
        write_json(fd, "request.json", {"request_id": request_id,
                   "started_at_utc": datetime.now(UTC).isoformat()}, exclusive=True)
    except FileExistsError:
        print("EXISTS", flush=True)
    else:
        print("BEGUN", flush=True)
"""

_UNREADABLE = object()


class Failed(RuntimeError):
    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code


def log(message: str) -> None:
    print(f"localplaud-maintenance-restart: {message}", flush=True)


def run(args: list[str], *, timeout: int = 120) -> subprocess.CompletedProcess:
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if result.returncode != 0:
        raise Failed(f"{' '.join(args[:3])} exited {result.returncode}")
    return result


def units_needing_restart() -> list[str]:
    """localplaud units that needrestart lists as running outdated libraries."""
    output = run(["needrestart", "-b", "-r", "l"]).stdout
    listed = {
        line.split(":", 1)[1].strip()
        for line in output.splitlines()
        if line.startswith("NEEDRESTART-SVC:")
    }
    return [unit for unit in UNITS if unit in listed]


def unit_property(unit: str, name: str) -> str:
    return run(["systemctl", "show", "-p", name, "--value", unit]).stdout.strip()


def parse_environment(value: str) -> dict[str, str]:
    """systemd's Environment= value (shell-style quoting) as a mapping."""
    env = {}
    for item in shlex.split(value):
        key, sep, val = item.partition("=")
        if sep:
            env[key] = val
    return env


def healthy(url: str, *, attempts: int = HEALTH_ATTEMPTS, delay: float = HEALTH_DELAY) -> bool:
    for attempt in range(attempts):
        if unit_property(MAIN, "ActiveState") == "active":
            try:
                with urllib.request.urlopen(url, timeout=5) as response:
                    if response.status == 200:
                        return True
            except OSError:
                pass
        if attempt + 1 < attempts:
            time.sleep(delay)
    return False


class Maintenance:
    """The maintenance CLI and control lock, as the service user with its code."""

    def __init__(self, args):
        self.args = args
        self.env = {
            key: value
            for key, value in parse_environment(unit_property(MAIN, "Environment")).items()
            if key == "PYTHONPATH"
        }
        self.control = str(Path(args.workdir) / args.control_dir)

    def _command(self, *python_args: str) -> list[str]:
        prefix = [] if self.args.user == _current_user() else ["runuser", "-u", self.args.user, "--"]
        env = ["env", *(f"{key}={value}" for key, value in self.env.items())]
        # Not -I: the release code comes from PYTHONPATH.
        return [*prefix, *env, self.args.python, "-W", "ignore", *python_args]

    def cli(self, *action: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            self._command("-m", "localplaud.maintenance", "--control-dir", self.control, *action),
            capture_output=True, text=True, timeout=120, cwd=self.args.workdir,
        )

    def current_request(self):
        """The pending request as root reads it: a dict, None if absent, or _UNREADABLE.

        Read without following links, only a small regular file, so the service
        user's directory cannot make root block or exhaust memory.
        """
        path = Path(self.control) / "request.json"
        try:
            handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        except OSError:
            return _UNREADABLE
        try:
            info = os.fstat(handle)
            if not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
                return _UNREADABLE
            value = json.loads(os.read(handle, 4097))
            return value if isinstance(value, dict) else _UNREADABLE
        except (OSError, ValueError):
            return _UNREADABLE
        finally:
            os.close(handle)

    def owns(self, request_id: str) -> bool | None:
        """True if the pending request is this one, False if not, None if unknown."""
        request = self.current_request()
        if request is _UNREADABLE:
            return None
        return bool(request) and request.get("request_id") == request_id

    def begin(self, request_id: str) -> None:
        """Begin maintenance with this run's own request id; never adopt another."""
        # A stop signal arriving now would kill the helper mid-write and leave a
        # partial request.json nobody can resume; deliver it once the write is done.
        stop_signals = {signal.SIGTERM, signal.SIGHUP}
        previous = signal.pthread_sigmask(signal.SIG_BLOCK, stop_signals)
        try:
            result = subprocess.run(
                self._command("-c", _BEGIN, request_id, self.control),
                capture_output=True, text=True, timeout=120, cwd=self.args.workdir,
            )
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous)
        answer = result.stdout.strip()
        if answer == "EXISTS":
            raise Failed("maintenance is already begun by someone else; leaving it alone")
        if answer != "BEGUN" and not self.owns(request_id):
            raise Failed("maintenance begin failed; nothing begun")

    def quiescent(self, request_id: str) -> tuple[bool, dict | None]:
        result = self.cli("status", "--main-pid", unit_property(MAIN, "MainPID"),
                          "--voice-pid", unit_property(VOICE, "MainPID"))
        try:
            report = json.loads(result.stdout)
        except ValueError:
            return False, None  # precondition unconfirmed: never quiescent
        services = report.get("services") if isinstance(report, dict) else None
        runners = report.get("runners") if isinstance(report, dict) else None
        strict = (
            result.returncode == 0
            and report.get("quiescent") is True
            and report.get("request_id") == request_id
            and isinstance(services, dict)
            and all(
                isinstance(services.get(role), dict)
                and services[role].get("current_and_quiescent") is True
                for role in ("main", "voice")
            )
            and isinstance(runners, list)
            and all(isinstance(r, dict) and r.get("alive") is False for r in runners)
        )
        return strict, report

    def fence(self, request_id: str) -> subprocess.Popen:
        """Hold the control lock for this request; raises unless it is still ours."""
        process = subprocess.Popen(
            self._command("-c", _FENCE, request_id, self.control),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, cwd=self.args.workdir,
        )
        try:
            answer = process.stdout.readline().strip()
        except BaseException:
            # Stopped while the helper waits for or holds the lock. Closing stdin
            # makes it exit as soon as it holds the lock, so the resume that
            # follows can take it; the kill only ends a direct child (under
            # runuser, the helper itself outlives it and exits on that EOF).
            process.stdin.close()
            process.kill()
            process.wait(timeout=30)
            raise
        if answer != "LOCKED":
            process.stdin.close()
            process.wait(timeout=30)
            if answer == "MISMATCH":
                raise Failed("maintenance request changed before the restart; nothing restarted")
            raise Failed("fence helper failed (release code unavailable?); nothing restarted")
        return process

    def release(self, fence: subprocess.Popen) -> None:
        fence.stdin.close()
        fence.wait(timeout=60)

    def resume(self, request_id: str, *, attempts: int = 5, delay: float = 2.0) -> bool:
        for attempt in range(attempts):
            owned = self.owns(request_id)
            if owned is False:
                return True  # absent or someone else's: nothing of ours to lift
            if owned is True:
                try:
                    if self.cli("resume", "--request-id", request_id).returncode == 0:
                        return True
                except subprocess.TimeoutExpired:
                    pass
            # Unreadable request file or a failed resume: retry, then report.
            log(f"resume attempt {attempt + 1}/{attempts} failed")
            if attempt + 1 < attempts:
                time.sleep(delay * 2 ** attempt)
        return False


def _current_user() -> str:
    import pwd

    return pwd.getpwuid(os.geteuid()).pw_name


class State:
    """Root-owned record of this script's own pending maintenance request."""

    def __init__(self, path: str) -> None:
        self.path = Path(path)

    def load(self) -> str | None:
        try:
            return self.path.read_text().strip() or None
        except FileNotFoundError:
            return None

    def save(self, request_id: str) -> None:
        """Durably record the id before begin, so a power loss cannot orphan it."""
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        handle = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(handle, request_id.encode())
            os.fsync(handle)
        finally:
            os.close(handle)
        temporary.replace(self.path)
        directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)

    def lock(self) -> bool:
        """One run at a time (held until exit); False if another run holds it."""
        import fcntl

        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._lock = os.open(self.path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(self._lock)
            return False
        return True

    def unlock(self) -> None:
        os.close(self._lock)  # closing releases the flock


def _terminate(signum, _frame):
    raise SystemExit(128 + signum)


def restart(args) -> int:
    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, _terminate)
    state = State(args.state)
    if not state.lock():
        log("another run is in progress; nothing done")
        return 0 if args.dry_run else 2
    try:
        return _locked_restart(args, state)
    finally:
        state.unlock()


def _locked_restart(args, state: State) -> int:
    maintenance = Maintenance(args)
    stale = state.load()
    if stale:
        if args.dry_run:
            log(f"dry run: an earlier run left request {stale}; a real run resumes it first")
        else:
            log(f"recovering maintenance request {stale} left by an earlier run")
            if not maintenance.resume(stale):
                raise Failed(f"could not resume earlier request {stale}; resume it by hand", 5)
            state.clear()
    if args.recover_only:
        return 0
    needed = units_needing_restart()
    if not needed:
        log("no localplaud unit runs on outdated libraries; nothing to do")
        return 0
    log(f"needrestart lists {', '.join(needed)}")
    if not healthy(args.healthz_url, attempts=1):
        raise Failed(f"{args.healthz_url} does not answer before restarting; nothing done")
    if args.dry_run:
        log("dry run: would begin maintenance, wait for quiescence, fence, restart "
            f"{', '.join(needed)}, check {args.healthz_url} and resume")
        return 0
    # The id is chosen and recorded before anything is begun, so a request with
    # this id is provably ours at every later point, whatever fails.
    request_id = uuid.uuid4().hex
    state.save(request_id)
    try:
        maintenance.begin(request_id)
        log(f"maintenance begun ({request_id}); waiting up to {args.wait_minutes} min "
            "for quiescence")
        code = _restart_under(maintenance, request_id, needed, args)
    except BaseException:
        _finish(maintenance, state, request_id)
        raise
    return code if _finish(maintenance, state, request_id) else 5


def _restart_under(maintenance: Maintenance, request_id: str, needed: list[str], args) -> int:
    deadline = time.monotonic() + args.wait_minutes * 60
    while True:
        quiet, report = maintenance.quiescent(request_id)
        if quiet:
            log(f"quiescent; runners: {json.dumps((report or {}).get('runners', []))}")
            break
        if time.monotonic() >= deadline:
            log("not quiescent in time; leaving the services running")
            return 3
        time.sleep(args.poll_seconds)
    fence = maintenance.fence(request_id)
    try:
        for unit in needed:
            log(f"restarting {unit}")
            run(["systemctl", "restart", unit], timeout=RESTART_TIMEOUT)
        if VOICE in needed and unit_property(VOICE, "ActiveState") != "active":
            log(f"{VOICE} is not active after restart")
            return 4
        if not healthy(args.healthz_url):
            log(f"{args.healthz_url} did not answer 200 after restart")
            return 4
        log("restarted and healthy")
        return 0
    finally:
        maintenance.release(fence)


def _finish(maintenance: Maintenance, state: State, request_id: str) -> bool:
    """Resume this run's request (retried); keep it recorded if that fails."""
    if maintenance.resume(request_id):
        state.clear()
        log(f"maintenance resumed ({request_id})")
        return True
    log(f"RESUME FAILED for {request_id}; the next run retries it, or resume it by hand")
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--healthz-url", default=os.environ.get("LOCALPLAUD_HEALTHZ_URL"))
    parser.add_argument("--workdir", default="/srv/localplaud/app")
    parser.add_argument("--python", default="/srv/localplaud/venv/bin/python")
    parser.add_argument("--user", default="sky")
    parser.add_argument("--control-dir", default="data/.maintenance")
    parser.add_argument("--state", default="/var/lib/localplaud-maintenance-restart/request")
    parser.add_argument("--wait-minutes", type=int, default=30)
    parser.add_argument("--poll-seconds", type=float, default=10.0)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--recover-only", action="store_true",
                        help="only resume a request an earlier run left behind (ExecStopPost)")
    args = parser.parse_args(argv)
    if not args.healthz_url and not args.recover_only:
        log("failed: no health URL (set LOCALPLAUD_HEALTHZ_URL or --healthz-url)")
        return 2
    try:
        return restart(args)
    except Failed as exc:
        log(f"failed: {exc}")
        return exc.code
    except Exception as exc:  # noqa: BLE001 - reported, never swallowed
        log(f"failed: {type(exc).__name__}: {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
