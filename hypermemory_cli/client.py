"""HTTP client wrapping the HyperMemory memory REST API (/api/v1/memory).

Every method calls one route of the public REST API with the arguments that
route takes. Failures raise
:class:`HyperMemoryError` carrying the server's error envelope and the CLI
exit code for it.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import quote

import httpx

from .config import Config
from .errors import ExitCode, HyperMemoryError

logger = logging.getLogger(__name__)

BASE_PATH = "/api/v1/memory"
TIMEOUT = 30.0
# A Weekly Summary is counted, drawn and sent while the request waits, on a server that may be doing it for others.
WEEKLY_SUMMARY_TIMEOUT = 60.0


def _drop_none(body: dict[str, Any]) -> dict[str, Any]:
    """Omit unset optional arguments so the server applies its defaults."""
    return {k: v for k, v in body.items() if v is not None}


class HyperMemoryClient:
    def __init__(
        self,
        cfg: Config,
        transport: httpx.BaseTransport | None = None,
        *,
        timeout: float = TIMEOUT,
        refresh_timeout: float | None = None,
    ) -> None:
        self._cfg = cfg
        self._refresh_timeout = refresh_timeout
        # None until a 401 triggers an OAuth refresh; then "refreshed" or "failed".
        self.refresh_outcome: str | None = None
        self._http = httpx.Client(
            base_url=cfg.api_url + BASE_PATH,
            headers={"Authorization": f"Bearer {cfg.auth_header}"},
            timeout=timeout,
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    # ── Transport ──────────────────────────────────────────────

    def _send(self, method: str, path: str, *, stream: bool = False, **kwargs: Any) -> httpx.Response:
        try:
            request = self._http.build_request(method, path, **kwargs)
            return self._http.send(request, stream=stream)
        except httpx.TimeoutException:
            raise HyperMemoryError(
                "request timed out", exit_code=ExitCode.NETWORK, code="timeout", retryable=True
            ) from None
        except httpx.TransportError as exc:
            raise HyperMemoryError(
                f"cannot reach API server ({exc.__class__.__name__})",
                exit_code=ExitCode.NETWORK,
                code="network_error",
                retryable=True,
            ) from None

    def _refresh_oauth(self) -> bool:
        """Swap in a refreshed OAuth access token; False when not possible."""
        if self._cfg.api_key or not (self._cfg.access_token and self._cfg.refresh_token):
            return False
        from .auth import REFRESH_TIMEOUT, refresh_session

        new_token = refresh_session(timeout=self._refresh_timeout or REFRESH_TIMEOUT)
        self.refresh_outcome = "refreshed" if new_token else "failed"
        if not new_token:
            return False
        self._cfg.access_token = new_token
        self._http.headers["Authorization"] = f"Bearer {new_token}"
        return True

    @staticmethod
    def _body(resp: httpx.Response) -> Any:
        try:
            return resp.json()
        except ValueError:
            return resp.text

    def _raise_for_error(self, resp: httpx.Response) -> None:
        if resp.status_code < 400:
            return
        body = self._body(resp)
        error = HyperMemoryError.from_response(resp.status_code, body)
        if resp.status_code == 401:
            error.message = f"{error.message} (run `hm login` to re-authenticate)"
        raise error

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        resp = self._send(method, path, **kwargs)
        if resp.status_code == 401 and self._refresh_oauth():
            resp = self._send(method, path, **kwargs)
        self._raise_for_error(resp)
        return self._body(resp)

    def get(self, path: str, params: dict | None = None) -> Any:
        return self._request("GET", path, params=params)

    def post(self, path: str, body: dict, headers: dict | None = None) -> Any:
        return self._request("POST", path, json=body, headers=headers)

    @contextmanager
    def stream_get(self, url: str) -> Iterator[httpx.Response]:
        """GET `url` (absolute, or relative to BASE_PATH) as a streamed response."""
        resp = self._send("GET", url, stream=True)
        if resp.status_code == 401 and self._refresh_oauth():
            resp.close()
            resp = self._send("GET", url, stream=True)
        try:
            if resp.status_code >= 400:
                resp.read()
                self._raise_for_error(resp)
            yield resp
        finally:
            resp.close()

    # ── Read tools ─────────────────────────────────────────────

    def overview(self, organization_id: str | None = None) -> dict:
        params = {"organization_id": organization_id} if organization_id is not None else None
        return self.get("/overview", params=params)

    def recall(
        self,
        query: str,
        max_results: int | None = None,
        force_regex: bool | None = None,
        session_id: str | None = None,
        organization_id: str | None = None,
    ) -> dict:
        body = {
            "query": query,
            "max_results": max_results,
            "force_regex": force_regex,
            "session_id": session_id,
            "organization_id": organization_id,
        }
        return self.post("/recall", _drop_none(body))

    def get_nodes(
        self,
        keys: list[str],
        include_relationships: bool | None = True,
        include_duplicates: bool | None = True,
        relationship_detail: str | None = None,
        participant_limit: int | None = None,
        include_enrichment_history: bool | None = None,
        include_session_relationships: bool | None = None,
        organization_id: str | None = None,
    ) -> dict:
        body = {
            "keys": keys,
            "include_relationships": include_relationships,
            "include_duplicates": include_duplicates,
            "relationship_detail": relationship_detail,
            "participant_limit": participant_limit,
            "include_enrichment_history": include_enrichment_history,
            "include_session_relationships": include_session_relationships,
            "organization_id": organization_id,
        }
        return self.post("/nodes", _drop_none(body))

    def find_related(
        self,
        start_node: str,
        max_depth: int | None = None,
        query: str | None = None,
        max_nodes: int | None = 50,
        relationship_pattern: str | None = None,
        lens: str | None = None,
        session_id: str | None = None,
        organization_id: str | None = None,
    ) -> dict:
        body = {
            "start_node": start_node,
            "max_nodes": max_nodes,
            "max_depth": max_depth,
            "query": query,
            "relationship_pattern": relationship_pattern,
            "lens": lens,
            "session_id": session_id,
            "organization_id": organization_id,
        }
        return self.post("/find-related", _drop_none(body))

    def get_relationships(self, key: str) -> dict:
        """Every edge and hyperedge of one node. The route takes no query string."""
        return self.get(f"/relationships/{quote(key, safe='')}")

    def timeline(
        self,
        query: str | None = None,
        node_key: str | None = None,
        period: str | None = None,
        start: str | None = None,
        end: str | None = None,
        limit: int | None = 50,
    ) -> dict:
        body = {"limit": limit, "query": query, "node_key": node_key, "period": period, "start": start, "end": end}
        return self.post("/timeline", _drop_none(body))

    def list_orphans(self, limit: int = 50, cursor: str | None = None, organization_id: str | None = None) -> dict:
        params = {"limit": str(limit)}
        if cursor is not None:
            params["cursor"] = cursor
        if organization_id is not None:
            params["organization_id"] = organization_id
        return self.get("/orphans", params=params)

    def list_files(self, file_type: str | None = None, search: str | None = None, limit: int = 50) -> dict:
        params: dict[str, str] = {"limit": str(limit)}
        if file_type:
            params["file_type"] = file_type
        if search:
            params["search"] = search
        return self.get("/files", params=params)

    def tabular(self, mode: str, file_id: str, **args: Any) -> dict:
        """One hm_tabular query; `mode` selects the route and is sent in the body."""
        if mode not in ("outline", "range", "search", "trace"):
            raise ValueError(f"unknown tabular mode: {mode}")
        body = _drop_none({"mode": mode, "file_id": file_id, **args})
        return self.post(f"/tabular/{mode}", body)

    # ── Write tools ────────────────────────────────────────────

    def store(
        self,
        key: str,
        description: str,
        node_type: str | None = None,
        data: dict | None = None,
        relationships: list[dict] | None = None,
        assets: list[str] | None = None,
        search_text: str | None = None,
        session_id: str | None = None,
        if_exists: str | None = None,
    ) -> dict:
        body = {
            "key": key,
            "description": description,
            "node_type": node_type,
            "data": data,
            "relationships": relationships,
            "assets": assets,
            "search_text": search_text,
            "session_id": session_id,
            "if_exists": if_exists,
        }
        return self.post("/store", _drop_none(body))

    def ingest(self, text: str, context: str | None = None) -> dict:
        return self.post("/ingest", _drop_none({"text": text, "context": context}))

    def hm_tokens(self, report: dict[str, Any]) -> dict:
        return self.post("/hm_tokens", report)

    def update(
        self,
        key: str | None = None,
        description: str | None = None,
        node_type: str | None = None,
        data: dict | None = None,
        assets: list[str] | None = None,
        search_text: str | None = None,
        edge_id: str | None = None,
        edge_version: int | None = None,
    ) -> dict:
        body = {
            "key": key,
            "edge_id": edge_id,
            "edge_version": edge_version,
            "description": description,
            "node_type": node_type,
            "data": data,
            "assets": assets,
            "search_text": search_text,
        }
        return self.post("/update", _drop_none(body))

    def forget(self, key: str | None = None, edge_id: str | None = None, edge_version: int | None = None) -> dict:
        return self.post("/forget", _drop_none({"key": key, "edge_id": edge_id, "edge_version": edge_version}))

    def add_relationships(self, relationships: list[dict]) -> dict:
        return self.post("/relationships", {"relationships": relationships})

    def timeline_write(
        self,
        summary: str,
        meta: dict | None = None,
        segments: list[dict[str, Any]] | None = None,
        usage: dict[str, Any] | None = None,
    ) -> dict:
        body = {"summary": summary, "meta": meta, "segments": segments, "usage": usage}
        return self.post("/timeline/write", _drop_none(body))

    def upload_file(
        self,
        filename: str,
        content_base64: str,
        description: str | None = None,
        node_key: str | None = None,
    ) -> dict:
        body = {
            "filename": filename,
            "content_base64": content_base64,
            "description": description,
            "node_key": node_key,
        }
        return self.post("/upload-file", _drop_none(body))

    # ── Skills ─────────────────────────────────────────────────

    def skills_list(self, name: str | None = None, include_content: bool | None = None) -> dict:
        body = {"action": "list", "name": name, "include_content": include_content}
        return self.post("/skills", _drop_none(body))

    def skill_get(
        self,
        variant: str | None = None,
        include_content: bool | None = True,
        name: str | None = None,
        skill_id: str | None = None,
    ) -> dict:
        body = {
            "action": "get",
            "variant": variant,
            "include_content": include_content,
            "name": name,
            "skill_id": skill_id,
        }
        return self.post("/skills", _drop_none(body))

    def skill_check(
        self,
        variant: str | None = None,
        current_version: str | None = None,
        include_content: bool | None = None,
        name: str | None = None,
        skill_id: str | None = None,
    ) -> dict:
        body = {
            "action": "check_update",
            "variant": variant,
            "name": name,
            "current_version": current_version,
            "include_content": include_content,
            "skill_id": skill_id,
        }
        return self.post("/skills", _drop_none(body))

    # ── Weekly Summary ─────────────────────────────────────────

    def weekly_summary(self, time_zone: str | None = None) -> dict:
        """Whether there is a summary to write now and, if so, the week's entries and the instructions."""
        params = {"time_zone": time_zone} if time_zone is not None else None
        return self._request("GET", "/weekly-summary", params=params, timeout=WEEKLY_SUMMARY_TIMEOUT)

    def weekly_summary_check(self, answer: dict, fingerprint: str, time_zone: str | None = None) -> dict:
        """What is wrong with an answer: {problems, complete, times}."""
        body = _drop_none({"answer": answer, "fingerprint": fingerprint, "time_zone": time_zone})
        return self._request("POST", "/weekly-summary/check", json=body, timeout=WEEKLY_SUMMARY_TIMEOUT)

    def weekly_summary_send(self, answer: dict, fingerprint: str, time_zone: str | None = None) -> dict:
        """Has the email made and sent: {sent, problems}. A second request for the same week sends nothing."""
        body = _drop_none({"answer": answer, "fingerprint": fingerprint, "time_zone": time_zone})
        return self._request("POST", "/weekly-summary", json=body, timeout=WEEKLY_SUMMARY_TIMEOUT)

    # ── Operations ─────────────────────────────────────────────

    def health(self) -> dict:
        """Authenticated health: {status: ok|degraded, checks: {...}}."""
        return self.get("/health")

    def ready(self) -> dict:
        """Readiness: 200 {status: ready}, 503 {status: not_ready}."""
        return self.get("/ready")

    # ── Asynchronous graph export ──────────────────────────────

    def export_create(self, idempotency_key: str | None = None) -> dict:
        """POST /exports → 202 {export_id, status, status_url}."""
        key = idempotency_key or str(uuid.uuid4())
        return self.post("/exports", {}, headers={"Idempotency-Key": key})

    def export_status(self, export_id: str) -> dict:
        """GET /exports/{id} → status queued|running|published|failed|expired."""
        return self.get(f"/exports/{quote(export_id, safe='')}")

    def export_download_url(self, download_url: str) -> str:
        """The absolute URL of a status resource's relative ``download_url``."""
        if download_url.startswith(("http://", "https://")):
            return download_url
        return self._cfg.api_url + download_url
