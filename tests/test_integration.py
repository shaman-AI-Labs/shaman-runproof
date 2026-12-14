"""Integration tests: real PostgreSQL 17 + real Docker sandbox. Skipped (not passed) without them."""
import asyncio
import os
import subprocess
import time
import uuid

import pytest

from shaman_runproof.core.contracts import ErrorCode, PolicyError
from conftest import needs_integration

pytestmark = needs_integration


def owned_containers(instance_id: str) -> list[str]:
    out = subprocess.run(["docker", "ps", "-a", "--filter", f"label=shaman-runproof.owner={instance_id}", "--format", "{{.Names}}"],
                         capture_output=True, text=True, check=True).stdout
    return [l for l in out.splitlines() if l]


async def test_pass_after_valid_json_false_value(env):
    engine, store, cfg = env
    out = await engine.run_task("count_records", {"input": "records"})
    assert out.state == "SUCCEEDED" and out.code == "OK" and out.steps_used == 2
    codes = [a["code"] for a in out.attempts]
    assert codes == ["ASSERTION_FAILED", "OK"]                   # step 1: valid JSON, wrong count; step 2: PASS
    assert out.attempts[0]["params"]["has_header"] is False and out.attempts[1]["params"]["has_header"] is True
    assert all(a["cleanup_confirmed"] for a in out.attempts)
    rep = await store.report(out.run_id, engine.instance_id, engine.scope)
    assert [f["value"] for f in rep["facts"]] == [137] and rep["facts"][0]["status"] == "VERIFIED"
    ev = rep["attempts"][1]["evidence"]
    for k in ("verifier_id", "verifier_version", "code_sha256", "input_sha256", "image_digest", "output_sha256_full",
              "output_sha256_prefix", "assertion"):
        assert ev[k], k
    assert ev["output_complete"] is True and ev["output_sha256_full"] == ev["output_sha256_prefix"]
    assert rep["attempts"][0]["evidence"]["assertion"] == {"name": "record_count_equals_independent_count", "expected": 137,
                                                           "observed": 138, "input_hash_matches": True, "passed": False}
    rules = await store.list_rules(engine.scope)
    assert any(r["status"] == "CANDIDATE" and r["condition"]["params"] == {"has_header": False} for r in rules)
    assert owned_containers(engine.instance_id) == []


async def test_false_value_never_verified_and_no_identical_repeat(env):
    engine, store, cfg = env
    out = await engine.run_task("lying", {"input": "records"})
    assert out.state == "FAILED" and out.code == "REPEAT_BLOCKED"
    assert [a["code"] for a in out.attempts] == ["ASSERTION_FAILED"]          # identical action not re-run
    rep = await store.report(out.run_id, engine.instance_id, engine.scope)
    assert rep["facts"] == []


async def test_timeout_and_cleanup(env):
    engine, store, cfg = env
    t0 = time.monotonic()
    out = await engine.run_task("sleeper", {"input": "records"})
    assert out.code == "TIMEOUT" and out.state == "FAILED"
    assert time.monotonic() - t0 < 20
    assert out.attempts[0]["cleanup_confirmed"] is True
    assert owned_containers(engine.instance_id) == []


async def test_output_limit_prefix_vs_full_hash(env):
    engine, store, cfg = env
    out = await engine.run_task("flood", {"input": "records"})
    assert out.code == "OUTPUT_LIMIT"
    ev = (await store.report(out.run_id, engine.instance_id, engine.scope))["attempts"][0]["evidence"]
    assert ev["output_complete"] is False and ev["output_sha256_full"] is None and len(ev["output_sha256_prefix"]) == 64
    assert owned_containers(engine.instance_id) == []


async def test_infra_retry_budget(env):
    engine, store, cfg = env
    out = await engine.run_task("missing_image", {"input": "records"})
    assert out.code == "INFRA_START" and [a["attempt"] for a in out.attempts] == [1, 2]   # 1 retry, then stop


async def test_refusals(env):
    engine, store, cfg = env
    for task, params, code in [("rm -rf /", {}, ErrorCode.TASK_NOT_ALLOWED), ("count_records", {"input": "/etc/passwd"}, ErrorCode.INPUT_REJECTED),
                               ("count_records", {"input": "records", "has_header": True}, ErrorCode.INPUT_REJECTED),
                               ("count_records", {"input": "records", "docker_socket": "/var/run/docker.sock"}, ErrorCode.INPUT_REJECTED)]:
        with pytest.raises(PolicyError) as e:
            await engine.run_task(task, params)
        assert e.value.code is code


