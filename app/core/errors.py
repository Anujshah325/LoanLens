"""
app/core/errors.py
------------------
Domain exception hierarchy for LoanLens (M01).
Services raise LoanLensError subclasses; app/api/errors.py maps them to the JSON error envelope.
"""

from typing import Any


class LoanLensError(Exception):
    """Base exception for all domain and application errors in LoanLens."""

    code: str = "ERR_INTERNAL"
    http_status: int = 500

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        http_status: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        if http_status is not None:
            self.http_status = http_status
        self.details = details if details is not None else {}


class UnauthenticatedError(LoanLensError):
    code = "ERR_UNAUTHENTICATED"
    http_status = 401


class InvalidApiKeyError(LoanLensError):
    code = "ERR_INVALID_API_KEY"
    http_status = 403


class ForbiddenError(LoanLensError):
    code = "ERR_FORBIDDEN"
    http_status = 403


class NotFoundError(LoanLensError):
    code = "ERR_NOT_FOUND"
    http_status = 404


class ValidationFailedError(LoanLensError):
    code = "ERR_VALIDATION"
    http_status = 422


class PolicyProfileNotFoundError(LoanLensError):
    code = "ERR_POLICY_PROFILE_NOT_FOUND"
    http_status = 422


class TicketOutOfRangeError(LoanLensError):
    code = "ERR_TICKET_OUT_OF_RANGE"
    http_status = 422


class CommentsRequiredError(LoanLensError):
    code = "ERR_COMMENTS_REQUIRED"
    http_status = 422


class DuplicateExternalRefError(LoanLensError):
    code = "ERR_DUPLICATE_EXTERNAL_REF"
    http_status = 409


class InvalidStateError(LoanLensError):
    code = "ERR_INVALID_STATE"
    http_status = 409


class ApplicationImmutableError(LoanLensError):
    code = "ERR_APPLICATION_IMMUTABLE"
    http_status = 409


class StaleAnalysisError(LoanLensError):
    code = "ERR_STALE_ANALYSIS"
    http_status = 409


class UploadNotFoundError(LoanLensError):
    code = "ERR_UPLOAD_NOT_FOUND"
    http_status = 409


class NoFilesError(LoanLensError):
    code = "ERR_NO_FILES"
    http_status = 422


class UnsupportedFileTypeError(LoanLensError):
    code = "ERR_UNSUPPORTED_FILE_TYPE"
    http_status = 422


class TooManyFilesError(LoanLensError):
    code = "ERR_TOO_MANY_FILES"
    http_status = 422


class RateLimitedError(LoanLensError):
    code = "ERR_RATE_LIMITED"
    http_status = 429


class StorageError(LoanLensError):
    code = "ERR_STORAGE"
    http_status = 502
