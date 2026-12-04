"""Explicit domain errors raised by maintenance services."""


class MaintenanceError(Exception):
    """Base class for expected maintenance-domain failures."""


class InvalidTransitionError(MaintenanceError, ValueError):
    """Raised when a maintenance record cannot enter the requested status."""


class RecordNotFoundError(MaintenanceError, LookupError):
    """Raised when a maintenance record does not exist."""


class ConcurrentUpdateError(MaintenanceError):
    """Raised when a record changed after it was read for an update."""


class DuplicateRecordError(MaintenanceError):
    """Raised when an idempotency key conflicts with a different record."""
