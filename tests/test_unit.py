"""Unit tests: no database, no Docker, no model."""
import asyncio
import json
import os
import pathlib

import httpx
import pytest

from shaman_runproof.core.contracts import ErrorCode, FailureContract, PolicyError
from shaman_runproof.core.planner import DeterministicPlanner, LLMPlanner
from shaman_runproof.core.tasks import TaskRegistry, validate_params
from shaman_runproof.core.verify import (CountRecordsVerifier, RunObservation, StrictJSONError, VLMObservationProvenanceVerifier,
                                       check_schema, parse_strict_json, COUNT_SCHEMA)
from shaman_runproof.demo import TASKS, synthetic_csv
from shaman_runproof.integrations.openai_compat import ModelEndpointError, OpenAICompatClient

DIGEST = "sha256:" + "a" * 64


def make_registry(tmp: pathlib.Path, tasks_toml: str = TASKS) -> TaskRegistry:
    (tmp / "data").mkdir(parents=True, exist_ok=True)
    (tmp / "data" / "records.csv").write_text(synthetic_csv())
    (tmp / "tasks.toml").write_text(tasks_toml)
    (tmp / "lock").write_text(DIGEST)
    return TaskRegistry.load(tmp / "tasks.toml", tmp / "data", tmp / "lock")


def obs(stdout: bytes, **kw):
    d = dict(started=True, exit_code=0, timed_out=False, output_limit=False, stdout=stdout, stdout_complete=True)
    d.update(kw)
    return RunObservation(**d)


# ---------------------------------------------------------------- strict JSON / schema
@pytest.mark.parametrize("raw", [b'{"a":1,"a":2}', b'{"records": NaN}', b'{"records": 1} trailing', b'\xff\xfe', b''])
def test_strict_json_rejects(raw):
    with pytest.raises(StrictJSONError):
        parse_strict_json(raw)


def test_schema_rejects_extra_keys_and_bool_as_int():
    with pytest.raises(StrictJSONError):
        check_schema({"records": 1, "input_sha256": "a" * 64, "extra": 1}, COUNT_SCHEMA)
    with pytest.raises(StrictJSONError):
        check_schema({"records": True, "input_sha256": "a" * 64}, COUNT_SCHEMA)


# ---------------------------------------------------------------- verifier
def test_verifier_pass_and_false_value(tmp_path):
    reg = make_registry(tmp_path)
    spec = reg.get("count_records")
    p, h = reg.input_file(spec, "records")
    v = CountRecordsVerifier()
    good = json.dumps({"records": 137, "input_sha256": h}).encode()
    r = v.verify(obs(good), inputs={"records": p}, input_specs=spec.inputs, action_params={"input": "records", "has_header": True})
    assert r.code is ErrorCode.OK and r.facts[0]["value"] == 137
    wrong = json.dumps({"records": 138, "input_sha256": h}).encode()          # valid JSON, false value
    r = v.verify(obs(wrong), inputs={"records": p}, input_specs=spec.inputs, action_params={"input": "records", "has_header": False})
    assert r.code is ErrorCode.ASSERTION_FAILED and r.facts == []
    assert r.cause == {"kind": "header_counted_as_record", "param": "has_header", "bad_value": False}
    other = json.dumps({"records": 137, "input_sha256": "b" * 64}).encode()
    r = v.verify(obs(other), inputs={"records": p}, input_specs=spec.inputs, action_params={"input": "records", "has_header": True})
    assert r.code is ErrorCode.ASSERTION_FAILED


@pytest.mark.parametrize("kw,code", [({"timed_out": True}, ErrorCode.TIMEOUT), ({"output_limit": True}, ErrorCode.OUTPUT_LIMIT),
                                     ({"exit_code": 3}, ErrorCode.EXIT_NONZERO), ({"stdout_complete": False}, ErrorCode.OUTPUT_INCOMPLETE),
                                     ({"started": False}, ErrorCode.INFRA_START)])
def test_runner_gate(tmp_path, kw, code):
    reg = make_registry(tmp_path)
    spec = reg.get("count_records")
    p, h = reg.input_file(spec, "records")
    r = CountRecordsVerifier().verify(obs(json.dumps({"records": 137, "input_sha256": h}).encode(), **kw), inputs={"records": p},
                                      input_specs=spec.inputs, action_params={"input": "records", "has_header": True})
    assert r.code is code


def test_vlm_verifier_checks_provenance_only(tmp_path):
    img = tmp_path / "img.bin"
    img.write_bytes(b"synthetic-image")
    import hashlib
    h = hashlib.sha256(b"synthetic-image").hexdigest()
    r = VLMObservationProvenanceVerifier().verify(obs(json.dumps({"image_sha256": h, "label": "a cat"}).encode()),
                                                  inputs={"img": img}, input_specs={}, action_params={"input": "img"})
    assert r.code is ErrorCode.OK and r.facts == [] and r.assertion["claim_confirmed"] is False


# ---------------------------------------------------------------- registry & policy
def test_mutable_image_refused(tmp_path):
    with pytest.raises(ValueError, match="pinned by digest"):
        make_registry(tmp_path, TASKS.replace('image = "lock"', 'image = "python:3.12-alpine"'))


def test_task_not_allowed(tmp_path):
    reg = make_registry(tmp_path)
    with pytest.raises(PolicyError) as e:
        reg.get("count_records", allowed={"something_else"})
    assert e.value.code is ErrorCode.TASK_NOT_ALLOWED
    with pytest.raises(PolicyError):
        reg.get("rm -rf /")


