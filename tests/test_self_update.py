"""The server updates itself from GitHub's main, and only to a version that works.

Real git repositories in a temp folder; only the three things that need the
VM are faked: the test run, the live Fandango check, and sending an email.
"""

import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

import self_update  # noqa: E402


def git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class World:
    def __init__(self, tmp):
        self.origin, self.app = tmp / "origin", tmp / "app"
        self.origin.mkdir()
        git(self.origin, "init", "-q", "-b", "main")
        self.push({"scripts/monitor.py": "v1", "scripts/requirements.txt": "a==1",
                   "deploy/dune-watch.timer": "15min", "state/state.json": "repo copy"})
        # What deploy.sh leaves on the VM: the files, a venv, live state, no .git.
        for name in ("scripts/monitor.py", "scripts/requirements.txt", "deploy/dune-watch.timer"):
            self.write(self.app / name, (self.origin / name).read_text())
        self.write(self.app / "state/state.json", "live state")
        self.write(self.app / ".venv/marker", "venv")
        self.tests_pass, self.live_status, self.emails, self.checked = True, "ok", [], []
        self.updater = self_update.Updater(
            app=self.app, source=tmp / "source", repo_url=str(self.origin),
            run_tests=lambda src: (self.tests_pass, "1 failed"),
            live_check=self.live, notify=lambda subject, text: self.emails.append((subject, text)),
            wait_until_idle=lambda: None)

    @staticmethod
    def write(path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def live(self, src):
        self.checked.append((src / "state/state.json").read_text())
        return self.live_status, f"[dune-part-three] fandango: {self.live_status}"

    def push(self, files, remove=()):
        for name, text in files.items():
            self.write(self.origin / name, text)
        for name in remove:
            (self.origin / name).unlink()
        git(self.origin, "add", "-A")
        git(self.origin, "commit", "-q", "-m", "change")
        return git(self.origin, "rev-parse", "HEAD")

    def running(self):
        return (self.app / "scripts/monitor.py").read_text()


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    w.updater.run()          # settle on v1
    w.emails.clear()
    w.checked.clear()
    return w


def test_a_good_version_goes_live(world):
    commit = world.push({"scripts/monitor.py": "v2"})
    assert world.updater.run() == "updated"
    assert world.running() == "v2"
    assert self_update.installed_version(world.app) == commit
    assert world.emails == [], "a working update is not worth an email"


def test_nothing_new_means_nothing_is_tested_again(world):
    assert world.updater.run() == "up to date"
    assert world.checked == []


def test_live_state_and_venv_survive_and_removed_files_go(world):
    world.push({"scripts/old.py": "x"})
    world.updater.run()
    world.push({"scripts/monitor.py": "v2"}, remove=["scripts/old.py"])
    world.updater.run()
    assert (world.app / "state/state.json").read_text() == "live state"
    assert (world.app / ".venv/marker").exists()
    assert not (world.app / "scripts/old.py").exists()


def test_the_live_check_runs_against_the_real_state(world):
    world.push({"scripts/monitor.py": "v2"})
    world.updater.run()
    assert world.checked == ["live state"]


@pytest.mark.parametrize("break_it", [
    lambda w: setattr(w, "tests_pass", False),
    lambda w: setattr(w, "live_status", "parse_error"),
])
def test_a_broken_version_stays_out_and_is_reported_once(world, break_it):
    commit = world.push({"scripts/monitor.py": "broken"})
    break_it(world)
    assert world.updater.run() == "rejected"
    assert world.updater.run() == "already rejected"
    assert world.running() == "v1"
    assert len(world.emails) == 1
    assert commit[:7] in world.emails[0][0]


def test_the_fix_for_a_broken_version_goes_live(world):
    world.push({"scripts/monitor.py": "broken"})
    world.tests_pass = False
    world.updater.run()
    world.tests_pass = True
    world.push({"scripts/monitor.py": "v3"})
    assert world.updater.run() == "updated"
    assert world.running() == "v3"


@pytest.mark.parametrize("status", ["blocked", "no_data"])
def test_fandango_being_unreachable_is_not_the_versions_fault(world, status):
    """Try again on the next tick, without an email: nothing is broken."""
    world.push({"scripts/monitor.py": "v2"})
    world.live_status = status
    assert world.updater.run() == "try again later"
    assert world.running() == "v1" and world.emails == []
    world.live_status = "ok"
    assert world.updater.run() == "updated"


@pytest.mark.parametrize("name", ["scripts/requirements.txt", "deploy/dune-watch.timer"])
def test_changes_that_need_root_wait_for_a_manual_deploy(world, name):
    world.push({name: "changed", "scripts/monitor.py": "v2"})
    assert world.updater.run() == "rejected"
    assert world.running() == "v1"
    assert "deploy.sh" in world.emails[0][1] and name in world.emails[0][1]


def test_a_failed_email_is_tried_again(world):
    world.push({"scripts/monitor.py": "broken"})
    world.tests_pass = False

    def smtp_down(subject, text):
        raise OSError("smtp down")
    works, world.updater.notify = world.updater.notify, smtp_down
    with pytest.raises(OSError):
        world.updater.run()
    world.updater.notify = works
    assert world.updater.run() == "rejected"
    assert len(world.emails) == 1


def test_reads_the_status_out_of_a_dry_run():
    log = "=== DRY RUN ===\n[dune-part-three] fandango: ok (120 showtimes, 3 locked)\ndry run"
    assert self_update.live_status(log) == "ok"
    assert self_update.live_status("[dune-part-three] fandango: parse_error (0 showtimes)") == "parse_error"
    assert self_update.live_status("Traceback (most recent call last):") == "parse_error"
