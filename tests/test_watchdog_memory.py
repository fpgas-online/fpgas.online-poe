"""What the service remembers across a restart, and how the file is handled."""

import json
import os

import pytest

from fleet_watchdog import memory
from fleet_watchdog.memory import MemoryUnusable
from fleet_watchdog.policy import BoardState
from fleet_watchdog.switches import make_board

OURS = make_board(2, 44, "10.21")
GIVEN_UP = make_board(1, 7, "10.21")


def states():
    return {
        OURS: BoardState(answered=True, started=1_700_000_000, unanswered_cycles=1, camera_cycles=2),
        GIVEN_UP: BoardState(answered=False, switched_off=True, unanswered_cycles=3, recovery_attempts=1),
        make_board(2, 9, "10.21"): BoardState(consecutive_failures=5),
    }


def entry(**changes):
    good = {"switch": 2, "port": 44, "answered": True, "switched_off": False, "started": None,
            "unanswered_cycles": 0, "camera_cycles": 0, "recovery_attempts": 0}
    return {**good, **changes}


def test_the_entry_below_is_one_that_is_accepted(tmp_path):
    """Else every refusal of a changed one would prove nothing."""
    (tmp_path / memory.FILE_NAME).write_text(json.dumps({"version": 1, "ports": [entry()]}))
    assert memory.load(str(tmp_path), "10.21") == {OURS: BoardState(answered=True)}


def test_a_missing_file_is_an_empty_memory(tmp_path):
    assert memory.load(str(tmp_path), "10.21") == {}


def test_a_missing_directory_is_an_empty_memory_and_is_not_made(tmp_path):
    """The first dry run comes before systemd has made the directory."""
    assert memory.load(str(tmp_path / "absent"), "10.21") == {}
    assert not (tmp_path / "absent").exists()


def test_what_is_saved_is_what_is_loaded(tmp_path):
    """The counts of failed sweeps are not kept, nor the time of a cycle: the
    clock starts again with the machine."""
    memory.save(str(tmp_path), memory.render(states()))
    assert memory.load(str(tmp_path), "10.21") == {
        OURS: BoardState(answered=True, started=1_700_000_000, unanswered_cycles=1, camera_cycles=2),
        GIVEN_UP: BoardState(answered=False, switched_off=True, unanswered_cycles=3, recovery_attempts=1),
    }


def test_only_the_one_file_is_left_behind(tmp_path):
    memory.save(str(tmp_path), memory.render(states()))
    assert os.listdir(tmp_path) == [memory.FILE_NAME]


def test_a_write_that_fails_leaves_the_old_file_whole(tmp_path, monkeypatch):
    memory.save(str(tmp_path), memory.render(states()))
    before = (tmp_path / memory.FILE_NAME).read_text()

    def full(fd):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("fleet_watchdog.memory.os.fsync", full)
    with pytest.raises(MemoryUnusable, match="cannot write.*No space left"):
        memory.save(str(tmp_path), memory.render({}))
    assert (tmp_path / memory.FILE_NAME).read_text() == before


def test_a_directory_that_is_not_there_cannot_be_written(tmp_path):
    with pytest.raises(MemoryUnusable, match="cannot write"):
        memory.save(str(tmp_path / "absent"), memory.render({}))


@pytest.mark.parametrize("text", [
    "",
    "{",
    "[]",
    "null",
    "\xff",
    json.dumps({"ports": []}),
    json.dumps({"version": 3, "ports": []}),
    json.dumps({"version": 2, "ports": [entry()]}),  # version 2 needs link_up_at
    json.dumps({"version": 1}),
    json.dumps({"version": 1, "ports": {}}),
    json.dumps({"version": 1, "ports": ["sw2/p44"]}),
    json.dumps({"version": 1, "ports": [{"switch": 2, "port": 44}]}),
    json.dumps({"version": 1, "ports": [entry(answered="yes")]}),
    json.dumps({"version": 1, "ports": [entry(camera_cycles=True)]}),
    json.dumps({"version": 1, "ports": [entry(camera_cycles=-1)]}),
    json.dumps({"version": 1, "ports": [entry(port="44")]}),
    json.dumps({"version": 1, "ports": [entry(switched_off=0)]}),
    json.dumps({"version": 1, "ports": [entry(started=1.5)]}),
    json.dumps({"version": 1, "ports": [entry(recovery_attempts=None)]}),
    json.dumps({"version": 1, "ports": [entry(colour="red")]}),
    json.dumps({"version": 1, "ports": [entry(), entry()]}),
])
def test_a_file_that_does_not_parse_is_refused_and_named(tmp_path, text):
    """Taken for an empty memory, it would silently make every dead board one
    that is not ours."""
    (tmp_path / memory.FILE_NAME).write_bytes(text.encode("latin-1"))
    with pytest.raises(MemoryUnusable, match=memory.FILE_NAME):
        memory.load(str(tmp_path), "10.21")


def test_a_file_that_cannot_be_read_is_refused(tmp_path):
    (tmp_path / memory.FILE_NAME).mkdir()
    with pytest.raises(MemoryUnusable, match="cannot read"):
        memory.load(str(tmp_path), "10.21")


def test_only_one_service_at_a_time_has_the_memory(tmp_path):
    with memory.exclusive(str(tmp_path)):
        with pytest.raises(MemoryUnusable, match="already running"):
            with memory.exclusive(str(tmp_path)):
                pass
    with memory.exclusive(str(tmp_path)):
        pass


def test_when_a_link_was_last_seen_up_outlives_a_restart(tmp_path):
    memory.save(str(tmp_path), memory.render({OURS: BoardState(link_up_at=1_800_000_000)}))
    assert memory.load(str(tmp_path), "10.21") == {OURS: BoardState(link_up_at=1_800_000_000)}
    assert json.loads((tmp_path / memory.FILE_NAME).read_text())["version"] == 2


def test_a_version_1_file_is_read_as_one_in_which_no_link_was_seen_up(tmp_path):
    (tmp_path / memory.FILE_NAME).write_text(json.dumps({"version": 1, "ports": [entry(unanswered_cycles=2)]}))
    assert memory.load(str(tmp_path), "10.21") == {OURS: BoardState(answered=True, unanswered_cycles=2)}


@pytest.mark.parametrize("bad", [1.5, "yesterday", True, -1])
def test_a_link_time_of_the_wrong_kind_is_refused(tmp_path, bad):
    (tmp_path / memory.FILE_NAME).write_text(json.dumps({"version": 2, "ports": [entry(link_up_at=bad)]}))
    with pytest.raises(MemoryUnusable):
        memory.load(str(tmp_path), "10.21")