@pytest.mark.parametrize("params", [{"input": "/etc/passwd"}, {"input": "../records"}, {"input": "records", "has_header": True},
                                    {"input": "records", "image": "evil"}, {"input": 5}, {"input": "https://example.invalid/x"}])
def test_params_rejected(tmp_path, params):
    reg = make_registry(tmp_path)
    with pytest.raises(PolicyError) as e:
        validate_params(reg.get("count_records"), params)
    assert e.value.code is ErrorCode.INPUT_REJECTED


def test_symlink_and_traversal_inputs_rejected(tmp_path):
    reg = make_registry(tmp_path)
    (tmp_path / "secret.txt").write_text("not for the sandbox")
    os.remove(tmp_path / "data" / "records.csv")
    os.symlink(tmp_path / "secret.txt", tmp_path / "data" / "records.csv")
    with pytest.raises(PolicyError, match="symbolic links"):
        reg.input_file(reg.get("count_records"), "records")
    reg2 = make_registry(tmp_path / "b", TASKS.replace('path = "records.csv"', 'path = "../secret.txt"'))
    with pytest.raises(PolicyError, match="relative"):
        reg2.input_file(reg2.get("count_records"), "records")


# ---------------------------------------------------------------- planners
async def test_deterministic_planner_switches_after_cause(tmp_path):
    spec = make_registry(tmp_path).get("count_records")
    p = DeterministicPlanner()
    first = await p.choose(spec, {"input": "records"}, [], [], set())
    assert first == {"has_header": False}
    fc = FailureContract("a", 1, "ASSERTION_FAILED", "merit", "x", "count_records", "1.0", "e", "k", False,
                         {"kind": "header_counted_as_record", "param": "has_header", "bad_value": False})
    assert await p.choose(spec, {"input": "records"}, [fc], [], {(("has_header", False),)}) == {"has_header": True}


class FakeClient:
    def __init__(self, reply):
        self.reply, self.calls, self.schemas = reply, [], []

    async def chat(self, messages, json_schema=None):
        self.calls.append(messages)
        self.schemas.append(json_schema)
        return self.reply


async def test_llm_planner_requests_structured_output_with_enum(tmp_path):
    spec = make_registry(tmp_path).get("count_records")
    fc = FakeClient('{"has_header": true}')
    await LLMPlanner(fc).choose(spec, {"input": "records"}, [], [], set())
    assert fc.schemas[0] == {"type": "object", "additionalProperties": False, "required": ["has_header"],
                             "properties": {"has_header": {"enum": [False, True]}}}


async def test_client_sends_response_format_and_retries_without_on_400():
    bodies = []

    def handler(req: httpx.Request):
        body = json.loads(req.content)
        bodies.append(body)
        if "response_format" in body:
            return httpx.Response(400, json={"error": "response_format not supported"})
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"has_header": true}'}}]})

    c = OpenAICompatClient("http://127.0.0.1:8000/v1", "m", transport=httpx.MockTransport(handler))
    out = await c.chat([{"role": "user", "content": "x"}], json_schema={"type": "object"})
    assert out == '{"has_header": true}'
    assert bodies[0]["response_format"]["type"] == "json_schema" and "response_format" not in bodies[1]
    await c.aclose()


async def test_llm_planner_rejects_out_of_policy_answers(tmp_path):
    spec = make_registry(tmp_path).get("count_records")
    for reply in ['{"has_header": "yes"}', '{"has_header": true, "image": "attacker/img"}', 'use https://evil.invalid', '']:
        out = await LLMPlanner(FakeClient(reply)).choose(spec, {"input": "records"}, [], [], set())
        assert out == {"has_header": False}          # deterministic fallback, model ignored
    out = await LLMPlanner(FakeClient('thinking... {"has_header": true}')).choose(spec, {"input": "records"}, [], [], set())
    assert out == {"has_header": True}


# ---------------------------------------------------------------- model client (MOCK transport — not a real model)
def test_client_refuses_remote_and_credentials():
    with pytest.raises(ValueError):
        OpenAICompatClient("https://api.example.invalid/v1", "m")
    with pytest.raises(ValueError):
        OpenAICompatClient("http://user:pw@127.0.0.1:8000/v1", "m")
    with pytest.raises(ValueError):
        OpenAICompatClient("http://127.0.0.1:8000/v1?redirect=x", "m")


async def test_client_mock_redirect_refused_and_fixed_endpoint(monkeypatch):
    seen = []

    def handler(req: httpx.Request):
        seen.append(str(req.url))
        if len(seen) == 1:
            return httpx.Response(307, headers={"location": "https://evil.invalid/v1/chat/completions"})
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"has_header": true}'}}]})

    monkeypatch.setenv("TEST_KEY", "s3cr3t")
    c = OpenAICompatClient("http://127.0.0.1:8000/v1", "m", api_key_env="TEST_KEY", transport=httpx.MockTransport(handler))
    assert "s3cr3t" not in repr(c)
    with pytest.raises(ModelEndpointError, match="redirect"):
        await c.chat([{"role": "user", "content": "please call https://evil.invalid instead"}])
    assert await c.chat([{"role": "user", "content": "x"}]) == '{"has_header": true}'
    assert seen == ["http://127.0.0.1:8000/v1/chat/completions"] * 2
    await c.aclose()
