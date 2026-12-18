"""What the service keeps across a restart: one JSON file in `state_dir`.

Which ports our login has worked on and when the board there last started, when
each port's link was last seen up, how many power cycles have been used up on
each, and which ports this service has switched off and not yet on again. A missing file is an empty memory, as at the first start. A file
that cannot be read or understood is an error, never an empty memory: that
would turn every board that is dead at the moment into one that is not ours.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
from typing import Iterator, Mapping

from .policy import BoardState
from .switches import Board, make_board

FILE_NAME = "ports.json"
LOCK_NAME = "ports.lock"
VERSION = 2
# Version 1 had no link_up_at; such a file is read as one in which no link was ever seen up.
_READABLE = (1, 2)

_FLAGS = ("answered", "switched_off")
_COUNTS = ("unanswered_cycles", "camera_cycles", "recovery_attempts")
_TIMES = ("started", "link_up_at")
_KEPT = (*_FLAGS, *_TIMES, *_COUNTS)
_KEYS = frozenset({"switch", "port", *_KEPT})
_KEYS_1 = _KEYS - {"link_up_at"}


class MemoryUnusable(Exception):
    """The file cannot be read, understood or written."""


@contextlib.contextmanager
def exclusive(state_dir: str) -> Iterator[None]:
    """Only one service at a time may act. A second one would take a port that
    the first has switched off for one that was left off, and each would write
    over what the other remembers."""
    path = os.path.join(state_dir, LOCK_NAME)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CREAT, 0o644)
    except OSError as exc:
        raise MemoryUnusable(f"cannot write {path}: {exc}") from exc
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise MemoryUnusable(f"{path} is locked: the service is already running") from None
        yield
    finally:
        os.close(fd)


def load(state_dir: str, pib_network: str) -> dict[Board, BoardState]:
    path = os.path.join(state_dir, FILE_NAME)
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        raise MemoryUnusable(f"cannot read {path}: {exc}") from exc
    try:
        return _parse(text, pib_network)
    except ValueError as exc:
        raise MemoryUnusable(
            f"{path} is not what this service writes: {exc}. Repair it, or remove "
            f"it to start with an empty memory; a board that does not answer then "
            f"is not restarted until it has answered once."
        ) from exc


def _parse(text: str, pib_network: str) -> dict[Board, BoardState]:
    data = json.loads(text)
    version = data.get("version") if isinstance(data, dict) else None
    if version not in _READABLE or not isinstance(data.get("ports"), list):
        raise ValueError(f'expected {{"version": {VERSION}, "ports": [...]}}')
    keys = _KEYS if version == VERSION else _KEYS_1
    states: dict[Board, BoardState] = {}
    for port in data["ports"]:
        if not isinstance(port, dict) or set(port) != keys:
            raise ValueError(f"a port needs exactly the keys {sorted(keys)}, got {port!r}")
        port = {"link_up_at": None, **port}
        # type(), not isinstance(): True is an int to Python.
        numbers = ["switch", "port", *_COUNTS] + [key for key in _TIMES if port[key] is not None]
        if any(type(port[key]) is not bool for key in _FLAGS) or any(
            type(port[key]) is not int or port[key] < 0 for key in numbers
        ):
            raise ValueError(f"a value of the wrong type in {port!r}")
        board = make_board(port["switch"], port["port"], pib_network)
        if board in states:
            raise ValueError(f"{board} is there twice")
        states[board] = BoardState(**{key: port[key] for key in _KEPT})
    return states


def render(states: Mapping[Board, BoardState]) -> str:
    """The file's text. A port about which there is nothing to remember is left out."""
    ports = [
        {"switch": board.switch, "port": board.port, **{key: getattr(state, key) for key in _KEPT}}
        for board, state in sorted(states.items(), key=lambda item: (item[0].switch, item[0].port))
        if any(getattr(state, key) for key in _KEPT)
    ]
    return json.dumps({"version": VERSION, "ports": ports}, indent=1) + "\n"


def save(state_dir: str, text: str) -> None:
    """Replace the file in one step: a crash leaves the old one or the new one."""
    path = os.path.join(state_dir, FILE_NAME)
    temporary = path + ".new"
    try:
        with open(temporary, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, path)
    except OSError as exc:
        raise MemoryUnusable(f"cannot write {path}: {exc}") from exc
