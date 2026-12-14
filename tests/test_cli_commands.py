"""Every CLI command through the real entry point (separate process), as a user would run it."""
import json
import os
import subprocess
import sys
import uuid

import pytest

from conftest import DSN, make_workspace, needs_integration

pytestmark = needs_integration


def cli(*args, env_extra=None, check=True, timeout=300):
    env = {**os.environ, "SHAMAN_RUNPROOF_TEST_DSN": DSN, **(env_extra or {})}
    p = subprocess.run([sys.executable, "-m", "shaman_runproof.cli", *args], capture_output=True, text=True, env=env, timeout=timeout)
    if check:
        assert p.returncode == 0, f"{args}: rc={p.returncode}\n{p.stderr[-2000:]}"
    return p


def jcli(*args, **kw):
    return json.loads(cli(*args, **kw).stdout)


@pytest.fixture
def ws(tmp_path, runner_image):
    return make_workspace(tmp_path / "cli", runner_image, allowed=["count_records", "lying"])


def test_init_demo_and_build_runner(tmp_path, runner_image):
    out = cli("init-demo", str(tmp_path / "demo")).stdout.strip()
    assert out.endswith("config.toml")
    for f in ("config.toml", "tasks.toml", "data/records.csv"):
        assert (tmp_path / "demo" / f).is_file()
    iid = cli("build-runner", "--config", out).stdout.strip()
    assert iid.startswith("sha256:") and (tmp_path / "demo" / "runner-image.lock").read_text().strip() == iid
    inspected = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", iid], capture_output=True, text=True).stdout.strip()
    assert inspected == iid


def test_migrate_run_report_and_refusals(ws):
    assert cli("migrate", "--config", str(ws)).stdout.strip() == '"migrated"'
    r = jcli("run", "--config", str(ws), "count_records", "-p", "input=records")
    assert r["state"] == "SUCCEEDED" and [a["code"] for a in r["attempts"]] == ["ASSERTION_FAILED", "OK"]
    rep = jcli("report", "--config", str(ws), r["run_id"])
    assert rep["facts"][0]["value"] == 137 and rep["state"] == "SUCCEEDED"
    assert jcli("report", "--config", str(ws), str(uuid.uuid4()))["error"] == "NOT_FOUND"
    assert jcli("run", "--config", str(ws), "count_records", "-p", "input=/etc/passwd")["error"] == "INPUT_REJECTED"
    assert jcli("run", "--config", str(ws), "flood", "-p", "input=records")["error"] == "TASK_NOT_ALLOWED"


def test_rules_lifecycle_via_cli(ws):
    jcli("run", "--config", str(ws), "count_records", "-p", "input=records")
    rules = jcli("rules", "--config", str(ws), "list")
    cand = [r for r in rules if r["status"] == "CANDIDATE"]
    assert cand, rules
    rid = cand[0]["rule_id"]
    assert isinstance(jcli("rules", "--config", str(ws), "similar", str(rid)), list)
    hist = jcli("rules", "--config", str(ws), "activate", str(rid), "--hard", "--ttl-days", "1", "--actor", "cli-test")
    assert hist[-1]["new_status"] == "ACTIVE" and hist[-1]["actor"] == "cli-test"
    assert any(r["rule_id"] == rid and r["hard"] for r in jcli("rules", "--config", str(ws), "list"))
    hist = jcli("rules", "--config", str(ws), "expire", str(rid))
    assert [h["new_status"] for h in hist][-2:] == ["ACTIVE", "EXPIRED"]
    assert isinstance(jcli("rules", "--config", str(ws), "expire-due")["expired"], int)
    hist = jcli("rules", "--config", str(ws), "reject", str(rid))
    assert hist[-1]["new_status"] == "REJECTED"
    assert [h["new_status"] for h in jcli("rules", "--config", str(ws), "history", str(rid))][0] == "CANDIDATE"


