"""shaman-runproof — command line. Operator commands (rules, reconcile, dev-run) are CLI-only; MCP never gets them."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import pathlib
import subprocess
import sys

from .config import build_engine, load_config


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False, default=str))


def _parse_params(items: list[str]) -> dict:
    out = {}
    for it in items or []:
        k, _, v = it.partition("=")
        if v in ("true", "false"):
            out[k] = v == "true"
        elif v.lstrip("-").isdigit():
            out[k] = int(v)
        else:
            out[k] = v
    return out


def build_runner(cfg) -> str:
    """Build the sandbox image from the packaged Dockerfile (base pinned by digest) and record its image ID."""
    dockerfile = pathlib.Path(__file__).resolve().parent / "runner" / "Dockerfile"
    tag = "shaman-runproof-runner:local"
    subprocess.run([cfg.docker_bin, "build", "--quiet", "--tag", tag, "--file", str(dockerfile), str(dockerfile.parent)],
                   check=True, stdout=subprocess.DEVNULL)
    iid = subprocess.run([cfg.docker_bin, "image", "inspect", "--format", "{{.Id}}", tag], check=True,
                         capture_output=True, text=True).stdout.strip()
    cfg.image_lock.write_text(iid + "\n", encoding="utf-8")
    return iid


async def _with_engine(cfg, fn, use_model=False):
    engine, store, client = await build_engine(cfg, use_model=use_model)
    try:
        return await fn(engine, store)
    finally:
        await store.close()
        if client:
            await client.aclose()


async def cmd_demo(args) -> int:
    from .demo import init_workspace
    d = pathlib.Path(args.dir).expanduser().resolve()
    cfg_path = init_workspace(d)
    cfg = load_config(cfg_path)
    print(f"[demo] workspace: {d}", file=sys.stderr)
    print(f"[demo] runner image: {build_runner(cfg)}", file=sys.stderr)

    async def go(engine, store):
        out = await engine.run_task("count_records", {"input": "records"})
        rep = await store.report(out.run_id, engine.instance_id, engine.scope)
        return out, rep
    out, rep = await _with_engine(cfg, go)
    print(f"[demo] run {out.run_id}: {out.state} ({out.code}) in {out.steps_used} step(s)", file=sys.stderr)
    for a in rep["attempts"]:
        e = a["evidence"] or {}
        asr = e.get("assertion") or {}
        print(f"[demo]   step {a['step']} attempt {a['attempt']}: {a['state']:<5} {a['code']:<17} "
              f"expected={asr.get('expected')} observed={asr.get('observed')} cleanup_confirmed={a['cleanup_confirmed']}",
              file=sys.stderr)
    _print(rep)
    return 0 if out.state == "SUCCEEDED" else 1


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(stream=sys.stderr, level=os.environ.get("SHAMAN_RUNPROOF_LOG", "WARNING"))
    ap = argparse.ArgumentParser(prog="shaman-runproof", description="Shaman RunProof — verified task execution for AI agents")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("demo", help="create a synthetic workspace, build the runner image and run the demo task")
    p.add_argument("--dir", default="./runproof-demo")
    for name, h in (("init-demo", "write a synthetic demo workspace"), ("build-runner", "build the digest-pinned runner image"),
                    ("migrate", "apply database migrations"), ("run", "run an approved task"), ("report", "print a run report"),
                    ("reconcile", "clean up abandoned attempts after a restart"), ("rules", "operator: guard rules"),
                    ("dev-run", "TRUSTED dev mode: run a Python file in the sandbox (CLI only, off by default)"),
                    ("mcp", "start the MCP server on stdio")):
        q = sub.add_parser(name, help=h)
        if name == "init-demo":
            q.add_argument("dir")
            continue
        q.add_argument("--config", required=True)
        if name == "run":
            q.add_argument("task_id")
            q.add_argument("-p", "--param", action="append", default=[], help="k=v (typed: ints, true/false, strings)")
            q.add_argument("--model", action="store_true", help="use the configured local model as planner")
        elif name == "report":
            q.add_argument("run_id")
        elif name == "rules":
            q.add_argument("action", choices=["list", "activate", "reject", "expire", "history", "similar", "expire-due"])
            q.add_argument("rule_id", nargs="?", type=int)
            q.add_argument("--hard", action="store_true", help="activate as a hard rule (enforced in code)")
            q.add_argument("--ttl-days", type=float, default=30.0)
            q.add_argument("--actor", default=os.environ.get("USER", "operator"))
        elif name == "dev-run":
            q.add_argument("file")
    args = ap.parse_args(argv)

    if args.cmd == "mcp":
        from .integrations.mcp_server import main as mcp_main
        mcp_main(["--config", args.config])
        return
    if args.cmd == "init-demo":
        from .demo import init_workspace
        print(init_workspace(pathlib.Path(args.dir).expanduser().resolve()))
        return
    if args.cmd == "demo":
        sys.exit(asyncio.run(cmd_demo(args)))

    cfg = load_config(args.config)
    if args.cmd == "build-runner":
        print(build_runner(cfg))
        return

    async def run():
        if args.cmd == "migrate":
            return await _with_engine(cfg, lambda e, s: asyncio.sleep(0, "migrated"))
        if args.cmd == "run":
            from .core.contracts import PolicyError
            async def go(e, s):
                try:
                    o = await e.run_task(args.task_id, _parse_params(args.param))
                except PolicyError as err:
                    return {"ok": False, "error": err.code.value, "message": str(err)}
                return {"run_id": o.run_id, "state": o.state, "result_code": o.code, "steps_used": o.steps_used, "attempts": o.attempts}
            return await _with_engine(cfg, go, use_model=args.model)
        if args.cmd == "report":
            async def rep(e, s):
                r = await s.report(args.run_id, e.instance_id, e.scope)
                return r if r else {"ok": False, "error": "NOT_FOUND", "message": "no such run in this instance/scope"}
            return await _with_engine(cfg, rep)
        if args.cmd == "reconcile":
            return await _with_engine(cfg, lambda e, s: e.reconcile())
        if args.cmd == "rules":
            async def go(e, s):
                a, rid = args.action, args.rule_id
                if a == "list":
                    return await s.list_rules(e.scope)
                if a == "expire-due":
                    return {"expired": await s.expire_due_rules()}
                if rid is None:
                    raise SystemExit("rule_id required")
                if a == "activate":
                    await s.set_rule_status(rid, "ACTIVE", args.actor, "activated by operator", hard=args.hard, ttl_days=args.ttl_days)
                elif a in ("reject", "expire"):
                    await s.set_rule_status(rid, "REJECTED" if a == "reject" else "EXPIRED", args.actor, f"{a} by operator")
                elif a == "similar":
                    return await s.similar_candidates(rid)
                return await s.rule_history(rid)
            return await _with_engine(cfg, go)
        if args.cmd == "dev-run":
            if not (cfg.dev_trusted_actions and os.environ.get("SHAMAN_RUNPROOF_DEV_MODE") == "1"):
                raise SystemExit("dev-run is disabled: needs [dev] trusted_actions = true AND SHAMAN_RUNPROOF_DEV_MODE=1")
            import uuid
            from .runner.docker import DockerRunner
            from .core.tasks import TaskRegistry
            reg = TaskRegistry.load(cfg.registry, cfg.data_dir, cfg.image_lock, cfg.budgets)
            image = next(iter(reg.tasks.values())).image
            r = DockerRunner(cfg.instance_id + "-dev", cfg.docker_bin, cfg.work_dir, 1)
            res = await r.run(attempt_id=str(uuid.uuid4()), image=image, script=pathlib.Path(args.file), inputs={}, args=[],
                              budgets=cfg.budgets)
            return {"trusted_dev_mode": True, "verified": False, "exit_code": res.exit_code, "timed_out": res.timed_out,
                    "output_limit": res.output_limit, "stdout_prefix": res.stdout[:2000].decode("utf-8", "replace"),
                    "cleanup_confirmed": res.cleanup_confirmed, "infra_error": res.infra_error}
    out = asyncio.run(run())
    if out is not None:
        _print(out)


if __name__ == "__main__":
    main()
