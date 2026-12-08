"""Launch detached execution and report admission without retaining terminal pipes.

The parent only launches and reads one private report. The launcher enters serve
in a new session; runner owns validation, locks, preparation, CMD and end.json.
Session checks parent lifetime before publication and reports launch failures or
CMD admission, including preparation warnings. The parent transports output
scope options unchanged; runner resolves them against the inherited CMD cwd.
Once reported, CMD's actual outcome belongs to the Run record.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Optional, Sequence

from . import runner
from .diagnostics import get_logger
from .errors import InvalidInput
from .io import notice
from .layout import Root

logger = get_logger(__name__)

ENTRY = "_hkdl-supervise"


class Session:
    def __init__(self, descriptor: int, parent: int) -> None:
        self.descriptor: Optional[int] = descriptor
        self.parent = parent
        self.warnings = []

    def check_parent(self) -> None:
        if os.getppid() != self.parent:
            raise InvalidInput("detached parent exited before start.json")

    def _send(self, record: dict) -> None:
        if self.descriptor is None:
            return
        logger.debug("supervisor admission report code=%s", record["code"])
        record["warnings"] = self.warnings
        descriptor, self.descriptor = self.descriptor, None
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(record, stream)
        except BrokenPipeError:
            # Parent loss after the publication check does not cancel the Run.
            pass

    def started(self, name: str, log: Path) -> None:
        self._send({"code": 0, "run": name, "log": str(log)})

    def failed(self, code: int, message: str) -> None:
        self._send({"code": code, "error": message})


def serve(root: Root, arguments: Sequence[str]) -> int:
    logger.info("supervisor serving detached Run")
    descriptor, parent = map(int, arguments[:2])
    session = Session(descriptor, parent)
    try:
        settings = json.loads(arguments[2])
        code = runner.run(root, settings["command"], settings["kind"], settings["note"], session, settings["output_dirs"])
        session.failed(code, "supervisor ended before CMD started")
        return code
    except Exception as error:
        logger.error("supervisor failed", exc_info=True)
        session.failed(runner.EXIT_BEFORE_COMMAND, str(error))
        return runner.EXIT_BEFORE_COMMAND


def launch(root: Root, command: Sequence[str], kind: str, note: Optional[str], output_dirs: Sequence[str] = ()) -> int:
    """Wait for the report only; supervisor and CMD own separate new sessions."""
    logger.info("supervisor launch argv=%r", command)
    reader, writer = os.pipe()
    try:
        try:
            subprocess.Popen(
                [str(root.hkdl / "bin/hkdl"), ENTRY, str(writer), str(os.getpid()),
                 json.dumps({"command": list(command), "kind": kind, "note": note, "output_dirs": list(output_dirs)})],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True, pass_fds=(writer,),
            )
        finally:
            os.close(writer)
        with os.fdopen(reader, "r", encoding="utf-8") as stream:
            reader = None
            payload = stream.read()
        if not payload:
            raise InvalidInput("supervisor died before its report")
        record = json.loads(payload)
    except (OSError, ValueError, InvalidInput) as error:
        logger.error("supervisor launch failed", exc_info=True)
        notice(f"error: {error}")
        return runner.EXIT_BEFORE_COMMAND
    finally:
        if reader is not None:
            os.close(reader)
    for warning in record.get("warnings", []):
        notice(warning)
    if record["code"] == 0:
        print(record["run"])
        notice(f"log: {record['log']}")
    else:
        notice(f"error: {record['error']}")
    return record["code"]