def test_reconcile_via_cli(ws, runner_image):
    from shaman_runproof.config import load_config
    cfg = load_config(ws)
    import asyncio
    from shaman_runproof.store.pg import Store

    async def plant():
        s = await Store.connect(DSN)
        await s.migrate()
        run = await s.create_run(cfg.instance_id, cfg.scope, "count_records", "1", {})
        aid = await s.reserve_attempt(run, 1, 1, "crashed", 1, "k")
        await s.pool.execute("UPDATE rp_attempts SET state='RUNNING' WHERE attempt_id=$1::uuid", aid)
        await s.close()
        return aid
    aid = asyncio.run(plant())
    name = f"rp-{aid}"
    subprocess.run(["docker", "run", "-d", "--name", name, "--label", f"shaman-runproof.owner={cfg.instance_id}",
                    "--label", f"shaman-runproof.attempt={aid}", "--network", "none", "--entrypoint", "python3", runner_image,
                    "-c", "import time; time.sleep(300)"], check=True, capture_output=True)
    import time
    time.sleep(1.5)
    rep = jcli("reconcile", "--config", str(ws))
    assert rep["containers_removed"] == [{"container": name, "confirmed": True}] and aid in rep["attempts_abandoned"]
    assert subprocess.run(["docker", "inspect", name], capture_output=True).returncode != 0
    assert jcli("reconcile", "--config", str(ws))["containers_removed"] == []      # idempotent


def test_dev_run_disabled_by_default_and_isolated_when_enabled(tmp_path, runner_image):
    action = tmp_path / "action.py"
    action.write_text("import errno, json, socket, os\n"
                      "def probe(f):\n    try:\n        f(); return 'OK'\n    except OSError as e:\n        return errno.errorcode.get(e.errno, str(e.errno))\n"
                      "net = probe(lambda: socket.create_connection(('1.1.1.1', 53), timeout=2))\n"
                      "work = probe(lambda: open('/work/probe', 'w'))\n"
                      "root = probe(lambda: open('/probe', 'w'))\n"
                      "tmp = probe(lambda: open('/tmp/probe', 'w').write('x'))\n"
                      "print(json.dumps({'uid': os.getuid(), 'net': net, 'work': work, 'root': root, 'tmp': tmp}))\n")
    plain = make_workspace(tmp_path / "plain", runner_image)
    p = cli("dev-run", "--config", str(plain), str(action), check=False)
    assert p.returncode != 0 and "dev-run is disabled" in p.stderr
    dev = make_workspace(tmp_path / "dev", runner_image, dev=True)
    p = cli("dev-run", "--config", str(dev), str(action), check=False)                # config alone is not enough
    assert p.returncode != 0 and "dev-run is disabled" in p.stderr
    out = jcli("dev-run", "--config", str(dev), str(action), env_extra={"SHAMAN_RUNPROOF_DEV_MODE": "1"})
    assert out["trusted_dev_mode"] is True and out["verified"] is False and out["cleanup_confirmed"] is True
    assert out["exit_code"] == 0, out
    seen = json.loads(out["stdout_prefix"])
    assert seen["uid"] == 65534
    assert seen["net"] in ("ENETUNREACH", "EHOSTUNREACH"), seen        # --network none
    assert seen["work"] == "EROFS", seen                               # read-only bind mount
    assert seen["root"] in ("EROFS", "EACCES"), seen                   # read-only root fs (unprivileged user)
    assert seen["tmp"] == "OK", seen                                   # small tmpfs is the only writable place


def test_mcp_via_cli_entry_point(ws):
    import asyncio
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    async def go():
        p = StdioServerParameters(command=sys.executable, args=["-m", "shaman_runproof.cli", "mcp", "--config", str(ws)],
                                  env={"SHAMAN_RUNPROOF_TEST_DSN": DSN, "PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/tmp")})
        async with stdio_client(p) as (r, w):
            async with ClientSession(r, w) as s:
                init = await s.initialize()
                info = getattr(init, "server_info", None) or getattr(init, "serverInfo", None)
                return info.name, sorted(t.name for t in (await s.list_tools()).tools)
    name, tools = asyncio.run(go())
    assert name == "shaman-runproof" and tools == ["get_report", "list_tasks", "run_task"]
