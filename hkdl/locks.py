"""Advisory locks, released only by closing their descriptors.

Commands own ordering and scope: root first, then sorted Variant paths, then
git.lock. Root and Variant locks never wait and raise Conflict; only git.lock
waits, and its holder takes no other lock, so waiting cannot deadlock. Run
passes only its Variant descriptors to CMD; closing the wrapper's copies leaves
CMD's locks intact. Never unlock explicitly: flock shares that state with CMD.
"""

import errno
import fcntl
import os
from pathlib import Path

from .diagnostics import get_logger
from .errors import Conflict
from .io import notice


logger = get_logger(__name__)


class Lock:
    def __init__(self, path: Path, exclusive: bool = False, wait: bool = False) -> None:
        self.path = path
        self.exclusive = exclusive
        self.wait = wait
        self.fd = None

    def __enter__(self):
        descriptor = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o666)
        try:
            mode = fcntl.LOCK_EX if self.exclusive else fcntl.LOCK_SH
            try:
                fcntl.flock(descriptor, mode | fcntl.LOCK_NB)
            except OSError as error:
                if not self.wait or error.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                logger.debug("lock waited path=%s exclusive=%s", self.path, self.exclusive)
                logger.warning("waiting for git.lock: %s", self.path)
                notice(f"waiting for lock: {self.path}")
                fcntl.flock(descriptor, mode)
        except BaseException as error:
            os.close(descriptor)
            if isinstance(error, OSError) and error.errno in (errno.EACCES, errno.EAGAIN) and not self.wait:
                raise Conflict(f"lock is held: {self.path}") from None
            raise
        self.fd = descriptor
        logger.debug("lock taken path=%s exclusive=%s", self.path, self.exclusive)
        return self

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
            logger.debug("lock released path=%s", self.path)

    def __exit__(self, *_exc) -> None:
        self.close()
