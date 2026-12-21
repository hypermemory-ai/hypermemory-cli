"""Tests for HyperMemoryClient — mock the HTTP transport layer."""

from __future__ import annotations

from unittest.mock import patch

import httpx
import pytest

from hypermemory_cli.client import BASE_PATH, HyperMemoryClient
from hypermemory_cli.config import Config
from hypermemory_cli.errors import ExitCode, HyperMemoryError


def _cfg(api_key: str = "hm_test_key_1234") -> Config:
    return Config(api_key=api_key, api_url="https://api.example.com")


def _mock_transport(responses: list[tuple[int, dict]]) -> httpx.MockTransport:
    """Return a MockTransport that yields responses in order."""
    call_idx = {"i": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        idx = call_idx["i"]
        call_idx["i"] += 1
        if idx < len(responses):
            status, body = responses[idx]
        else:
            status, body = responses[-1]
        return httpx.Response(status, json=body)

    return httpx.MockTransport(handler)


class TestClientRequests:
    def test_overview(self):
        expected = {"total_nodes": 42, "total_edges": 10}
        cfg = _cfg()
        client = HyperMemoryClient(cfg)
        client._http = httpx.Client(
            base_url=cfg.api_url + BASE_PATH,
            transport=_mock_transport([(200, expected)]),
        )
        result = client.overview()
        assert result == expected

    def test_recall(self):
        expected = {"nodes": [{"key": "test_node"}]}
        cfg = _cfg()
        client = HyperMemoryClient(cfg)
        client._http = httpx.Client(
            base_url=cfg.api_url + BASE_PATH,
            transport=_mock_transport([(200, expected)]),
        )
        result = client.recall("test query")
        assert result == expected

    def test_store(self):
        expected = {"status": "created", "key": "fact_test"}
        cfg = _cfg()
        client = HyperMemoryClient(cfg)
        client._http = httpx.Client(
            base_url=cfg.api_url + BASE_PATH,
            transport=_mock_transport([(200, expected)]),
        )
        result = client.store("fact_test", "A test fact", "fact")
        assert result["key"] == "fact_test"

    def test_store_with_data_and_rels(self):
        expected = {"status": "created", "key": "tech_redis"}
        cfg = _cfg()
        client = HyperMemoryClient(cfg)
        client._http = httpx.Client(
            base_url=cfg.api_url + BASE_PATH,
            transport=_mock_transport([(200, expected)]),
        )
        result = client.store(
            "tech_redis",
            "Redis cache",
            "technology",
            data={"version": "7.2"},
            relationships=[{"from_key": "tech_redis", "to_key": "component_api", "relationship": "caches for"}],
        )
        assert result["key"] == "tech_redis"

    def test_update(self):
        expected = {"status": "updated", "key": "fact_test"}
        cfg = _cfg()
        client = HyperMemoryClient(cfg)
        client._http = httpx.Client(
            base_url=cfg.api_url + BASE_PATH,
            transport=_mock_transport([(200, expected)]),
        )
        result = client.update("fact_test", description="Updated description")
        assert result["status"] == "updated"

    def test_forget(self):
        expected = {"status": "deleted"}
        cfg = _cfg()
        client = HyperMemoryClient(cfg)
        client._http = httpx.Client(
            base_url=cfg.api_url + BASE_PATH,
            transport=_mock_transport([(200, expected)]),
        )
        result = client.forget("fact_test")
        assert result["status"] == "deleted"

    def test_ingest(self):
        expected = {"nodes_created": 3, "edges_created": 2}
        cfg = _cfg()
        client = HyperMemoryClient(cfg)
        client._http = httpx.Client(
            base_url=cfg.api_url + BASE_PATH,
            transport=_mock_transport([(200, expected)]),
        )
        result = client.ingest("Alice and Bob work on Redis", context="meeting")
        assert result["nodes_created"] == 3

    def test_find_related(self):
        expected = {"root": "person_alice", "nodes": []}
        cfg = _cfg()
        client = HyperMemoryClient(cfg)
        client._http = httpx.Client(
            base_url=cfg.api_url + BASE_PATH,
            transport=_mock_transport([(200, expected)]),
        )
        result = client.find_related("person_alice", max_depth=2)
        assert result["root"] == "person_alice"

    def test_add_relationships(self):
        expected = {"status": "ok", "created": 1}
        cfg = _cfg()
        client = HyperMemoryClient(cfg)
        client._http = httpx.Client(
            base_url=cfg.api_url + BASE_PATH,
            transport=_mock_transport([(200, expected)]),
        )
        result = client.add_relationships([{"from_key": "a", "to_key": "b", "relationship": "relates"}])
        assert result["created"] == 1

    def test_get_nodes(self):
        expected = {"nodes": {"fact_a": {"node": {"key": "fact_a"}}}, "missing": [], "count": 1}
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["path"] = request.url.path
            captured["body"] = request.read().decode()
            return httpx.Response(200, json=expected)

        cfg = _cfg()
        client = HyperMemoryClient(cfg)
        client._http = httpx.Client(
            base_url=cfg.api_url + BASE_PATH,
            transport=httpx.MockTransport(handler),
        )
        result = client.get_nodes(["fact_a"], include_relationships=False, include_duplicates=False)
        assert result == expected
        assert captured["path"] == f"{BASE_PATH}/nodes"
        assert '"keys":["fact_a"]' in captured["body"]
        assert '"include_relationships":false' in captured["body"]
        assert '"include_duplicates":false' in captured["body"]

    def test_health(self):
        expected = {"status": "healthy"}
        cfg = _cfg()
        client = HyperMemoryClient(cfg)
        client._http = httpx.Client(
            base_url=cfg.api_url + BASE_PATH,
            transport=_mock_transport([(200, expected)]),
        )
        assert client.health()["status"] == "healthy"

    def test_export_create_sends_idempotency_key(self):
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["method"] = request.method
            captured["path"] = request.url.path
            captured["key"] = request.headers.get("idempotency-key")
            return httpx.Response(202, json={"export_id": "ex1", "status": "queued", "status_url": "/x"})

        cfg = _cfg()
        client = HyperMemoryClient(cfg, transport=httpx.MockTransport(handler))
        result = client.export_create()
        assert result["export_id"] == "ex1"
        assert captured["method"] == "POST"
        assert captured["path"] == f"{BASE_PATH}/exports"
        assert captured["key"]

    def test_skills_list(self):
        expected = {"catalog_version": "0.5.5", "skills": []}
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["method"] = request.method
            captured["path"] = request.url.path
            captured["body"] = request.read().decode()
            return httpx.Response(200, json=expected)

        cfg = _cfg()
        client = HyperMemoryClient(cfg)
        client._http = httpx.Client(
            base_url=cfg.api_url + BASE_PATH,
            transport=httpx.MockTransport(handler),
        )
        result = client.skills_list()
        assert result == expected
        assert captured["method"] == "POST"
        assert captured["path"] == f"{BASE_PATH}/skills"
        assert '"action":"list"' in captured["body"]

    def test_skill_get(self):
        expected = {"skill": {"variant": "general", "content": "skill text"}}
        cfg = _cfg()
        client = HyperMemoryClient(cfg)
        client._http = httpx.Client(
            base_url=cfg.api_url + BASE_PATH,
            transport=_mock_transport([(200, expected)]),
        )
        result = client.skill_get("general")
        assert result["skill"]["variant"] == "general"

    def test_skill_check(self):
        expected = {"update_available": True, "latest_version": "0.5.5"}
        cfg = _cfg()
        client = HyperMemoryClient(cfg)
        client._http = httpx.Client(
            base_url=cfg.api_url + BASE_PATH,
            transport=_mock_transport([(200, expected)]),
        )
        result = client.skill_check("legal", current_version="0.5.4")
        assert result["update_available"] is True


class TestClientErrorHandling:
    def test_401_with_api_key_exits(self):
        cfg = _cfg()
        client = HyperMemoryClient(cfg)
        client._http = httpx.Client(
            base_url=cfg.api_url + BASE_PATH,
            transport=_mock_transport([(401, {"detail": "Unauthorized"})]),
        )
        with pytest.raises(HyperMemoryError) as excinfo:
            client.overview()
        assert excinfo.value.exit_code == ExitCode.AUTH
        assert excinfo.value.status == 401

    def test_401_with_oauth_retries_then_succeeds(self):
        cfg = Config(
            api_url="https://api.example.com",
            access_token="old_token",
            refresh_token="refresh_tok",
        )
        expected = {"total_nodes": 5}
        client = HyperMemoryClient(cfg)
        client._http = httpx.Client(
            base_url=cfg.api_url + BASE_PATH,
            transport=_mock_transport(
                [
                    (401, {"detail": "Unauthorized"}),
                    (200, expected),
                ]
            ),
        )
        with patch("hypermemory_cli.auth.refresh_session", return_value="new_token"):
            result = client.overview()
        assert result == expected

    def test_401_with_oauth_refresh_fails_exits(self):
        cfg = Config(
            api_url="https://api.example.com",
            access_token="old_token",
            refresh_token="refresh_tok",
        )
        client = HyperMemoryClient(cfg)
        client._http = httpx.Client(
            base_url=cfg.api_url + BASE_PATH,
            transport=_mock_transport([(401, {"detail": "Unauthorized"})]),
        )
        with (
            patch("hypermemory_cli.auth.refresh_session", return_value=None),
            pytest.raises(HyperMemoryError) as excinfo,
        ):
            client.overview()
        assert excinfo.value.exit_code == ExitCode.AUTH

    def test_500_error_exits(self):
        cfg = _cfg()
        client = HyperMemoryClient(cfg)
        client._http = httpx.Client(
            base_url=cfg.api_url + BASE_PATH,
            transport=_mock_transport([(500, {"detail": "Internal Server Error"})]),
        )
        with pytest.raises(HyperMemoryError) as excinfo:
            client.overview()
        assert excinfo.value.exit_code == ExitCode.SERVER
        assert excinfo.value.message == "Internal Server Error"

    def test_connect_error_exits(self):
        def raise_connect_error(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("Connection refused")

        cfg = _cfg()
        client = HyperMemoryClient(cfg)
        client._http = httpx.Client(
            base_url=cfg.api_url + BASE_PATH,
            transport=httpx.MockTransport(raise_connect_error),
        )
        with pytest.raises(HyperMemoryError) as excinfo:
            client.overview()
        assert excinfo.value.exit_code == ExitCode.NETWORK