async def test_symlinked_input_rejected(env):
    engine, store, cfg = env
    data = cfg.data_dir / "records.csv"
    os.remove(data)
    os.symlink("/etc/hostname", data)
    with pytest.raises(PolicyError) as e:
        await engine.run_task("count_records", {"input": "records"})
    assert e.value.code is ErrorCode.INPUT_REJECTED


async def test_double_attempt_reservation_and_idempotent_pass(env):
    engine, store, cfg = env
    run_id = await store.create_run(engine.instance_id, engine.scope, "count_records", "1", {})
    a1 = await store.reserve_attempt(run_id, 1, 1, engine.owner, 60, "k")
    a2 = await store.reserve_attempt(run_id, 1, 1, "someone-else", 60, "k")
    assert a1 and a2 is None
    await store.mark_running(a1, engine.owner, "c", 60)
    ev = {"evidence_id": str(uuid.uuid4()), "scope": engine.scope, "verifier_id": "count_records", "verifier_version": "1.0"}
    facts = [{"fact_key": "record_count:x", "value": 1}]
    assert await store.commit_pass(a1, engine.owner, ev, facts, True) is True
    assert await store.commit_pass(a1, engine.owner, ev, facts, True) is False          # retry changes nothing
    n = await store.pool.fetchval("SELECT count(*) FROM rp_facts WHERE attempt_id=$1::uuid", a1)
    assert n == 1


async def test_parallel_rule_dedup(env):
    engine, store, cfg = env
    run_id = await store.create_run(engine.instance_id, engine.scope, "count_records", "1", {})
    aid = await store.reserve_attempt(run_id, 1, 1, engine.owner, 60, "k")
    await store.mark_running(aid, engine.owner, "c", 60)
    ev = str(uuid.uuid4())
    await store.commit_fail(aid, engine.owner, "ASSERTION_FAILED", {"evidence_id": ev, "scope": engine.scope}, {}, True)
    cond = {"params": {"has_header": False}, "cause": f"dedup-{uuid.uuid4().hex}"}
    res = await asyncio.gather(*[store.add_rule_candidate(scope=engine.scope, tool="count_records", verifier_version="1.0",
                                                          error_code="ASSERTION_FAILED", condition=cond, hint="h", evidence_id=ev)
                                 for _ in range(25)])
    assert len({rid for rid, _ in res}) == 1 and sum(1 for _, new in res if new) == 1
    row = await store.pool.fetchrow("SELECT seen_count, status FROM rp_guard_rules WHERE rule_id=$1", res[0][0])
    assert row["seen_count"] == 25 and row["status"] == "CANDIDATE"


async def test_hard_rule_enforced_in_code_and_rule_lifecycle(env):
    engine, store, cfg = env
    await engine.run_task("count_records", {"input": "records"})                      # creates the candidate
    rule = next(r for r in await store.list_rules(engine.scope) if r["condition"]["params"] == {"has_header": False})
    await store.set_rule_status(rule["rule_id"], "ACTIVE", "test-operator", "activate", hard=True, ttl_days=30)
    out = await engine.run_task("count_records", {"input": "records"})
    assert out.state == "SUCCEEDED" and [a["code"] for a in out.attempts] == ["OK"]    # blocked choice never executed
    assert out.steps_used == 2                                                         # step 1 = refused by the hard rule
    sim = await store.similar_candidates(rule["rule_id"])
    assert isinstance(sim, list)
    await store.pool.execute("UPDATE rp_guard_rules SET expires_at = now() - interval '1 second' WHERE rule_id=$1", rule["rule_id"])
    assert await store.expire_due_rules() >= 1
    hist = [h["new_status"] for h in await store.rule_history(rule["rule_id"])]
    assert hist[:1] == ["CANDIDATE"] and hist[-2:] == ["ACTIVE", "EXPIRED"]


