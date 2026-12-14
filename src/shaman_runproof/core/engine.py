"""Agent loop: plan → enforce policy → reserve attempt → run in sandbox → verify → durable evidence → next step.

Policy is separate from the model: the registry fixes image/script/verifier/budgets; hard guard rules are enforced in
code; an identical action after a merit failure is refused; infrastructure errors use a bounded retry budget; a PASS
only finishes the run when the task's separate acceptance criterion holds.
"""
from __future__ import annotations

import asyncio
import dataclasses
import logging
import uuid
from typing import Any

from .contracts import (Action, AttemptState, Budgets, ErrorCode, Evidence, FailureContract, PolicyError, RunState,
                        TaskSpec, category)
from .planner import DeterministicPlanner, Planner
from .tasks import TaskRegistry, check_value, validate_params
from .verify import RunObservation, get_verifier

log = logging.getLogger("shaman_runproof.engine")


@dataclasses.dataclass
class RunOutcome:
    run_id: str
    state: str
    code: str
    steps_used: int
    attempts: list[dict[str, Any]]


def condition_matches(cond: dict, params: dict) -> bool:
    """Structured condition: {"params": {"name": value, ...}} — all listed params equal."""
    want = cond.get("params", {})
    return bool(want) and all(params.get(k) == v for k, v in want.items())


