"""Best-effort diagnostics owned by CLI processes, separate from Run records.

CLI configures the hkdl logger; library imports only silence unconfigured loggers.
Each emit opens and closes its append file, so local midnight selects a new date
and CMD inherits no stream.
Formatting and filesystem failures are swallowed here, never by stderr logging.
"""

import logging
import os
from datetime import datetime
from pathlib import Path

logger = logging.getLogger('hkdl')
logger.addHandler(logging.NullHandler())
logger.propagate = False


def get_logger(name: str) -> logging.Logger:
    """Return a module logger without enabling diagnostics in library callers."""
    return logging.getLogger(name)


class _DailyLog(logging.Handler):
    def __init__(self, directory: Path) -> None:
        super().__init__()
        self.directory = directory

    def emit(self, record: logging.LogRecord) -> None:
        try:
            written = datetime.now().astimezone()
            message = record.getMessage().replace('\r', r'\r').replace('\n', r'\n')
            line = f'{written.isoformat(timespec="seconds")} {record.levelname} {record.process} {record.name} {message}\n'
            if record.exc_info:
                line += logging.Formatter().formatException(record.exc_info) + '\n'
            self.directory.mkdir(parents=True, exist_ok=True)
            with open(self.directory / f'hkdl-{written.date()}.log', 'a', encoding='utf-8', errors='backslashreplace') as stream:
                stream.write(line)
        except Exception:
            pass


def configure(root: Path) -> None:
    """Configure only CLI diagnostics; never print an invalid setting's value."""
    from .io import notice

    setting = os.environ.get('HKDL_LOG_LEVEL', 'info').lower()
    valid = setting in ('debug', 'info', 'warning', 'error')
    logger.setLevel(getattr(logging, setting.upper()) if valid else logging.INFO)
    for handler in logger.handlers:
        handler.close()
    logger.handlers = [_DailyLog(root / '.hkdl/log')]
    if not valid:
        notice('warning: invalid HKDL_LOG_LEVEL; using info')


def command_finished(log: logging.Logger, code: int, failure=None) -> None:
    """Log the exit code; attach a traceback only when an exception caused it."""
    log.info('command exit_code=%s', code)
    if code:
        log.error('command failed exit_code=%s', code, exc_info=failure)
