"""Planner on a REAL local OpenAI-compatible model (opt-in). Set:
  SHAMAN_RUNPROOF_TEST_MODEL_URL  e.g. http://127.0.0.1:8000/v1 (vLLM) or any local OpenAI-compatible server
  SHAMAN_RUNPROOF_TEST_MODEL      model name
Skipped (not passed) when unset."""
import os

import pytest

from shaman_runproof.core.contracts import FailureContract
from shaman_runproof.core.planner import LLMPlanner
from shaman_runproof.integrations.openai_compat import OpenAICompatClient
from test_unit import make_registry

URL, MODEL = os.environ.get("SHAMAN_RUNPROOF_TEST_MODEL_URL"), os.environ.get("SHAMAN_RUNPROOF_TEST_MODEL")
pytestmark = [pytest.mark.model, pytest.mark.skipif(not (URL and MODEL), reason="no local model configured")]


async def test_real_model_planner_learns_from_failure_contract(tmp_path):
    spec = make_registry(tmp_path).get("count_records")
    client = OpenAICompatClient(URL, MODEL, timeout_s=300, max_tokens=4096)
    fc = FailureContract("a", 1, "ASSERTION_FAILED", "merit", "valid JSON, but the count disagrees with the independent count",
                         "count_records", "1.0", "e", "k", False,
                         {"kind": "header_counted_as_record", "param": "has_header", "bad_value": False})
    calls = []
    orig = client.chat

    async def spy(messages, **kw):
        out = await orig(messages, **kw)
        calls.append(out)
        return out
    client.chat = spy
    planner = LLMPlanner(client)
    fallback_used = []
    real_fallback = planner.fallback.choose

    async def watch_fallback(*a, **kw):          # the model's answer must be USED, not replaced by the fallback
        fallback_used.append(True)
        return await real_fallback(*a, **kw)
    planner.fallback.choose = watch_fallback
    try:
        choice = await planner.choose(spec, {"input": "records"}, [fc], [], {(("has_header", False),)})
    finally:
        await client.aclose()
    assert not fallback_used, f"model answer was rejected and the fallback planner was used; raw reply: {calls[-1][:300]!r}"
    assert calls, "model was not called"
    assert choice == {"has_header": True}
    # the answer was produced by the model (not the fallback): it must contain a parseable JSON object
    assert "has_header" in calls[-1]


INTEGRATION_AND_MODEL = bool(URL and MODEL and os.environ.get("SHAMAN_RUNPROOF_TEST_DSN"))


@pytest.mark.skipif(not INTEGRATION_AND_MODEL, reason="needs a real local model AND the integration environment")
async def test_full_run_with_real_model_as_planner(tmp_path, runner_image):
    """End to end: Docker sandbox + PostgreSQL + the REAL model choosing planner parameters after a FailureContract."""
    from conftest import make_workspace
    from shaman_runproof.config import build_engine, load_config
    cfg = load_config(make_workspace(tmp_path / "mws", runner_image, allowed=["count_records"], model={"url": URL, "name": MODEL}))
    engine, store, client = await build_engine(cfg, use_model=True)
    calls = []
    orig = client.chat

    async def spy(messages, **kw):
        out = await orig(messages, **kw)
        calls.append(out)
        return out
    client.chat = spy
    try:
        assert engine.planner.name == "llm"
        out = await engine.run_task("count_records", {"input": "records"})
    finally:
        await store.close()
        await client.aclose()
    assert len(calls) == out.steps_used >= 1, "the model must have been consulted once per step"
    assert out.state == "SUCCEEDED", out
    assert out.attempts[-1]["params"]["has_header"] is True