async def test_rollback_retracts_committed_fact(env):
    engine, store, cfg = env
    out = await engine.run_task("count_records", {"input": "records"})
    pass_attempt = out.attempts[-1]["attempt_id"]
    assert await store.rollback_attempt(pass_attempt, "test", "acceptance withdrawn") == 1
    rep = await store.report(out.run_id, engine.instance_id, engine.scope)
    assert rep["facts"][0]["status"] == "RETRACTED" and rep["attempts"][-1]["state"] == "ROLLBACK"


async def test_restart_reconcile_only_touches_abandoned(env, runner_image):
    engine, store, cfg = env
    run_id = await store.create_run(engine.instance_id, engine.scope, "count_records", "1", {})
    dead = await store.reserve_attempt(run_id, 1, 1, "crashed-executor", 1, "k")
    await store.pool.execute("UPDATE rp_attempts SET state='RUNNING' WHERE attempt_id=$1::uuid", dead)
    alive = await store.reserve_attempt(run_id, 2, 1, "other-live-executor", 600, "k")
    await store.pool.execute("UPDATE rp_attempts SET state='RUNNING' WHERE attempt_id=$1::uuid", alive)
    names = {}
    for key, owner, aid in (("dead", engine.instance_id, dead), ("alive", engine.instance_id, alive),
                            ("foreign", "somebody-else", str(uuid.uuid4()))):
        names[key] = f"rp-test-{uuid.uuid4().hex[:8]}"
        subprocess.run(["docker", "run", "-d", "--name", names[key], "--label", f"shaman-runproof.owner={owner}",
                        "--label", f"shaman-runproof.attempt={aid}", "--network", "none", "--entrypoint", "python3",
                        runner_image, "-c", "import time; time.sleep(300)"], check=True, capture_output=True)
    try:
        await asyncio.sleep(1.5)                                                     # dead lease expires
        rep = await engine.reconcile()
        assert [r["container"] for r in rep["containers_removed"]] == [names["dead"]]
        assert rep["containers_removed"][0]["confirmed"] is True
        assert names["alive"] in rep["containers_kept_active"] and dead in rep["attempts_abandoned"]
        st = await store.attempt_status(dead)
        assert st["state"] == "ABANDONED"
        for k in ("alive", "foreign"):
            assert subprocess.run(["docker", "inspect", names[k]], capture_output=True).returncode == 0
    finally:
        subprocess.run(["docker", "rm", "-f", names["alive"], names["foreign"]], capture_output=True)


async def test_similar_candidates_both_backends(env):
    """Embedding search ranks a near-duplicate rule above an unrelated one — via pgvector when the server has it,
    otherwise via the in-Python cosine fallback. SHAMAN_RUNPROOF_EXPECT_VECTOR=1/0 pins which backend must be active."""
    engine, store, cfg = env
    expect = os.environ.get("SHAMAN_RUNPROOF_EXPECT_VECTOR")
    if expect is not None:
        assert store.has_vector is (expect == "1"), f"has_vector={store.has_vector}, expected {expect}"
    run_id = await store.create_run(engine.instance_id, engine.scope, "count_records", "1", {})
    aid = await store.reserve_attempt(run_id, 1, 1, engine.owner, 60, "k")
    await store.mark_running(aid, engine.owner, "c", 60)
    ev = str(uuid.uuid4())
    await store.commit_fail(aid, engine.owner, "ASSERTION_FAILED", {"evidence_id": ev, "scope": engine.scope}, {}, True)
    mk = lambda cond, hint: store.add_rule_candidate(scope=engine.scope, tool="count_records", verifier_version="1.0",
                                                     error_code="ASSERTION_FAILED", condition=cond, hint=hint, evidence_id=ev)
    base, _ = await mk({"params": {"has_header": False}, "cause": "header_counted_as_record"}, "avoid has_header=false: header counted as record")
    near, _ = await mk({"params": {"has_header": False}, "cause": "header_counted_as_record_v2"}, "avoid has_header=false: header row counted as a record")
    far, _ = await mk({"params": {"delimiter": "tab"}, "cause": "delimiter_mismatch"}, "use tab delimiter for tsv inputs")
    sim = await store.similar_candidates(base, limit=5)
    ids = [s["rule_id"] for s in sim]
    assert near in ids and far in ids and ids.index(near) < ids.index(far), sim
    assert sim[0]["similarity"] > sim[-1]["similarity"]
