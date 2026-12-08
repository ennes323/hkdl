"""FIFO requests and log observation, independent of stored process identifiers.

The runner owns Channel from preparation through end.json publication. Channel
only receives requests; its caller chooses the live process or group to signal.
Stop and logs probe the FIFO before checking completion and never take locks.
"""

from __future__ import annotations

import errno
import os
import sys
import time
from pathlib import Path
from typing import Optional

from .diagnostics import get_logger
from .errors import Conflict, NotFound
from .io import notice
from .layout import Root, RunRef


logger = get_logger(__name__)


class Channel:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.path = directory / "control"
        self.fd: Optional[int] = None
        self.stop_requested = False

    def create(self) -> None:
        """Keep both FIFO ends open so admission has no readerless window."""
        os.mkfifo(self.path)
        self.fd = os.open(self.path, os.O_RDWR | os.O_NONBLOCK)
        logger.debug("control created path=%s", self.path)

    def receive(self) -> bool:
        """Consume pending stop requests without waiting; leave signaling to CMD's owner."""
        try:
            data = os.read(self.fd, 4096)
        except BlockingIOError:
            return False
        if data:
            logger.debug("control stop received path=%s", self.path)
            self.stop_requested = True
            return True
        return False

    def close(self) -> None:
        """Close after publication; retain the FIFO when end.json could not be written."""
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        if (self.directory / "end.json").is_file():
            self.path.unlink()
        logger.debug("control closed path=%s", self.path)


def _directory(root: Root, name: str) -> Path:
    ref = root.resolve(name, expected=3) if isinstance(name, str) else name
    directory = root.run_dir(ref)
    if not (directory / "start.json").is_file():
        raise NotFound(f"no Run: {root.display(ref, deleted=True)}")
    return directory


def open_writer(directory: Path) -> Optional[int]:
    """Probe for a FIFO reader without waiting; the caller owns a returned fd."""
    try:
        logger.debug("control probe path=%s", directory / "control")
        return os.open(directory / "control", os.O_WRONLY | os.O_NONBLOCK)
    except OSError as error:
        if error.errno in (errno.ENXIO, errno.ENOENT):
            return None
        raise


def _ended_or_gone(directory: Path) -> int:
    if (directory / "end.json").is_file():
        return 0
    raise Conflict(f"no supervisor reads {directory / 'control'}; the Run has not ended")


def stop(root: Root, name: str, timeout: float = 30) -> int:
    """Request SIGTERM over the FIFO, then wait only for the immutable end record."""
    directory = _directory(root, name)
    descriptor = open_writer(directory)
    if descriptor is None:
        return _ended_or_gone(directory)
    try:
        try:
            os.write(descriptor, b"stop\n")
            logger.debug("control stop sent path=%s", directory / "control")
        except BrokenPipeError:
            return _ended_or_gone(directory)
    finally:
        os.close(descriptor)
    deadline = time.monotonic() + timeout
    while True:
        if (directory / "end.json").is_file():
            return 0
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            label = root.display(name, deleted=True) if isinstance(name, RunRef) else name
            notice(f"{label}: CMD still runs at the timeout")
            return 6
        time.sleep(min(.1, remaining))


def logs(root: Root, name: str, follow: bool = False) -> int:
    """Copy bytes as appended, then drain once more after completion or reader loss."""
    directory = _directory(root, name)
    offset = 0

    def drain() -> None:
        nonlocal offset
        try:
            stream = open(directory / "output.log", "rb")
        except FileNotFoundError:
            return
        with stream:
            stream.seek(offset)
            while True:
                data = stream.read(65536)
                if not data:
                    break
                sys.stdout.buffer.write(data)
                offset += len(data)
        sys.stdout.buffer.flush()

    while True:
        drain()
        if not follow:
            return 0
        descriptor = open_writer(directory)
        if descriptor is not None:
            os.close(descriptor)
        ended = (directory / "end.json").is_file()
        if descriptor is None or ended:
            drain()
            return 0
        time.sleep(.1)
