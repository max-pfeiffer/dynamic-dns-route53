"""Exception hierarchy.

Every expected failure raises a subclass of `DdnsError`. The entrypoint logs those with their
message only; any other exception is unexpected and is logged with its stack trace.
"""


class DdnsError(Exception):
    """Base class of all expected errors; the run fails with a clear message."""


class SettingsError(DdnsError):
    """Invalid runtime settings (environment variables)."""


class ConfigError(DdnsError):
    """Invalid or unreadable records config file; `details` lists every problem found."""

    def __init__(self, message: str, details: list[str] | None = None) -> None:
        super().__init__(message)
        self.details = details or [message]


class Terminated(BaseException):
    """The process received SIGTERM, e.g. because the Job's `activeDeadlineSeconds` was reached.

    A `BaseException` (like `KeyboardInterrupt`), so no `except Exception` on the way up to the
    entrypoint swallows it.
    """
