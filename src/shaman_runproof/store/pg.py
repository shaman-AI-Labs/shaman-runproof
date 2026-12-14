"""PostgreSQL store (asyncpg). Transactions are short: no transaction is held open while a container runs.

Attempts are reserved before start with UNIQUE (run_id, step_no, attempt_no) and an owner + lease. PASS, its evidence
and its facts are written in ONE transaction; retries of that write are idempotent (no duplicate facts).
Guard-rule candidates are deduplicated by a stable key with UNIQUE + atomic ON CONFLICT.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import pathlib
import re
import uuid
from typing import Any

import asyncpg

MIGRATIONS = pathlib.Path(__file__).resolve().parent / "migrations"
LIVE = ("RESERVED", "RUNNING")


def _j(v: Any) -> str:
    return json.dumps(v, sort_keys=True, ensure_ascii=False)


def embed(text: str, dims: int = 64) -> list[float]:
    """Deterministic feature-hashing embedding (no model needed). Only used to *suggest* similar candidates."""
    v = [0.0] * dims
    for tok in re.findall(r"[a-z0-9_]+", text.lower()):
        h = int.from_bytes(hashlib.sha256(tok.encode()).digest()[:8], "big")
        v[h % dims] += 1.0 if (h >> 63) & 1 else -1.0
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


class Store:
    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool
        self.has_vector = False

    @classmethod
    async def connect(cls, dsn: str, min_size: int = 1, max_size: int = 10) -> "Store":
        async def init(conn):
            await conn.set_type_codec("jsonb", encoder=_j, decoder=json.loads, schema="pg_catalog")
        pool = await asyncpg.create_pool(dsn, min_size=min_size, max_size=max_size, init=init)
        return cls(pool)

    async def close(self) -> None:
        await self.pool.close()

    async def migrate(self) -> None:
        async with self.pool.acquire() as c:
            async with c.transaction():
                await c.execute("SELECT pg_advisory_xact_lock(7342001)")
                await c.execute((MIGRATIONS / "001_init.sql").read_text())
            avail = await c.fetchval("SELECT count(*) FROM pg_available_extensions WHERE name = 'vector'")
            if avail:
                try:
                    async with c.transaction():
                        await c.execute((MIGRATIONS / "002_vector_optional.sql").read_text())
                    self.has_vector = True
                except asyncpg.PostgresError:
                    self.has_vector = False
            else:
                self.has_vector = False

    # ---------------------------------------------------------------- runs
    async def create_run(self, instance_id: str, scope: str, task_id: str, task_version: str, params: dict) -> str:
        run_id = str(uuid.uuid4())
        await self.pool.execute("INSERT INTO rp_task_runs (run_id, instance_id, scope, task_id, task_version, params, state) "
                                "VALUES ($1,$2,$3,$4,$5,$6,'RUNNING')", uuid.UUID(run_id), instance_id, scope, task_id, task_version, params)
        return run_id

    async def finish_run(self, run_id: str, state: str, code: str, steps_used: int) -> None:
        await self.pool.execute("UPDATE rp_task_runs SET state=$2, result_code=$3, steps_used=$4, finished_at=now(), updated_at=now() "
                                "WHERE run_id=$1", uuid.UUID(run_id), state, code, steps_used)

    async def log(self, run_id: str | None, attempt_id: str | None, level: str, event: str, detail: dict | None = None) -> None:
        await self.pool.execute("INSERT INTO rp_execution_log (run_id, attempt_id, level, event, detail) VALUES ($1,$2,$3,$4,$5)",
                                uuid.UUID(run_id) if run_id else None, uuid.UUID(attempt_id) if attempt_id else None,
                                level, event, detail or {})

    # ---------------------------------------------------------------- attempts
    async def reserve_attempt(self, run_id: str, step_no: int, attempt_no: int, owner: str, lease_s: float,
                              action_key: str) -> str | None:
        """Reserve before start. Returns attempt_id, or None if (run, step, attempt) is already taken."""
        aid = uuid.uuid4()
        row = await self.pool.fetchrow(
            "INSERT INTO rp_attempts (attempt_id, run_id, step_no, attempt_no, owner, lease_until, state, action_key) "
            "VALUES ($1,$2,$3,$4,$5, now() + make_interval(secs => $6), 'RESERVED', $7) "
            "ON CONFLICT (run_id, step_no, attempt_no) DO NOTHING RETURNING attempt_id",
            aid, uuid.UUID(run_id), step_no, attempt_no, owner, float(lease_s), action_key)
        return str(row["attempt_id"]) if row else None

    async def mark_running(self, attempt_id: str, owner: str, container_name: str, lease_s: float) -> bool:
        r = await self.pool.execute("UPDATE rp_attempts SET state='RUNNING', container_name=$3, lease_until=now()+make_interval(secs=>$4), "
                                    "updated_at=now() WHERE attempt_id=$1 AND owner=$2 AND state='RESERVED'",
                                    uuid.UUID(attempt_id), owner, container_name, float(lease_s))
        return r.endswith(" 1")

    async def heartbeat(self, attempt_id: str, owner: str, lease_s: float) -> bool:
        r = await self.pool.execute("UPDATE rp_attempts SET lease_until=now()+make_interval(secs=>$3), updated_at=now() "
                                    "WHERE attempt_id=$1 AND owner=$2 AND state IN ('RESERVED','RUNNING')",
                                    uuid.UUID(attempt_id), owner, float(lease_s))
        return r.endswith(" 1")

    async def commit_pass(self, attempt_id: str, owner: str, evidence: dict, facts: list[dict], cleanup_confirmed: bool) -> bool:
        """PASS + evidence + facts in ONE transaction. Safe to retry: the second call changes nothing."""
        aid = uuid.UUID(attempt_id)
        async with self.pool.acquire() as c:
            async with c.transaction():
                st = await c.fetchrow("SELECT state, owner, run_id FROM rp_attempts WHERE attempt_id=$1 FOR UPDATE", aid)
                if st is None:
                    raise LookupError("unknown attempt")
                if st["state"] == "PASS":
                    return False                                  # idempotent retry
                if st["state"] != "RUNNING" or st["owner"] != owner:
                    raise RuntimeError(f"attempt is {st['state']} / owned by another executor")
                await c.execute("UPDATE rp_attempts SET state='PASS', error_code='OK', cleanup_confirmed=$2, updated_at=now() "
                                "WHERE attempt_id=$1", aid, cleanup_confirmed)
                await c.execute("INSERT INTO rp_evidence (evidence_id, attempt_id, run_id, scope, body) VALUES ($1,$2,$3,$4,$5) "
                                "ON CONFLICT (attempt_id) DO NOTHING", uuid.UUID(evidence["evidence_id"]), aid, st["run_id"],
                                evidence["scope"], evidence)
                for f in facts:
                    await c.execute("INSERT INTO rp_facts (run_id, attempt_id, evidence_id, scope, fact_key, fact, verifier_id, verifier_version) "
                                    "VALUES ($1,$2,$3,$4,$5,$6,$7,$8) ON CONFLICT (evidence_id, fact_key) DO NOTHING",
                                    st["run_id"], aid, uuid.UUID(evidence["evidence_id"]), evidence["scope"], f["fact_key"], f,
                                    evidence["verifier_id"], evidence["verifier_version"])
                await c.execute("INSERT INTO rp_execution_log (run_id, attempt_id, level, event, detail) VALUES ($1,$2,'info','attempt_pass',$3)",
                                st["run_id"], aid, {"facts": len(facts), "evidence_id": evidence["evidence_id"]})
        return True

    async def commit_fail(self, attempt_id: str, owner: str, code: str, evidence: dict | None, diagnostics: dict,
                          cleanup_confirmed: bool) -> bool:
        """FAIL with diagnostics; temporary results are discarded (only hashes are kept in the evidence)."""
        aid = uuid.UUID(attempt_id)
        async with self.pool.acquire() as c:
            async with c.transaction():
                st = await c.fetchrow("SELECT state, owner, run_id FROM rp_attempts WHERE attempt_id=$1 FOR UPDATE", aid)
                if st is None:
                    raise LookupError("unknown attempt")
                if st["state"] == "FAIL":
                    return False
                if st["state"] not in LIVE or st["owner"] != owner:
                    raise RuntimeError(f"attempt is {st['state']} / owned by another executor")
                diagnostics = {**diagnostics, "temporary_results": "discarded"}
                await c.execute("UPDATE rp_attempts SET state='FAIL', error_code=$2, diagnostics=$3, cleanup_confirmed=$4, updated_at=now() "
                                "WHERE attempt_id=$1", aid, code, diagnostics, cleanup_confirmed)
                if evidence:
                    await c.execute("INSERT INTO rp_evidence (evidence_id, attempt_id, run_id, scope, body) VALUES ($1,$2,$3,$4,$5) "
                                    "ON CONFLICT (attempt_id) DO NOTHING", uuid.UUID(evidence["evidence_id"]), aid, st["run_id"],
                                    evidence["scope"], evidence)
                await c.execute("INSERT INTO rp_execution_log (run_id, attempt_id, level, event, detail) VALUES ($1,$2,'warn','attempt_fail',$3)",
                                st["run_id"], aid, {"code": code})
        return True

    async def rollback_attempt(self, attempt_id: str, actor: str, reason: str) -> int:
        """ROLLBACK = actually undo a committed change: facts of a PASS attempt are retracted (kept for history)."""
        aid = uuid.UUID(attempt_id)
        async with self.pool.acquire() as c:
            async with c.transaction():
                st = await c.fetchrow("SELECT state, run_id FROM rp_attempts WHERE attempt_id=$1 FOR UPDATE", aid)
                if st is None or st["state"] != "PASS":
                    raise RuntimeError("only a PASS attempt with committed facts can be rolled back")
                n = await c.fetchval("WITH u AS (UPDATE rp_facts SET status='RETRACTED', retracted_at=now() "
                                     "WHERE attempt_id=$1 AND status='VERIFIED' RETURNING 1) SELECT count(*) FROM u", aid)
                await c.execute("UPDATE rp_attempts SET state='ROLLBACK', updated_at=now() WHERE attempt_id=$1", aid)
                await c.execute("INSERT INTO rp_execution_log (run_id, attempt_id, level, event, detail) VALUES ($1,$2,'warn','rollback',$3)",
                                st["run_id"], aid, {"actor": actor, "reason": reason, "facts_retracted": n})
        return n

    # ---------------------------------------------------------------- recovery
    async def attempt_status(self, attempt_id: str) -> dict | None:
        try:
            aid = uuid.UUID(attempt_id)
        except ValueError:
            return None
        r = await self.pool.fetchrow("SELECT a.state, a.owner, a.lease_until < now() AS expired, r.instance_id "
                                     "FROM rp_attempts a JOIN rp_task_runs r USING (run_id) WHERE attempt_id=$1", aid)
        return dict(r) if r else None

    async def expired_live_attempts(self, instance_id: str) -> list[dict]:
        rows = await self.pool.fetch("SELECT a.attempt_id::text, a.run_id::text, a.state, a.container_name FROM rp_attempts a "
                                     "JOIN rp_task_runs r USING (run_id) WHERE r.instance_id=$1 AND a.state IN ('RESERVED','RUNNING') "
                                     "AND a.lease_until < now()", instance_id)
        return [dict(r) for r in rows]

    async def mark_abandoned(self, attempt_id: str, note: str) -> bool:
        r = await self.pool.execute("UPDATE rp_attempts SET state='ABANDONED', error_code='CANCELLED', "
                                    "diagnostics=coalesce(diagnostics,'{}'::jsonb) || jsonb_build_object('reconciled', $2::text), updated_at=now() "
                                    "WHERE attempt_id=$1 AND state IN ('RESERVED','RUNNING') AND lease_until < now()", uuid.UUID(attempt_id), note)
        return r.endswith(" 1")

    async def fail_orphan_runs(self, instance_id: str) -> int:
        """Runs left RUNNING with no live attempt are closed as FAILED (state is derived from durable records only)."""
        r = await self.pool.execute(
            "UPDATE rp_task_runs r SET state='FAILED', result_code='CANCELLED', finished_at=now(), updated_at=now() "
            "WHERE r.instance_id=$1 AND r.state='RUNNING' AND r.updated_at < now() - interval '5 seconds' "
            "AND NOT EXISTS (SELECT 1 FROM rp_attempts a WHERE a.run_id=r.run_id AND a.state IN ('RESERVED','RUNNING') AND a.lease_until >= now())",
            instance_id)
        return int(r.split()[-1])

    # ---------------------------------------------------------------- guard rules
    @staticmethod
    def dedup_key(scope: str, tool: str, verifier_version: str, error_code: str, condition: dict) -> str:
        return hashlib.sha256(_j({"scope": scope, "tool": tool, "verifier_version": verifier_version,
                                  "error_code": error_code, "condition": condition}).encode()).hexdigest()

    async def add_rule_candidate(self, *, scope: str, tool: str, verifier_version: str, error_code: str, condition: dict,
                                 hint: str, evidence_id: str) -> tuple[int, bool]:
        """Atomic insert-or-count. Returns (rule_id, inserted). New candidates are inactive (CANDIDATE)."""
        key = self.dedup_key(scope, tool, verifier_version, error_code, condition)
        emb = embed(f"{tool} {error_code} {_j(condition)} {hint}")
        async with self.pool.acquire() as c:
            async with c.transaction():
                row = await c.fetchrow(
                    "INSERT INTO rp_guard_rules (dedup_key, scope, tool, verifier_version, error_code, condition, hint, evidence_id, embedding) "
                    "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9) "
                    "ON CONFLICT (dedup_key) DO UPDATE SET seen_count = rp_guard_rules.seen_count + 1, updated_at = now() "
                    "RETURNING rule_id, (xmax = 0) AS inserted",
                    key, scope, tool, verifier_version, error_code, condition, hint, uuid.UUID(evidence_id), emb)
                if row["inserted"]:
                    await c.execute("INSERT INTO rp_guard_rule_history (rule_id, old_status, new_status, actor, note) "
                                    "VALUES ($1, NULL, 'CANDIDATE', 'engine', 'created from failure evidence')", row["rule_id"])
                    if self.has_vector:
                        await c.execute("INSERT INTO rp_guard_rule_vectors (rule_id, embedding) VALUES ($1, $2::real[]::vector) "
                                        "ON CONFLICT DO NOTHING", row["rule_id"], emb)
        return int(row["rule_id"]), bool(row["inserted"])

    async def similar_candidates(self, rule_id: int, limit: int = 5) -> list[dict]:
        if self.has_vector:
            rows = await self.pool.fetch(
                "SELECT g.rule_id, g.hint, g.status, 1 - (v.embedding <=> me.embedding) AS similarity "
                "FROM rp_guard_rule_vectors me JOIN rp_guard_rule_vectors v ON v.rule_id <> me.rule_id "
                "JOIN rp_guard_rules g ON g.rule_id = v.rule_id JOIN rp_guard_rules mine ON mine.rule_id = me.rule_id "
                "WHERE me.rule_id = $1 AND g.scope = mine.scope "          # never suggest rules from other scopes/instances
                "ORDER BY v.embedding <=> me.embedding LIMIT $2",
                rule_id, limit)
            return [dict(r) for r in rows]
        me = await self.pool.fetchrow("SELECT scope, embedding FROM rp_guard_rules WHERE rule_id=$1", rule_id)
        if not me:
            return []
        rows = await self.pool.fetch("SELECT rule_id, hint, status, embedding FROM rp_guard_rules WHERE scope=$1 AND rule_id<>$2",
                                     me["scope"], rule_id)
        def cos(a, b):
            return sum(x * y for x, y in zip(a, b))
        scored = sorted(({"rule_id": r["rule_id"], "hint": r["hint"], "status": r["status"],
                          "similarity": cos(me["embedding"], r["embedding"])} for r in rows), key=lambda x: -x["similarity"])
        return scored[:limit]

    async def set_rule_status(self, rule_id: int, status: str, actor: str, note: str = "", hard: bool | None = None,
                              ttl_days: float | None = None) -> None:
        """Operator action (activate / reject / expire). History is always preserved."""
        if status not in ("ACTIVE", "REJECTED", "EXPIRED", "CANDIDATE"):
            raise ValueError("bad status")
        async with self.pool.acquire() as c:
            async with c.transaction():
                old = await c.fetchrow("SELECT status FROM rp_guard_rules WHERE rule_id=$1 FOR UPDATE", rule_id)
                if old is None:
                    raise LookupError("unknown rule")
                exp = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=ttl_days)) if (status == "ACTIVE" and ttl_days) else None
                await c.execute("UPDATE rp_guard_rules SET status=$2, hard=coalesce($3, hard), expires_at=$4, updated_at=now() WHERE rule_id=$1",
                                rule_id, status, hard, exp)
                await c.execute("INSERT INTO rp_guard_rule_history (rule_id, old_status, new_status, actor, note) VALUES ($1,$2,$3,$4,$5)",
                                rule_id, old["status"], status, actor, note)

    async def expire_due_rules(self) -> int:
        async with self.pool.acquire() as c:
            async with c.transaction():
                rows = await c.fetch("UPDATE rp_guard_rules SET status='EXPIRED', updated_at=now() "
                                     "WHERE status='ACTIVE' AND expires_at IS NOT NULL AND expires_at <= now() RETURNING rule_id")
                for r in rows:
                    await c.execute("INSERT INTO rp_guard_rule_history (rule_id, old_status, new_status, actor, note) "
                                    "VALUES ($1,'ACTIVE','EXPIRED','engine','ttl elapsed')", r["rule_id"])
        return len(rows)

    async def active_rules(self, scope: str, tool: str) -> list[dict]:
        rows = await self.pool.fetch("SELECT rule_id, error_code, condition, hint, hard, seen_count FROM rp_guard_rules "
                                     "WHERE scope=$1 AND tool=$2 AND status='ACTIVE' AND (expires_at IS NULL OR expires_at > now()) "
                                     "ORDER BY seen_count DESC, rule_id", scope, tool)
        return [dict(r) for r in rows]

    async def list_rules(self, scope: str | None = None) -> list[dict]:
        rows = await self.pool.fetch("SELECT rule_id, scope, tool, error_code, condition, hint, status, hard, seen_count, "
                                     "evidence_id::text, expires_at FROM rp_guard_rules WHERE ($1::text IS NULL OR scope=$1) ORDER BY rule_id", scope)
        return [dict(r) for r in rows]

    async def rule_history(self, rule_id: int) -> list[dict]:
        rows = await self.pool.fetch("SELECT changed_at, old_status, new_status, actor, note FROM rp_guard_rule_history "
                                     "WHERE rule_id=$1 ORDER BY id", rule_id)
        return [dict(r) for r in rows]

    # ---------------------------------------------------------------- reports
    async def report(self, run_id: str, instance_id: str, scope: str) -> dict | None:
        """Bounded report: only runs of this instance and scope; hashes instead of raw inputs/outputs."""
        try:
            rid = uuid.UUID(str(run_id))
        except ValueError:
            return None
        run = await self.pool.fetchrow("SELECT run_id::text, task_id, task_version, state, result_code, steps_used, created_at, finished_at "
                                       "FROM rp_task_runs WHERE run_id=$1 AND instance_id=$2 AND scope=$3", rid, instance_id, scope)
        if not run:
            return None
        atts = await self.pool.fetch("SELECT a.attempt_id::text, a.step_no, a.attempt_no, a.state, a.error_code, a.cleanup_confirmed, "
                                     "e.evidence_id::text, e.body FROM rp_attempts a LEFT JOIN rp_evidence e USING (attempt_id) "
                                     "WHERE a.run_id=$1 ORDER BY a.step_no, a.attempt_no LIMIT 20", rid)
        facts = await self.pool.fetch("SELECT fact_key, fact, status, verifier_id, verifier_version, evidence_id::text FROM rp_facts "
                                      "WHERE run_id=$1 ORDER BY fact_id LIMIT 20", rid)
        out_atts = []
        for a in atts:
            b = a["body"] or {}
            out_atts.append({"step": a["step_no"], "attempt": a["attempt_no"], "state": a["state"], "code": a["error_code"],
                             "cleanup_confirmed": a["cleanup_confirmed"], "evidence_id": a["evidence_id"],
                             "evidence": {k: b.get(k) for k in ("verifier_id", "verifier_version", "code_sha256", "input_sha256",
                                                                 "image_digest", "output_sha256_full", "output_sha256_prefix",
                                                                 "output_complete", "exit_code", "timed_out", "assertion",
                                                                 "started_at", "finished_at")} if b else None})
        def iso(v):
            return v.isoformat() if v else None
        return {"run_id": run["run_id"], "task_id": run["task_id"], "task_version": run["task_version"], "state": run["state"],
                "result_code": run["result_code"], "steps_used": run["steps_used"], "created_at": iso(run["created_at"]),
                "finished_at": iso(run["finished_at"]), "attempts": out_atts,
                "facts": [{"fact_key": f["fact_key"], "statement": f["fact"].get("statement"), "value": f["fact"].get("value"),
                           "status": f["status"], "verified_by": f"{f['verifier_id']}@{f['verifier_version']}",
                           "evidence_id": f["evidence_id"]} for f in facts]}
