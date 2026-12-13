import logging
import os
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path


LOG_TOTAL_HARD_CAP_BYTES = 1_500_000_000
LOG_TOTAL_CAP_BYTES = 1_400_000_000
LOG_FILE_MAX_BYTES = 100_000_000
LOG_BACKUP_COUNT = 6
_MANAGED_PREFIXES = ("vibely-readwrite.log", "vibely-error.log")
_CONFIGURED = {}


class _LogBudget:
    def __init__(self, directory, max_total_bytes):
        self.directory = Path(directory)
        self.max_total_bytes = int(max_total_bytes)
        self.lock = threading.RLock()

    def _files(self):
        files = []
        for path in self.directory.iterdir():
            if path.is_file() and any(
                path.name.startswith(prefix) for prefix in _MANAGED_PREFIXES
            ):
                files.append(path)
        return files

    def size_bytes(self):
        return sum(path.stat().st_size for path in self._files())

    def prune_to_budget(self, incoming_bytes=0):
        files = self._files()
        total = sum(path.stat().st_size for path in files)
        archives = sorted(
            (
                path for path in files
                if path.name not in _MANAGED_PREFIXES
            ),
            key=lambda path: (path.stat().st_mtime, path.name),
        )
        while total + incoming_bytes > self.max_total_bytes and archives:
            path = archives.pop(0)
            size = path.stat().st_size
            path.unlink()
            total -= size
        if total + incoming_bytes > self.max_total_bytes:
            raise OSError("Managed log files reached the configured total cap.")


class CappedRotatingFileHandler(RotatingFileHandler):
    def __init__(
        self,
        filename,
        budget,
        max_bytes=LOG_FILE_MAX_BYTES,
        backup_count=LOG_BACKUP_COUNT,
    ):
        self.budget = budget
        super().__init__(
            filename,
            mode="a",
            maxBytes=int(max_bytes),
            backupCount=int(backup_count),
            encoding="utf-8",
            delay=False,
        )
        os.chmod(self.baseFilename, 0o600)
        with self.budget.lock:
            if os.path.getsize(self.baseFilename) >= self.maxBytes:
                self.doRollover()
            self.budget.prune_to_budget()

    def emit(self, record):
        try:
            with self.budget.lock:
                message = self.format(record)
                terminator_bytes = self.terminator.encode("utf-8")
                data = (message + self.terminator).encode("utf-8")
                if len(data) > self.maxBytes:
                    suffix = "..."
                    message_limit = self.maxBytes - len(
                        suffix.encode("utf-8")
                    ) - len(terminator_bytes)
                    message = (
                        data[:message_limit].decode("utf-8", errors="ignore")
                        + suffix
                    )
                    data = (message + self.terminator).encode("utf-8")
                current_size = os.path.getsize(self.baseFilename)
                if current_size and current_size + len(data) > self.maxBytes:
                    self.doRollover()
                self.budget.prune_to_budget(len(data))
                if self.stream is None:
                    self.stream = self._open()
                    os.chmod(self.baseFilename, 0o600)
                self.stream.write(message + self.terminator)
                self.flush()
                self.budget.prune_to_budget()
        except Exception:
            self.handleError(record)

    def handleError(self, record):
        try:
            sys.stderr.write(
                "[LOGGING] A managed log write failed; details were not emitted.\n"
            )
        except Exception:
            pass


class _DatabaseConsoleFilter(logging.Filter):
    def filter(self, record):
        return not (
            record.name == "vibely.operations"
            and record.getMessage().startswith("database operation=")
        )


def _logger(name, handlers, level):
    logger = logging.getLogger(name)
    logger.setLevel(level)
    logger.propagate = False
    for existing in list(logger.handlers):
        logger.removeHandler(existing)
        existing.close()
    for handler in handlers:
        logger.addHandler(handler)
    return logger


def configure_logging(
    directory=None,
    total_cap_bytes=LOG_TOTAL_CAP_BYTES,
    file_max_bytes=LOG_FILE_MAX_BYTES,
    backup_count=LOG_BACKUP_COUNT,
):
    if not 0 < int(total_cap_bytes) <= LOG_TOTAL_HARD_CAP_BYTES:
        raise ValueError("The configured total log cap must be at most 1500 MB.")
    if not 16 <= int(file_max_bytes) < int(total_cap_bytes):
        raise ValueError("Per-file log limit must be positive and below the total cap.")
    if int(backup_count) < 0:
        raise ValueError("backup_count cannot be negative.")

    configured_directory = Path(
        directory
        or os.getenv(
            "VIBELY_LOG_DIR",
            str(Path(__file__).resolve().parent / "logs"),
        )
    ).expanduser().resolve()
    configured_directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = (configured_directory, int(total_cap_bytes), int(file_max_bytes), int(backup_count))
    if _CONFIGURED.get(key):
        return

    budget = _LogBudget(configured_directory, total_cap_bytes)
    readwrite_handler = CappedRotatingFileHandler(
        configured_directory / "vibely-readwrite.log",
        budget,
        max_bytes=file_max_bytes,
        backup_count=backup_count,
    )
    error_handler = CappedRotatingFileHandler(
        configured_directory / "vibely-error.log",
        budget,
        max_bytes=file_max_bytes,
        backup_count=backup_count,
    )
    operations_console = logging.StreamHandler(sys.stdout)
    operations_console.addFilter(_DatabaseConsoleFilter())
    errors_console = logging.StreamHandler(sys.stderr)
    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%SZ",
    )
    formatter.converter = time.gmtime
    readwrite_handler.setFormatter(formatter)
    error_handler.setFormatter(formatter)
    operations_console.setFormatter(formatter)
    errors_console.setFormatter(formatter)
    _logger(
        "vibely.operations",
        [readwrite_handler, operations_console],
        logging.INFO,
    )
    _logger(
        "vibely.errors",
        [error_handler, errors_console],
        logging.WARNING,
    )
    access_logger = logging.getLogger("uvicorn.access")
    access_logger.disabled = True
    access_logger.propagate = False
    _CONFIGURED[key] = (budget, readwrite_handler, error_handler)


def get_operations_logger():
    return logging.getLogger("vibely.operations")


def get_error_logger():
    return logging.getLogger("vibely.errors")
