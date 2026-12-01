"""Use one bundled SQLite driver for every application database connection."""

from __future__ import annotations

try:
    import pysqlite3 as sqlite3
except ImportError as error:
    raise RuntimeError(
        "pysqlite3==0.6.2 is required; install the pinned project dependencies."
    ) from error


MINIMUM_SQLITE_VERSION = (3, 51, 3)


def verify_sqlite_runtime(
    version_info: tuple[int, int, int] | None = None,
    version_string: str | None = None,
) -> str:
    """Reject SQLite runtimes below the minimum validated for shared WAL use."""

    actual_info = sqlite3.sqlite_version_info if version_info is None else version_info
    actual_string = sqlite3.sqlite_version if version_string is None else version_string
    if actual_info < MINIMUM_SQLITE_VERSION:
        minimum = ".".join(str(part) for part in MINIMUM_SQLITE_VERSION)
        raise RuntimeError(
            f"Unsafe SQLite runtime {actual_string}; SQLite {minimum} or newer is "
            "required for this application's shared WAL database."
        )
    return actual_string


SQLITE_RUNTIME_VERSION = verify_sqlite_runtime()
