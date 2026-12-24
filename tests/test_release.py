"""snmp_switch.release: the one command it runs, and that it runs nothing unless the site turns it on."""

import logging
import subprocess
import types

import pytest
from django.test import override_settings

from snmp_switch import release
from snmp_switch.release import Released


def test_the_command_names_only_the_ports_interface_and_the_cause():
    assert release.argv(2, 48, "link-down") == [
        "/usr/bin/sudo", "-n", "/usr/local/sbin/fpgas-release-port-lease", "v2248", "--cause", "link-down"]


def test_an_unknown_cause_is_refused():
    with pytest.raises(ValueError):
        release.argv(2, 48, "because")


def test_off_by_default_nothing_is_run(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("ran a command")
    monkeypatch.setattr(release.subprocess, "run", refuse)
    monkeypatch.setattr(release.subprocess, "Popen", refuse)
    done = release.release_port_lease(2, 48, "link-down")
    assert done.outcome is Released.RELEASED and "SNMP_SWITCH_LEASE_RELEASE is not set" in done.said
    release.start_release(2, 48, "power-cycle")


UNPUBLISHED_WORDS = "released, but not published: v1107: released 2, but 1 lease record(s) not published"


@override_settings(SNMP_SWITCH_LEASE_RELEASE=True)
@pytest.mark.parametrize("returncode, stderr, outcome, said, level", [
    (0, "", Released.RELEASED, "", None),
    (3, UNPUBLISHED_WORDS, Released.RELEASED_UNPUBLISHED, UNPUBLISHED_WORDS, logging.WARNING),
    (1, "failed: v1107: still leased", Released.FAILED, "the release script exited 1: failed: v1107: still leased",
     logging.ERROR),
    (2, "refused: usage", Released.FAILED, "the release script exited 2: refused: usage", logging.ERROR),
])
def test_the_answer_is_the_scripts_exit_status_in_three_values(monkeypatch, caplog, returncode, stderr, outcome, said,
                                                                level):
    ran = []

    def run(argv, **kwargs):
        ran.append((argv, kwargs["timeout"]))
        return types.SimpleNamespace(returncode=returncode, stdout="", stderr=stderr + "\n")

    monkeypatch.setattr(release.subprocess, "run", run)
    with caplog.at_level(logging.DEBUG, "snmp_switch.release"):
        assert release.release_port_lease(1, 7, "down-port") == release.Release(outcome, said)
    assert ran == [(release.argv(1, 7, "down-port"), release.TIMEOUT)]
    assert [r.levelno for r in caplog.records] == ([] if level is None else [level])
    if level is not None:
        assert stderr in caplog.text


@override_settings(SNMP_SWITCH_LEASE_RELEASE=True)
@pytest.mark.parametrize("failure", [OSError("no sudo"), subprocess.TimeoutExpired("sudo", 30)])
def test_a_script_that_cannot_run_or_hangs_is_a_failure(monkeypatch, failure):
    def run(argv, **kwargs):
        raise failure
    monkeypatch.setattr(release.subprocess, "run", run)
    done = release.release_port_lease(1, 7, "down-port")
    assert done.outcome is Released.FAILED and ("did not run" in done.said or "did not finish in 75 s" in done.said)


@override_settings(SNMP_SWITCH_LEASE_RELEASE=True)
def test_start_release_does_not_wait(monkeypatch):
    started = []

    class Child:
        def __init__(self, argv, **kwargs):
            started.append((argv, kwargs))

        def wait(self, timeout):
            return 0

    monkeypatch.setattr(release.subprocess, "Popen", Child)
    release.start_release(2, 3, "power-cycle")
    assert started == [(release.argv(2, 3, "power-cycle"), {"start_new_session": True})]


@override_settings(SNMP_SWITCH_LEASE_RELEASE=True)
def test_the_scripts_summary_line_is_kept_when_its_words_are_long(monkeypatch):
    """On exit 3 the script prints a warning per lost record first, its summary last: the end is kept."""
    long = "lease record not published: " + "x" * 400
    summary = "released, but not published: v1107: released 2, but 2 lease record(s) not published"
    monkeypatch.setattr(release.subprocess, "run", lambda argv, **kwargs: types.SimpleNamespace(
        returncode=3, stdout="", stderr=f"{long}\n{long}\n{summary}\n"))
    done = release.release_port_lease(1, 7, "down-port")
    assert done.said.endswith(summary) and len(done.said) <= 300


@override_settings(SNMP_SWITCH_LEASE_RELEASE=True)
@pytest.mark.parametrize("code, level, words", [
    (0, None, ""), (3, logging.WARNING, "released, but a record was not published (exit 3)"),
    (1, logging.ERROR, "exited 1"),
])
def test_start_release_logs_an_unpublished_record_as_a_warning_apart_from_a_failure(monkeypatch, caplog, code, level,
                                                                                    words):
    class Child:
        def __init__(self, argv, **kwargs):
            pass

        def wait(self, timeout):
            return code

    class Now:
        """The reaper thread, run at once."""
        def __init__(self, target, daemon):
            self.target = target

        def start(self):
            self.target()

    monkeypatch.setattr(release.subprocess, "Popen", Child)
    monkeypatch.setattr(release.threading, "Thread", Now)
    with caplog.at_level(logging.DEBUG, "snmp_switch.release"):
        release.start_release(2, 3, "power-cycle")
    assert [r.levelno for r in caplog.records] == ([] if level is None else [level])
    assert words in caplog.text
