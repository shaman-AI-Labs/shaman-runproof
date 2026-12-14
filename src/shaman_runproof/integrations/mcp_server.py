"""Local MCP server over stdio — name "shaman-runproof".

Exposes exactly three tools: list_tasks, run_task, get_report. Protocol messages go to stdout; process logs go to
stderr. There is no HTTP endpoint. Tools accept a task identifier and typed parameters only — never code, shell
commands, host paths, URLs, rules or runner settings — and only within the instance/scope chosen at configuration.
The server has no administrative capability (no rule activation, no migrations, no dev mode).

Run:  shaman-runproof mcp --config /path/to/config.toml
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from typing import Any

try:                                   # mcp >= 2
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:                    # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server

from ..config import build_engine, load_config
from ..core.contracts import PolicyError

log = logging.getLogger("shaman_runproof.mcp")
SERVER_NAME = "shaman-runproof"


def create_server(engine) -> Any:
    server = _Server(SERVER_NAME)

    @server.tool(description="List the tasks this Shaman RunProof instance may run, with their typed parameters.")
    async def list_tasks() -> dict:
        return {"instance_scope": engine.scope, "tasks": engine.list_tasks()}

    @server.tool(description="Run an approved task by id with typed parameters (no code, paths, URLs or settings). "
                             "Returns the run id, final state and result code.")
    async def run_task(task_id: str, params: dict[str, int | bool | str] | None = None) -> dict:
        try:
            out = await engine.run_task(task_id, params or {})
        except PolicyError as e:
            return {"ok": False, "error": e.code.value, "message": str(e)}
        return {"ok": out.state == "SUCCEEDED", "run_id": out.run_id, "state": out.state, "result_code": out.code,
                "steps_used": out.steps_used,
                "attempts": [{"step": a["step"], "attempt": a["attempt"], "code": a["code"]} for a in out.attempts]}

    @server.tool(description="Get a bounded evidence report for a run that belongs to this instance and scope.")
    async def get_report(run_id: str) -> dict:
        rep = await engine.store.report(run_id, engine.instance_id, engine.scope)
        return rep if rep else {"ok": False, "error": "NOT_FOUND", "message": "no such run in this instance/scope"}

    return server


async def amain(config_path: str) -> None:
    cfg = load_config(config_path)
    engine, store, client = await build_engine(cfg, use_model=False)
    try:
        server = create_server(engine)
        await server.run_stdio_async()
    finally:
        await store.close()
        if client:
            await client.aclose()


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(prog="shaman-runproof mcp")
    ap.add_argument("--config", required=True)
    a = ap.parse_args(argv)
    asyncio.run(amain(a.config))


if __name__ == "__main__":
    main()
