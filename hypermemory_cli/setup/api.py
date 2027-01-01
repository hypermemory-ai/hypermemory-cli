"""Small, bounded REST calls used by setup, doctor and the hooks.

Authenticated calls go through the CLI's HyperMemoryClient, so an expired OAuth
access token is refreshed once (and the new tokens saved to the keyring or the
config file) exactly as for interactive commands. Hooks must fail open and doctor
reports each failure, so these helpers turn the client's HyperMemoryError into
ApiError, and bound both the request and the refresh by the caller's timeout.
"""

from __future__ import annotations

import contextlib
import io
from typing import Any

import httpx

from ..config import Config
from ..errors import ExitCode, HyperMemoryError

MEMORY_BASE = "/api/v1/memory"


class ApiError(Exception):
    """A HyperMemory API call that did not succeed; `kind` is auth, network, or http.

    `refused` is True when the server rejected the request itself, so that sending the same
    one again cannot succeed. `status` is the HTTP status of a server that answered."""

    def __init__(self, kind: str, message: str, *, refused: bool = False, status: int | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.refused = refused
        self.status = status


NOT_LOGGED_IN = "hm is not logged in (run `hm login`)"


def load_credentials() -> tuple[Config | None, str]:
    """(credentials, problem): the hm CLI credentials, or None and why they could not be loaded.

    load_config reports a missing login by raising HyperMemoryError (exit code AUTH);
    nothing may escape into a hook, and any stderr output is replaced by `problem`.
    """
    from .. import config

    with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
        try:
            return config.load_config(), ""
        except HyperMemoryError as exc:
            if exc.exit_code == ExitCode.AUTH:
                return None, NOT_LOGGED_IN
            return None, f"hm credentials could not be loaded: {exc.message}"
        except Exception as exc:  # e.g. an unreadable credential store
            return None, f"hm credentials could not be loaded: {exc}"


def _api_error(method: str, path: str, error: HyperMemoryError, refresh_outcome: str | None) -> ApiError:
    where = f"{method} {MEMORY_BASE}{path}"
    if error.exit_code in (ExitCode.AUTH, ExitCode.FORBIDDEN):
        refresh = {
            "failed": "; the OAuth token refresh failed",
            "refreshed": " even after an OAuth token refresh",
        }.get(refresh_outcome or "", "")
        return ApiError("auth", f"{where} was rejected ({error.status}){refresh}; run `hm login`")
    if error.exit_code == ExitCode.NETWORK:
        return ApiError("network", f"{where} failed: {error.message}")
    return ApiError(
        "http",
        f"{where} returned HTTP {error.status}: {error.message[:300]}",
        refused=error.exit_code == ExitCode.REJECTED and error.retryable is not True,
        status=error.status,
    )


def call(cfg: Config, method: str, path: str, *, body: dict[str, Any] | None = None, timeout: float) -> Any:
    """One authenticated memory API call (`path` is relative to /api/v1/memory).

    A 401 triggers at most one OAuth refresh (bounded by `timeout`) and one retry.
    """
    from ..client import HyperMemoryClient

    client = HyperMemoryClient(cfg, timeout=timeout, refresh_timeout=timeout)
    try:
        return client.get(path) if method == "GET" else client.post(path, body or {})
    except HyperMemoryError as error:
        raise _api_error(method, path, error, client.refresh_outcome) from error
    finally:
        client.close()


def recall(
    cfg: Config, query: str, *, timeout: float, organization_id: str | None = None
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """(the user's own results, the whole answer); `organization_id` is a project's binding, sent when set."""
    body: dict[str, Any] = {"query": query}
    if organization_id is not None:
        body["organization_id"] = organization_id
    data = call(cfg, "POST", "/recall", body=body, timeout=timeout)
    if not isinstance(data, dict):
        raise ApiError("http", "recall returned a non-object response")
    results = data.get("results", data.get("nodes"))
    if not isinstance(results, list):
        raise ApiError("http", "recall response has no results list")
    return [item for item in results if isinstance(item, dict)], data


def report_tokens(cfg: Config, report: dict[str, Any], *, timeout: float) -> None:
    """Records one token usage report; the server keeps the first of two with the same number."""
    call(cfg, "POST", "/hm_tokens", body=report, timeout=timeout)


def skill_get(cfg: Config, variant: str, *, timeout: float) -> dict[str, Any]:
    data = call(
        cfg,
        "POST",
        "/skills",
        body={"action": "get", "variant": variant, "include_content": True},
        timeout=timeout,
    )
    skill = data.get("skill") if isinstance(data, dict) else None
    if not isinstance(skill, dict) or not isinstance(skill.get("content"), str) or not skill["content"].strip():
        raise ApiError("http", f"skill variant {variant!r} came back without content")
    if not isinstance(skill.get("version"), str):
        raise ApiError("http", f"skill variant {variant!r} came back without a version")
    return skill


def health(cfg: Config, *, timeout: float) -> None:
    """The unauthenticated liveness endpoint at the API root."""
    url = cfg.api_url.rstrip("/") + "/health"
    try:
        response = httpx.get(url, timeout=timeout)
    except httpx.TimeoutException as exc:
        raise ApiError("network", f"GET /health timed out after {timeout:g}s") from exc
    except httpx.HTTPError as exc:
        raise ApiError("network", f"GET /health failed: {type(exc).__name__}: {exc}") from exc
    if response.status_code >= 400:
        raise ApiError("http", f"GET /health returned HTTP {response.status_code}: {response.text[:300]}")


def overview(cfg: Config, *, timeout: float) -> dict[str, Any]:
    data = call(cfg, "GET", "/overview", timeout=timeout)
    if not isinstance(data, dict):
        raise ApiError("http", "overview returned a non-object response")
    return data