class Engine:
    def __init__(self, *, store, runner, registry: TaskRegistry, instance_id: str, scope: str,
                 allowed_tasks: set[str] | None = None, planner: Planner | None = None):
        self.store, self.runner, self.registry = store, runner, registry
        self.instance_id, self.scope = instance_id, scope
        self.allowed = set(allowed_tasks) if allowed_tasks is not None else None
        self.planner = planner or DeterministicPlanner()
        self.owner = f"{instance_id}:{uuid.uuid4().hex[:12]}"

    # ---------------------------------------------------------------- public
    def list_tasks(self) -> list[dict]:
        return self.registry.public_listing(self.allowed)

    async def run_task(self, task_id: str, params: dict[str, Any] | None = None) -> RunOutcome:
        spec = self.registry.get(task_id, self.allowed)                    # TASK_NOT_ALLOWED
        caller = validate_params(spec, params)                              # INPUT_REJECTED
        script, script_sha = self.registry.script(spec)
        inputs = {v: self.registry.input_file(spec, v) for k, v in caller.items() if spec.params[k].kind == "input"}
        verifier = get_verifier(spec.verifier)
        b = spec.budgets
        run_id = await self.store.create_run(self.instance_id, self.scope, spec.task_id, spec.version, caller)
        await self.store.log(run_id, None, "info", "run_started", {"task": spec.task_id, "planner": self.planner.name})
        loop = asyncio.get_running_loop()
        deadline = loop.time() + b.task_s
        history: list[FailureContract] = []
        forbidden: set[str] = set()
        tried: set[tuple] = set()
        attempts: list[dict] = []
        steps = 0
        final = ErrorCode.BUDGET_EXHAUSTED
        try:
            for step in range(1, b.max_steps + 1):
                if loop.time() >= deadline:
                    final = ErrorCode.BUDGET_EXHAUSTED
                    break
                rules = await self.store.active_rules(self.scope, spec.task_id)
                hints = [r["hint"] for r in rules if not r["hard"]][:5]        # advice only; never enforcement
                choice = await self._plan(spec, caller, history, hints, tried, b)
                full = {**caller, **choice}
                action = Action(spec.task_id, spec.version, script_sha, full, {n: h for n, (_, h) in inputs.items()})
                blocked = next((r for r in rules if r["hard"] and condition_matches(r["condition"], full)), None)
                steps = step
                if blocked:
                    final = ErrorCode.GUARD_RULE_BLOCKED
                    history.append(FailureContract("-", step, final.value, "policy", f"hard guard rule {blocked['rule_id']} blocks this action",
                                                   verifier.id, verifier.version, None, action.key, False,
                                                   {"rule_id": blocked["rule_id"], **blocked["condition"]}, hints))
                    tried.add(tuple(sorted(choice.items())))
                    await self.store.log(run_id, None, "warn", "guard_rule_blocked", {"rule_id": blocked["rule_id"]})
                    continue
                if action.key in forbidden:
                    final = ErrorCode.REPEAT_BLOCKED
                    await self.store.log(run_id, None, "warn", "repeat_blocked", {"action_key": action.key})
                    break
                tried.add(tuple(sorted(choice.items())))
                code, contract, att = await self._step(run_id, step, spec, action, script, inputs, verifier, b, deadline, hints)
                attempts.extend(att)
                if code is ErrorCode.OK:
                    if await self._accepted(run_id, spec, full):
                        await self.store.finish_run(run_id, RunState.SUCCEEDED.value, ErrorCode.OK.value, steps)
                        return RunOutcome(run_id, RunState.SUCCEEDED.value, ErrorCode.OK.value, steps, attempts)
                    final = ErrorCode.ACCEPTANCE_NOT_MET
                    continue
                final = code
                if contract:
                    history.append(contract)
                if category(code) == "merit":
                    forbidden.add(action.key)
                    continue
                break                                                      # infra retries exhausted / cancelled
            await self.store.finish_run(run_id, RunState.FAILED.value, final.value, steps)
            return RunOutcome(run_id, RunState.FAILED.value, final.value, steps, attempts)
        except asyncio.CancelledError:
            await asyncio.shield(self.store.finish_run(run_id, RunState.FAILED.value, ErrorCode.CANCELLED.value, steps))
            raise

    # ---------------------------------------------------------------- internals
    async def _plan(self, spec: TaskSpec, caller, history, hints, tried, b: Budgets) -> dict:
        try:
            choice = await asyncio.wait_for(self.planner.choose(spec, caller, history, hints, tried), b.model_s)
        except (asyncio.TimeoutError, Exception) as e:
            log.warning("planner %s failed (%s); using deterministic planner", self.planner.name, type(e).__name__)
            choice = await DeterministicPlanner().choose(spec, caller, history, hints, tried)
        out = {}
        for k, p in spec.params.items():                                  # engine re-validates the planner's output
            if p.planner_chosen:
                if k not in choice:
                    raise PolicyError(ErrorCode.INPUT_REJECTED, f"planner did not choose {k}")
                out[k] = check_value(spec, k, p, choice[k])
        return out

    def _args(self, spec: TaskSpec, params: dict) -> list[str]:
        """Translate validated params into argv for the approved script (no shell, no host paths)."""
        args = []
        for k in spec.argv:
            v, p = params[k], spec.params[k]
            if p.kind == "input":
                args.append(f"/work/in/{v}")
            elif p.kind == "bool":
                args.append("true" if v else "false")
            else:
                args.append(str(v))
        return args

    async def _step(self, run_id, step, spec, action: Action, script, inputs, verifier, b: Budgets, deadline, hints):
        loop = asyncio.get_running_loop()
        attempts = []
        attempt_no = 0
        while True:
            attempt_no += 1
            aid = await self.store.reserve_attempt(run_id, step, attempt_no, self.owner, b.lease_s, action.key)
            if aid is None:
                raise RuntimeError("attempt slot already reserved (duplicate executor?)")
            name = self.runner.container_name(aid)
            await self.store.mark_running(aid, self.owner, name, b.lease_s)
            budget = b.replace(container_s=max(1.0, min(b.container_s, deadline - loop.time())))
            hb = asyncio.create_task(self._heartbeat(aid, b.lease_s))
            try:
                res = await self.runner.run(attempt_id=aid, image=spec.image, script=script,
                                            inputs={n: p for n, (p, _) in inputs.items()}, args=self._args(spec, action.params),
                                            budgets=budget)
            except asyncio.CancelledError:
                await asyncio.shield(self.store.commit_fail(aid, self.owner, ErrorCode.CANCELLED.value, None,
                                                            {"reason": "cancelled"}, True))
                raise
            finally:
                hb.cancel()
            if res.infra_error:
                vr_code, summary, assertion, facts, cause = (ErrorCode.INFRA_START if not res.started else ErrorCode.INFRA_RUNTIME,
                                                             "infrastructure error", {}, [], None)
            else:
                obs = RunObservation(res.started, res.exit_code, res.timed_out, res.output_limit, res.stdout, res.stdout_complete)
                vr = verifier.verify(obs, inputs={n: p for n, (p, _) in inputs.items()},
                                     input_specs=spec.inputs, action_params=action.params)
                vr_code, summary, assertion, facts, cause = vr.code, vr.summary, vr.assertion, vr.facts, vr.cause
            ev = Evidence(evidence_id=str(uuid.uuid4()), attempt_id=aid, run_id=run_id, scope=self.scope,
                          verifier_id=verifier.id, verifier_version=verifier.version, code_sha256=res.code_sha256 or action.script_sha256,
                          input_sha256=res.input_sha256 or action.input_sha256, image_digest=res.image_id or spec.image,
                          output_sha256_full=res.stdout_sha256_full, output_sha256_prefix=res.stdout_sha256_prefix,
                          output_complete=res.stdout_complete, output_bytes_received=res.stdout_bytes_received,
                          exit_code=res.exit_code, timed_out=res.timed_out, started_at=res.started_at, finished_at=res.finished_at,
                          assertion=assertion, result_code=vr_code.value).as_dict()
            attempts.append({"attempt_id": aid, "step": step, "attempt": attempt_no, "code": vr_code.value,
                             "cleanup_confirmed": res.cleanup_confirmed, "params": action.params})
            if vr_code is ErrorCode.OK:
                await self.store.commit_pass(aid, self.owner, ev, facts, res.cleanup_confirmed)
                return vr_code, None, attempts
            diag = {"summary": summary, "stderr_tail_chars": len(res.stderr_tail), "infra_error": res.infra_error,
                    "output_bytes_received": res.stdout_bytes_received}
            await self.store.commit_fail(aid, self.owner, vr_code.value, ev, diag, res.cleanup_confirmed)
            contract = FailureContract(aid, step, vr_code.value, category(vr_code), summary, verifier.id, verifier.version,
                                       ev["evidence_id"], action.key if category(vr_code) == "merit" else None,
                                       category(vr_code) == "infra", cause, hints)
            if cause:   # only a recognised cause may become a (inactive) rule candidate, always linked to evidence
                cond = {"params": {cause["param"]: cause["bad_value"]}, "cause": cause["kind"]}
                rid, new = await self.store.add_rule_candidate(scope=self.scope, tool=spec.task_id, verifier_version=verifier.version,
                                                               error_code=vr_code.value, condition=cond,
                                                               hint=f"avoid {cause['param']}={str(cause['bad_value']).lower()}: {cause['kind'].replace('_', ' ')}",
                                                               evidence_id=ev["evidence_id"])
                await self.store.log(run_id, aid, "info", "rule_candidate", {"rule_id": rid, "new": new})
            if category(vr_code) == "infra" and attempt_no <= b.max_infra_retries and loop.time() < deadline:
                continue
            return vr_code, contract, attempts

    async def _heartbeat(self, aid: str, lease_s: float) -> None:
        try:
            while True:
                await asyncio.sleep(max(1.0, lease_s / 3))
                await self.store.heartbeat(aid, self.owner, lease_s)
        except asyncio.CancelledError:
            pass

    async def _accepted(self, run_id: str, spec: TaskSpec, params: dict) -> bool:
        """Separate acceptance criterion, e.g. "fact:record_count:{input}" = that verified fact exists for this run."""
        kind, _, arg = spec.acceptance.partition(":")
        if kind == "fact":
            key = arg.format(**params)
            n = await self.store.pool.fetchval("SELECT count(*) FROM rp_facts WHERE run_id=$1::uuid AND fact_key=$2 AND status='VERIFIED'",
                                               run_id, key)
            return n > 0
        if kind == "pass":
            return True
        return False

    # ---------------------------------------------------------------- recovery
    async def reconcile(self) -> dict:
        """After a restart: remove OUR containers whose attempts are finished or whose lease expired, mark expired
        attempts ABANDONED, close orphan runs. Containers of other owners and attempts with a valid lease are left alone."""
        removed, kept, abandoned = [], [], []
        for name, aid in await self.runner.list_owned():
            st = await self.store.attempt_status(aid)
            live = st is not None and st["state"] in ("RESERVED", "RUNNING") and not st["expired"] and st["instance_id"] == self.instance_id
            if live:
                kept.append(name)
                continue
            ok = await self.runner.cleanup(name)
            removed.append({"container": name, "confirmed": ok})
            if st is not None and st["state"] in ("RESERVED", "RUNNING"):
                if await self.store.mark_abandoned(aid, "container removed by reconcile"):
                    abandoned.append(aid)
        for a in await self.store.expired_live_attempts(self.instance_id):
            if await self.store.mark_abandoned(a["attempt_id"], "lease expired, no container"):
                abandoned.append(a["attempt_id"])
        for d in self.runner.stale_dirs():
            aid = d.name[3:]
            st = await self.store.attempt_status(aid)
            if st is None or st["state"] not in ("RESERVED", "RUNNING") or st["expired"]:
                import shutil
                shutil.rmtree(d, ignore_errors=True)
        orphan_runs = await self.store.fail_orphan_runs(self.instance_id)
        rep = {"containers_removed": removed, "containers_kept_active": kept, "attempts_abandoned": abandoned,
               "orphan_runs_closed": orphan_runs}
        await self.store.log(None, None, "info", "reconcile", rep)
        return rep
