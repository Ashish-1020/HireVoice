"""Domain exceptions. Services raise these; the API maps them to HTTP codes,
and the agent tool layer turns them into ``{"success": false, "error": ...}``."""

from __future__ import annotations


class DomainError(Exception):
    status_code = 400
    code = "bad_request"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        if code:
            self.code = code


class NotFoundError(DomainError):
    status_code = 404
    code = "not_found"


class ConflictError(DomainError):
    status_code = 409
    code = "conflict"


class PolicyViolation(DomainError):
    """A compliance/safety rule blocks the action (consent, opt-out, calling hours...)."""

    status_code = 422
    code = "policy_violation"


class InvalidStateTransition(DomainError):
    status_code = 409
    code = "invalid_state_transition"


class ProviderError(DomainError):
    status_code = 502
    code = "provider_error"
