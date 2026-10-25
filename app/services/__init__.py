"""Domain errors and service layer exports."""

from __future__ import annotations


class ServiceError(Exception):
    """Base error raised by Tessella services."""


class NotFoundError(ServiceError):
    """Requested entity does not exist."""


class ValidationError(ServiceError):
    """Input failed deterministic validation."""


class ConflictError(ServiceError):
    """Action conflicts with current state or concurrency invariants."""


class InvalidTransitionError(ConflictError):
    """Requested lifecycle state transition is disallowed."""


class SecurityViolationError(ServiceError):
    """Action violated path jail, Git safety, or localhost security rules."""
