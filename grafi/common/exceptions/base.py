"""
Base exception classes for the Grafi framework.
"""

import time
from typing import Any
from typing import Dict
from typing import Optional

from grafi.common.models.invoke_context import InvokeContext


class GrafiError(Exception):
    """Base exception for all Grafi framework errors.

    Attributes:
        message: Human-readable error message
        context: Additional context information about the error
        cause: The underlying exception that caused this error
        timestamp: When the error occurred
        severity: Error severity level
    """

    def __init__(
        self,
        message: str,
        invoke_context: Optional[InvokeContext] = None,
        cause: Optional[Exception] = None,
        severity: str = "ERROR",
    ):
        super().__init__(message)
        self.message = message
        self.cause = cause
        self.invoke_context = invoke_context
        self.timestamp = time.time()
        self.severity = severity

    def __str__(self) -> str:
        base_msg = f"[{self.severity}] {self.message}"
        if ids := self.request_ids():
            base_msg = f"{base_msg} [Invoke Context: {ids}]"
        if self.cause:
            base_msg = f"{base_msg} [Caused by: {type(self.cause).__name__}: {str(self.cause)}]"
        return base_msg

    def request_ids(self) -> Dict[str, Any]:
        """The ids of the request it failed in, if it holds its context: not
        the request's free-form kwargs, which an error's text and details,
        logged and traced, should not show."""
        if not isinstance(self.invoke_context, InvokeContext):
            return {}
        return self.invoke_context.model_dump(exclude={"kwargs"}, warnings=False)

    def to_dict(self) -> Dict[str, Any]:
        """Convert error to dictionary for structured logging."""
        return {
            "error_type": type(self).__name__,
            "message": self.message,
            "timestamp": self.timestamp,
            "severity": self.severity,
            "cause": str(self.cause) if self.cause else None,
            "invoke_context": self.request_ids() or None,
        }


class ValidationError(GrafiError):
    """Raised when input validation fails."""

    pass
