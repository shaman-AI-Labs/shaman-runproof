"""MCP through a REAL MCP client over stdio, and the CLI demo from a clean directory."""
import json
import os
import subprocess
import sys
import uuid

import pytest

from conftest import DSN, make_workspace, needs_integration

pytestmark = needs_integration


def _payload(result):
    sc = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
    if isinstance(sc, dict):
        return sc.get("result", sc) if set(sc) == {"result"} else sc
    return json.loads(result.content[0].text)


async def test_mcp_real_client(tmp_path, runner_image):
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client
    from shaman_runproof.config import build_engine, load_config

    cfg_path = make_workspace(tmp_path / "mcp", runner_image, allowed=["count_records"], scope="mcp-scope")
    # a run that belongs to ANOTHER instance/scope — must not be visible through this MCP instance
    other = load_config(make_workspace(tmp_path / "other", runner_image, allowed=["count_records"], scope="other-scope"))
    eng2, st2, _ = await build_engine(other)
    foreign_run = (await eng2.run_task("count_records", {"input": "records"})).run_id
    await st2.close()

    params = StdioServerParameters(command=sys.executable, args=["-m", "shaman_runproof.integrations.mcp_server", "--config", str(cfg_path)],
                                   env={"SHAMAN_RUNPROOF_TEST_DSN": DSN, "PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/tmp")})
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            tools = sorted(t.name for t in (await s.list_tools()).tools)
            assert tools == ["get_report", "list_tasks", "run_task"]
            listing = _payload(await s.call_tool("list_tasks", {}))
            assert [t["task_id"] for t in listing["tasks"]] == ["count_records"]
            assert "has_header" not in listing["tasks"][0]["params"]           # planner-only params are not exposed
            res = _payload(await s.call_tool("run_task", {"task_id": "count_records", "params": {"input": "records"}}))
            assert res["ok"] is True and res["state"] == "SUCCEEDED"
            rep = _payload(await s.call_tool("get_report", {"run_id": res["run_id"]}))
            assert rep["state"] == "SUCCEEDED" and rep["facts"][0]["value"] == 137
            assert _payload(await s.call_tool("get_report", {"run_id": foreign_run}))["error"] == "NOT_FOUND"
            assert _payload(await s.call_tool("get_report", {"run_id": str(uuid.uuid4())}))["error"] == "NOT_FOUND"
            assert _payload(await s.call_tool("run_task", {"task_id": "sleeper", "params": {}}))["error"] == "TASK_NOT_ALLOWED"
            bad = _payload(await s.call_tool("run_task", {"task_id": "count_records", "params": {"input": "/etc/passwd"}}))
            assert bad["error"] == "INPUT_REJECTED"


def test_cli_demo_from_clean_directory(tmp_path, runner_image):
    env = {**os.environ, "SHAMAN_RUNPROOF_DSN": DSN}
    p = subprocess.run([sys.executable, "-m", "shaman_runproof.cli", "demo", "--dir", str(tmp_path / "fresh-demo")],
                       capture_output=True, text=True, env=env, timeout=300, cwd=tmp_path)
    assert p.returncode == 0, p.stderr[-2000:]
    rep = json.loads(p.stdout)
    assert rep["state"] == "SUCCEEDED" and [a["code"] for a in rep["attempts"]] == ["ASSERTION_FAILED", "OK"]
    assert "step 1 attempt 1: FAIL" in p.stderr and "step 2 attempt 1: PASS" in p.stderr
