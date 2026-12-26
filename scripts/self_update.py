"""Runs ON the VM, from dune-watch-update.timer: follow GitHub's main.

Why pull instead of push: whoever writes the code (the owner, or an agent)
only has to push to main. Nobody needs an SSH key to this server, so there is
none to leak. The price is that anyone who can push to main can run code here,
as the monitor's user, next to the Gmail app password. The GitHub account is
the lock on the door.

A new version goes live only if:
  1. it does not touch what needs root or a new dependency (SYSTEM_FILES).
     The timer has no sudo on purpose; those still go through deploy.sh.
  2. the test suite passes;
  3. a real dry run reads Fandango properly.
Otherwise the running version stays and one email says why. A version is
judged once: the next attempt is the next push.

    python scripts/self_update.py            one update attempt
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

REPO_URL = "https://github.com/remi-bussac/dune-metreon-watch.git"
APP = Path.home() / "dune-metreon-watch"
SOURCE = Path.home() / ".dune-metreon-watch-source"

SYSTEM_FILES = (
    "scripts/requirements.txt",
    "deploy/bootstrap.sh",
    "deploy/*.service",
    "deploy/*.timer",
)

# Never copied over, never deleted: what belongs to this machine.
KEEP = (".git", ".venv", "__pycache__", "state", ".installed-version", "local-run.log")

STATUS_PATTERN = re.compile(r"^\[[\w-]+\] fandango: (\w+)", re.MULTILINE)


def installed_version(app: Path = APP) -> str | None:
    try:
        return (app / ".installed-version").read_text().strip() or None
    except OSError:
        return None


def running_version(app: Path = APP) -> str:
    version = installed_version(app)
    return f"version {version[:7]}" if version else "the last manual deploy"


def live_status(log: str) -> str:
    """The Fandango status printed by a dry run. No status at all means the
    monitor crashed before printing one, which is as broken as it gets."""
    match = STATUS_PATTERN.search(log)
    return match.group(1) if match else "parse_error"


@dataclass
class Updater:
    app: Path
    source: Path
    repo_url: str
    run_tests: Callable[[Path], tuple[bool, str]]
    live_check: Callable[[Path], tuple[str, str]]
    notify: Callable[[str, str], None]
    wait_until_idle: Callable[[], None]

    def run(self) -> str:
        commit = self._fetch()
        if commit == installed_version(self.app):
            return "up to date"
        if commit == self._rejected():
            return "already rejected"

        needs_root = self._changed_system_files()
        if needs_root:
            return self._reject(commit, (
                "It changes files that need a manual deploy: " + ", ".join(needs_root) + ".\n"
                "On the laptop: git pull && ./deploy/deploy.sh"))

        passed, log = self.run_tests(self.source)
        if not passed:
            return self._reject(commit, "Its tests fail.\n\n" + log)

        # Against a copy of the live state: that is the one it has to work on.
        live = self.app / "state/state.json"
        if live.exists():
            (self.source / "state").mkdir(exist_ok=True)
            shutil.copy(live, self.source / "state/state.json")
        status, log = self.live_check(self.source)
        if status in ("blocked", "no_data"):
            return "try again later"     # Fandango's problem, not this version's
        if status != "ok":
            return self._reject(commit, "It cannot read Fandango.\n\n" + log)

        self.wait_until_idle()
        self._install()
        (self.app / ".installed-version").write_text(commit + "\n")
        return "updated"

    def _git(self, *args: str) -> str:
        return subprocess.run(["git", "-C", str(self.source), *args],
                              check=True, capture_output=True, text=True).stdout.strip()

    def _fetch(self) -> str:
        if not (self.source / ".git").exists():
            self.source.mkdir(parents=True, exist_ok=True)
            self._git("init", "-q")
        self._git("fetch", "-q", "--depth", "1", self.repo_url, "main")
        self._git("reset", "-q", "--hard", "FETCH_HEAD")
        self._git("clean", "-q", "-fdx")
        return self._git("rev-parse", "HEAD")

    def _changed_system_files(self) -> list[str]:
        names = {str(p.relative_to(root)) for root in (self.source, self.app)
                 for pattern in SYSTEM_FILES for p in root.glob(pattern)}

        def content(path: Path) -> bytes | None:
            return path.read_bytes() if path.exists() else None
        return sorted(n for n in names if content(self.source / n) != content(self.app / n))

    def _install(self) -> None:
        for item in self.source.iterdir():
            if item.name in KEEP:
                continue
            target = self.app / item.name
            if not item.is_dir():
                shutil.copy2(item, target)
                continue
            # Build the new folder next to the old one, then swap, so a pass
            # starting right now never sees half a folder.
            fresh, old = self.app / f".new-{item.name}", self.app / f".old-{item.name}"
            for leftover in (fresh, old):
                shutil.rmtree(leftover, ignore_errors=True)
            shutil.copytree(item, fresh, ignore=shutil.ignore_patterns("__pycache__"))
            if target.exists():
                target.rename(old)
            fresh.rename(target)
            shutil.rmtree(old, ignore_errors=True)

    # The verdict lives next to the clone, so a manual deploy cannot erase it.
    @property
    def _verdict_file(self) -> Path:
        return self.source.with_name(self.source.name + "-rejected.json")

    def _rejected(self) -> str | None:
        try:
            return json.loads(self._verdict_file.read_text())["commit"]
        except (OSError, ValueError, KeyError):
            return None

    def _reject(self, commit: str, reason: str) -> str:
        # Email first: if it fails this raises, nothing is recorded, and the
        # next tick tries again. A silent rejection would look like success.
        self.notify(
            f"⚠️ Dune monitor: version {commit[:7]} not installed",
            f"The server keeps running {running_version(self.app)}.\n\n{reason}")
        self._verdict_file.write_text(json.dumps({"commit": commit}) + "\n")
        return "rejected"


# --------------------------------------------------------------------------
# The real thing
# --------------------------------------------------------------------------

def _run(cmd: list[str], cwd: Path, timeout: int) -> tuple[int, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GMAIL_", "ALERT_"))}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        done = subprocess.run(cmd, cwd=cwd, env=env, timeout=timeout,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    except subprocess.TimeoutExpired:
        return 1, f"timed out after {timeout}s"
    return done.returncode, done.stdout[-3000:]


def run_tests(source: Path) -> tuple[bool, str]:
    code, log = _run([sys.executable, "-m", "pytest", "tests", "-q", "-p", "no:cacheprovider"], source, 300)
    return code == 0, log


def live_check(source: Path) -> tuple[str, str]:
    code, log = _run([sys.executable, "scripts/monitor.py", "--dry-run"], source, 600)
    status = live_status(log)
    return (status if code == 0 or status != "ok" else "parse_error"), log


def notify(subject: str, text: str) -> None:
    import alert
    alert.send(alert.Email(subject, text, f"<pre>{alert._e(text)}</pre>"))


def wait_until_idle() -> None:
    """Do not swap files under a pass that is running (1 to 2 minutes)."""
    for _ in range(60):
        state = subprocess.run(["systemctl", "show", "-p", "ActiveState", "--value", "dune-watch.service"],
                               capture_output=True, text=True).stdout.strip()
        if state not in ("activating", "active"):
            return
        time.sleep(10)


def main() -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    updater = Updater(APP, SOURCE, REPO_URL, run_tests, live_check, notify, wait_until_idle)
    outcome = updater.run()
    print(f"self-update: {outcome} (running {running_version()})")


if __name__ == "__main__":
    main()
