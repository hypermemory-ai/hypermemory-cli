"""Typed CLI errors and the stable process exit codes `hm` returns.

The exit codes are part of the CLI's public interface (documented in
docs/reference.md, "Exit Codes"); agents branch on them, so a value never changes
meaning once released.
"""

from __future__ import annotations

from enum import IntEnum
from typing import Any


class ExitCode(IntEnum):
    OK = 0
    ERROR = 1  # unexpected or local failure (file I/O, malformed server answer)
    USAGE = 2  # invalid command-line usage (Click's own code for usage errors)
    AUTH = 3  # no credentials, or the server rejected them (401)
    FORBIDDEN = 4  # authenticated but not permitted, or a plan limit (402, 403)
    NOT_FOUND = 5  # the addressed resource does not exist or is gone (404, 410)
    REJECTED = 6  # the server rejected the request as invalid (400, 409, 413, 415, 422)
    RATE_LIMITED = 7  # too many requests (429)
    SERVER = 8  # server or dependency failure (5xx)
    NETWORK = 9  # the server could not be reached, or the request timed out
    INCOMPLETE = 10  # a long-running operation failed, expired, or outlived --timeout


def exit_code_for_status(status: int) -> ExitCode:
    """The exit code for an HTTP error status."""
    if status == 401:
        return ExitCode.AUTH
    if status in (402, 403):
        return ExitCode.FORBIDDEN
    if status in (404, 410):
        return ExitCode.NOT_FOUND
    if status == 429:
        return ExitCode.RATE_LIMITED
    if status >= 500:
        return ExitCode.SERVER
    if status >= 400:
        return ExitCode.REJECTED
    return ExitCode.ERROR


class HyperMemoryError(Exception):
    """A failure the CLI reports to the user and maps to an exit code."""

    def __init__(
        self,
        message: str,
        *,
        exit_code: ExitCode = ExitCode.ERROR,
        code: str = "error",
        status: int | None = None,
        retryable: bool | None = None,
        request_id: str | None = None,
        body: Any = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.exit_code = exit_code
        self.code = code
        self.status = status
        self.retryable = retryable
        self.request_id = request_id
        self.body = body

    @classmethod
    def from_response(cls, status: int, body: Any) -> HyperMemoryError:
        """Build the error for an HTTP error answer.

        The memory REST API's error envelope is ``{"error", "detail", "retryable",
        "request_id"}``; older answers carry only ``detail``.
        """
        code = f"http_{status}"
        detail: Any = body
        retryable = None
        request_id = None
        if isinstance(body, dict):
            if isinstance(body.get("error"), str):
                code = body["error"]
            elif isinstance(body.get("code"), str):
                code = body["code"]
            detail = body.get("detail", body.get("message", body))
            if isinstance(body.get("retryable"), bool):
                retryable = body["retryable"]
            if isinstance(body.get("request_id"), str):
                request_id = body["request_id"]
        message = detail if isinstance(detail, str) else str(detail)
        return cls(
            message,
            exit_code=exit_code_for_status(status),
            code=code,
            status=status,
            retryable=retryable,
            request_id=request_id,
            body=body,
        )

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "error": self.code,
            "detail": self.message,
            "exit_code": int(self.exit_code),
        }
        if self.status is not None:
            payload["status"] = self.status
        if self.retryable is not None:
            payload["retryable"] = self.retryable
        if self.request_id is not None:
            payload["request_id"] = self.request_id
        if isinstance(self.body, dict):
            extra = {k: v for k, v in self.body.items() if k not in payload and k not in ("detail", "message")}
            if extra:
                payload["server"] = extra
        return payload
