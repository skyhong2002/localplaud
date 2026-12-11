#!/usr/bin/env python3
"""Restart localplaud for updated libraries only through maintenance.

needrestart is configured not to restart localplaud automatically
(needrestart-91-localplaud.conf), because a package-triggered restart would
stop recording work mid-flight. This runs daily from a system timer instead:

1. ``needrestart -b -r l`` lists services that run on outdated libraries;
   if neither localplaud unit is listed, exit 0 without touching anything.
2. ``maintenance begin`` as the service user, then wait until ``maintenance
   status`` is quiescent (services drained and no live repair runner), for
   at most ``--wait-minutes``.
3. Restart only the listed localplaud units, check health, and resume.

Waiting too long or failing the health check resumes maintenance and exits
non-zero, so ``systemctl status`` shows the failure. Work is never aborted:
nothing is restarted unless maintenance reported quiescent. Every step is
logged to stdout (the journal under systemd). ``--dry-run`` only decides.
Run as root (needrestart and systemctl need it).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.request

UNITS = ("localplaud.service", "localplaud-voice.service")
MAIN, VOICE = UNITS


def log(message: str) -> None:
    print(f"localplaud-maintenance-restart: {message}", flush=True)


def run(args: list[str], *, timeout: int = 120, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if check and result.returncode != 0:
        raise RuntimeError(f"{args[0]} {args[1] if len(args) > 1 else ''} exited {result.returncode}")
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


def service_environment() -> dict[str, str]:
    """The deployed release's environment (PYTHONPATH) as systemd runs it."""
    env = {}
    for item in unit_property(MAIN, "Environment").split():
        key, _, value = item.partition("=")
        if key == "PYTHONPATH":
            env[key] = value
    return env


class Maintenance:
    """The maintenance CLI, run as the service user with the service's code."""

    def __init__(self, args):
        self.args = args
        self.env = service_environment()

    def cli(self, *action: str) -> subprocess.CompletedProcess:
        command = ["runuser", "-u", self.args.user, "--", "env"]
        command += [f"{key}={value}" for key, value in self.env.items()]
        command += [self.args.python, "-W", "ignore", "-m", "localplaud.maintenance",
                    "--control-dir", self.args.control_dir, *action]
        return subprocess.run(command, capture_output=True, text=True, timeout=120,
                              cwd=self.args.workdir)

    def begin(self) -> str:
        result = self.cli("begin")
        if result.returncode != 0:
            raise RuntimeError("maintenance begin failed")
        return json.loads(result.stdout)["request_id"]

    def quiescent(self) -> tuple[bool, dict | None]:
        result = self.cli("status", "--main-pid", unit_property(MAIN, "MainPID"),
                          "--voice-pid", unit_property(VOICE, "MainPID"))
        try:
            report = json.loads(result.stdout)
        except ValueError:
            report = None  # precondition unconfirmed: never treated as quiescent
        return result.returncode == 0 and bool(report and report.get("quiescent")), report

    def resume(self, request_id: str) -> None:
        result = self.cli("resume", "--request-id", request_id)
        if result.returncode != 0:
            raise RuntimeError("maintenance resume failed; resume it by hand")


def healthy(url: str, *, attempts: int = 30, delay: float = 2.0) -> bool:
    for _ in range(attempts):
        if unit_property(MAIN, "ActiveState") == "active":
            try:
                with urllib.request.urlopen(url, timeout=5) as response:
                    if response.status == 200:
                        return True
            except OSError:
                pass
        time.sleep(delay)
    return False


def restart(args) -> int:
    needed = units_needing_restart()
    if not needed:
        log("no localplaud unit runs on outdated libraries; nothing to do")
        return 0
    log(f"needrestart lists {', '.join(needed)}")
    if args.dry_run:
        log("dry run: would begin maintenance, wait for quiescence, restart "
            f"{', '.join(needed)}, check {args.healthz_url} and resume")
        return 0
    maintenance = Maintenance(args)
    request_id = maintenance.begin()
    log(f"maintenance begun ({request_id}); waiting up to {args.wait_minutes} min for quiescence")
    try:
        deadline = time.monotonic() + args.wait_minutes * 60
        while True:
            quiet, report = maintenance.quiescent()
            if quiet:
                log(f"quiescent; runners: {json.dumps((report or {}).get('runners', []))}")
                break
            if time.monotonic() >= deadline:
                log("not quiescent in time; leaving the services running")
                return 3
            time.sleep(args.poll_seconds)
        for unit in needed:
            log(f"restarting {unit}")
            run(["systemctl", "restart", unit], timeout=600)
        if VOICE in needed and unit_property(VOICE, "ActiveState") != "active":
            log(f"{VOICE} is not active after restart")
            return 4
        if not healthy(args.healthz_url):
            log(f"{args.healthz_url} did not answer 200 after restart")
            return 4
        log("restarted and healthy")
        return 0
    finally:
        maintenance.resume(request_id)
        log(f"maintenance resumed ({request_id})")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--healthz-url", required=True)
    parser.add_argument("--workdir", default="/srv/localplaud/app")
    parser.add_argument("--python", default="/srv/localplaud/venv/bin/python")
    parser.add_argument("--user", default="sky")
    parser.add_argument("--control-dir", default="data/.maintenance")
    parser.add_argument("--wait-minutes", type=int, default=30)
    parser.add_argument("--poll-seconds", type=float, default=10.0)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        return restart(args)
    except Exception as exc:  # noqa: BLE001 - reported, never swallowed
        log(f"failed: {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
