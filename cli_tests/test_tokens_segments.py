"""hm hm_tokens sends `segments` only in the contract's shape, a list of
{"category", "weight"} objects, and refuses any other shape locally with the reason
(the server rejects string- and map-shaped segments with `/segments ... is not of
type "array"`)."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
import respx

from cli_tests.conftest import load_contract, make_runner
from hypermemory_cli.commands.tokens import SEGMENTS_SCHEMA
from hypermemory_cli.config import Config
from hypermemory_cli.errors import ExitCode
from hypermemory_cli.main import app

API = "https://api.example.com"
TOKENS_URL = f"{API}/api/v1/memory/hm_tokens"
runner = make_runner()
ARRAY = [
    {"category": "coding", "weight": 70},
    {"category": "memory", "weight": 20},
    {"category": "writing", "weight": 10},
]


@pytest.fixture
def cfg():
    with patch("hypermemory_cli.main.load_config", return_value=Config(api_key="hm_test", api_url=API)):
        yield


def _report(segments) -> str:
    return json.dumps(
        {
            "ai_tool": "claude_code",
            "provider": "anthropic",
            "model": "m",
            "session_id": "s",
            "turn_sequence": 1,
            "measurement_quality": "self_estimated",
            "segments": segments,
        }
    )


def _sent(segments):
    with respx.mock as mock:
        route = mock.post(TOKENS_URL).respond(json={"status": "recorded"})
        result = runner.invoke(app, ["hm_tokens", _report(segments)])
        assert result.exit_code == 0, result.output + str(result.stderr)
        return json.loads(route.calls.last.request.content)["segments"]


def test_segments_schema_matches_the_contract():
    tools = {tool["name"]: tool for tool in load_contract("HM_MEMORY_CONTRACT")["mcp"]["tools"]}
    assert tools["hm_tokens"]["input_schema"]["properties"]["segments"] == SEGMENTS_SCHEMA


def test_array_is_sent_unchanged(cfg):
    assert _sent(ARRAY) == ARRAY


@pytest.mark.parametrize(
    ("segments", "message"),
    [
        (json.dumps(ARRAY), "must be an array, got str"),
        ("coding 70, memory 20, context 10", "must be an array, got str"),
        ({"coding": 70, "memory": 20, "context": 10}, "must be an array, got dict"),
        (json.dumps({"coding": 70, "memory": 30}), "must be an array, got str"),
        (70, "must be an array"),
        ({"category": "coding", "weight": 100}, "must be an array"),
        ([{"category": "typing", "weight": 100}], "is not one of"),
        ([{"category": "coding", "weight": "100"}], "must be an integer"),
        ([{"category": "coding", "weight": 0}], "outside 1..100"),
        ([{"category": "coding"}], "missing 'weight'"),
        ([{"category": "coding", "weight": 70.5}], "must be an integer"),
        (["coding"], "must be an object"),
    ],
)
def test_invalid_segments_fail_locally(cfg, segments, message):
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(TOKENS_URL).respond(json={"status": "recorded"})
        result = runner.invoke(app, ["hm_tokens", _report(segments)])
        assert not route.called
    assert result.exit_code == ExitCode.USAGE
    assert message in result.stderr
