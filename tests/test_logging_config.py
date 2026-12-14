import logging
import io
import os
import sqlite3
import stat
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

import database
from logging_config import (
    LOG_TOTAL_HARD_CAP_BYTES,
    CappedRotatingFileHandler,
    _LogBudget,
    configure_logging,
    get_error_logger,
    get_operations_logger,
)


class LoggingConfigTests(unittest.TestCase):
    def test_rotated_readwrite_and_error_logs_share_a_strict_total_cap(self):
        with tempfile.TemporaryDirectory() as tempdir:
            configure_logging(
                directory=tempdir,
                total_cap_bytes=900,
                file_max_bytes=128,
                backup_count=4,
            )
            operations = get_operations_logger()
            errors = get_error_logger()
            error_console = next(
                handler
                for handler in errors.handlers
                if isinstance(handler, logging.StreamHandler)
                and not isinstance(handler, CappedRotatingFileHandler)
            )
            error_console.setStream(io.StringIO())

            for index in range(80):
                operations.info("database operation=read count=%d", index)
                errors.error("feature sync failed error_type=TimeoutError")

            files = list(Path(tempdir).glob("vibely-*.log*"))
            total = sum(path.stat().st_size for path in files)

            self.assertLessEqual(total, 900)
            self.assertTrue(files)
            self.assertTrue(all(path.stat().st_size <= 128 for path in files))
            self.assertTrue(
                any(path.name.startswith("vibely-readwrite.log") for path in files)
            )
            self.assertTrue(
                any(path.name.startswith("vibely-error.log") for path in files)
            )
            self.assertTrue(logging.getLogger("uvicorn.access").disabled)
            for logger in (operations, errors):
                for handler in logger.handlers:
                    handler.close()
                    logger.removeHandler(handler)

    def test_logger_never_echoes_a_record_when_file_write_fails(self):
        with tempfile.TemporaryDirectory() as tempdir:
            budget = _LogBudget(tempdir, 1024)
            handler = CappedRotatingFileHandler(
                Path(tempdir) / "vibely-error.log",
                budget,
                max_bytes=128,
                backup_count=0,
            )
            record = logging.LogRecord(
                "vibely.errors", logging.ERROR, __file__, 1,
                "sensitive-message-body", (), None,
            )
            output = io.StringIO()
            with patch.object(
                budget, "prune_to_budget", side_effect=OSError("disk full")
            ), redirect_stderr(output):
                handler.emit(record)

            self.assertNotIn("sensitive-message-body", output.getvalue())
            self.assertIn("details were not emitted", output.getvalue())
            handler.close()

    def test_application_records_reach_console_and_rotating_files(self):
        with tempfile.TemporaryDirectory() as tempdir:
            stdout = io.StringIO()
            stderr = io.StringIO()
            with patch("sys.stdout", stdout), patch("sys.stderr", stderr):
                configure_logging(
                    directory=tempdir,
                    total_cap_bytes=4096,
                    file_max_bytes=1024,
                    backup_count=1,
                )
                get_operations_logger().info("feature store initialized")
                get_operations_logger().info(
                    "database operation=SELECT backend=local"
                )
                get_error_logger().error(
                    "profile route failed error_type=ValueError"
                )
                get_error_logger().warning(
                    "admin bot transient error error_type=NetworkError"
                )
                for logger in (get_operations_logger(), get_error_logger()):
                    for handler in logger.handlers:
                        handler.flush()

            readwrite_log = Path(tempdir, "vibely-readwrite.log").read_text()
            error_log = Path(tempdir, "vibely-error.log").read_text()
            self.assertEqual(stdout.getvalue().count("feature store initialized"), 1)
            self.assertNotIn("database operation=SELECT", stdout.getvalue())
            self.assertIn("database operation=SELECT", readwrite_log)
            self.assertIn("feature store initialized", readwrite_log)
            self.assertIn("profile route failed", stderr.getvalue())
            self.assertEqual(stderr.getvalue().count("profile route failed"), 1)
            self.assertIn("profile route failed", error_log)
            self.assertIn("admin bot transient error", stderr.getvalue())
            self.assertIn("admin bot transient error", error_log)
            self.assertNotIn("profile route failed", stdout.getvalue())

            for logger in (get_operations_logger(), get_error_logger()):
                for handler in list(logger.handlers):
                    logger.removeHandler(handler)
                    handler.close()

    def test_database_error_logs_exclude_sql_text_and_bound_parameters(self):
        with tempfile.TemporaryDirectory() as tempdir:
            configure_logging(
                directory=tempdir,
                total_cap_bytes=4096,
                file_max_bytes=1024,
                backup_count=1,
            )
            wrapper = database._ConnWrapper.__new__(database._ConnWrapper)
            wrapper._use_turso = False
            wrapper._local = sqlite3.connect(":memory:")

            with self.assertRaises(sqlite3.OperationalError):
                wrapper.execute(
                    "SELECT value FROM missing_table WHERE value=?",
                    ("private-message-and-secret",),
                )

            for logger in (get_operations_logger(), get_error_logger()):
                for handler in list(logger.handlers):
                    handler.flush()
            error_log = Path(tempdir, "vibely-error.log").read_text()
            self.assertIn("operation=SELECT", error_log)
            self.assertIn("OperationalError", error_log)
            self.assertNotIn("missing_table", error_log)
            self.assertNotIn("private-message-and-secret", error_log)
            wrapper._local.close()

            if os.name == "posix":
                self.assertEqual(
                    stat.S_IMODE(Path(tempdir, "vibely-error.log").stat().st_mode),
                    0o600,
                )
            for logger in (get_operations_logger(), get_error_logger()):
                for handler in list(logger.handlers):
                    logger.removeHandler(handler)
                    handler.close()

    def test_database_begin_failure_is_logged_and_propagated(self):
        class FailingConnection:
            def execute(self, _sql):
                raise sqlite3.OperationalError("sensitive transaction detail")

        with tempfile.TemporaryDirectory() as tempdir:
            configure_logging(
                directory=tempdir,
                total_cap_bytes=4096,
                file_max_bytes=1024,
                backup_count=1,
            )
            wrapper = database._ConnWrapper.__new__(database._ConnWrapper)
            wrapper._use_turso = False
            wrapper._local = FailingConnection()

            with self.assertRaisesRegex(
                RuntimeError, "Database transaction could not be started"
            ):
                wrapper.begin()

            for logger in (get_operations_logger(), get_error_logger()):
                for handler in list(logger.handlers):
                    handler.flush()
            error_log = Path(tempdir, "vibely-error.log").read_text()
            self.assertIn("database transaction begin failed", error_log)
            self.assertIn("OperationalError", error_log)
            self.assertNotIn("sensitive transaction detail", error_log)
            for logger in (get_operations_logger(), get_error_logger()):
                for handler in list(logger.handlers):
                    logger.removeHandler(handler)
                    handler.close()

    def test_database_rollback_and_close_failures_are_logged(self):
        class FailingConnection:
            def rollback(self):
                raise sqlite3.OperationalError("sensitive rollback detail")

            def close(self):
                raise sqlite3.OperationalError("sensitive close detail")

        with tempfile.TemporaryDirectory() as tempdir:
            configure_logging(
                directory=tempdir,
                total_cap_bytes=4096,
                file_max_bytes=1024,
                backup_count=1,
            )
            wrapper = database._ConnWrapper.__new__(database._ConnWrapper)
            wrapper._use_turso = False
            wrapper._local = FailingConnection()

            wrapper.rollback()
            wrapper.close()

            for logger in (get_operations_logger(), get_error_logger()):
                for handler in list(logger.handlers):
                    handler.flush()
            error_log = Path(tempdir, "vibely-error.log").read_text()
            self.assertIn("database rollback failed", error_log)
            self.assertIn("database close failed", error_log)
            self.assertNotIn("sensitive", error_log)
            for logger in (get_operations_logger(), get_error_logger()):
                for handler in list(logger.handlers):
                    logger.removeHandler(handler)
                    handler.close()

    def test_total_cap_cannot_be_configured_above_1500_mb(self):
        with tempfile.TemporaryDirectory() as tempdir:
            with self.assertRaises(ValueError):
                configure_logging(
                    directory=tempdir,
                    total_cap_bytes=LOG_TOTAL_HARD_CAP_BYTES + 1,
                    file_max_bytes=100,
                )


if __name__ == "__main__":
    unittest.main()
