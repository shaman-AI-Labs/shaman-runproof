# Shaman RunProof

**Verified task execution for AI agents.** Shaman RunProof is a Python library and a local MCP server that lets an
agent run *approved* tasks in a locked-down Docker sandbox, checks every result with an **independent verifier**,
stores **durable evidence** in PostgreSQL and remembers **recurring failures** as reviewable rules.

It runs entirely on your machine — your Docker, your PostgreSQL, optionally your own model. No cloud provider,
no telemetry, no public endpoint. The demo needs no LLM and no GPU.

> Status: release candidate `0.1.0rc1`. Licensed under the [Apache License 2.0](LICENSE).

## What it guarantees (and what it does not)

| Guarantee | How |
|---|---|
| The model never chooses *how* code runs | Image, script, budgets, verifier and inputs come from an operator registry; a model can only pick among approved parameter values. |
| A "VERIFIED" fact is never the program's own claim | The verifier recomputes the answer independently (demo: it counts the CSV records itself). Valid JSON with a wrong number ends as `ASSERTION_FAILED`. |
| Evidence is bound to what actually ran | Attempt id, verifier id/version, code hash, input hashes, image digest, output hash (full vs. received prefix), completeness, timing, assertion result. |
| No duplicate facts, no half-written PASS | Attempts are reserved with `UNIQUE (run, step, attempt)`; PASS + evidence + facts commit in one transaction; retries are idempotent. |
| Failures become knowledge, not loops | A structured `FailureContract` goes to the planner; identical actions are not repeated after a merit failure; recognised causes become **inactive** rule candidates (deduplicated, linked to evidence) that an operator may activate. |

It does **not** make Docker a security boundary against a determined attacker with kernel exploits, and it is not a
shared multi-tenant execution service. See [docs/trust-boundaries.md](docs/trust-boundaries.md).

## Quick start (about 5 minutes)

Requirements: Python 3.11+, Docker, PostgreSQL 17 (pgvector optional).

```bash
# 1. A throwaway local database (binds to 127.0.0.1 only; data in RAM)
docker run -d --name runproof-db -e POSTGRES_USER=runproof -e POSTGRES_PASSWORD=runproof -e POSTGRES_DB=runproof \
  -p 127.0.0.1:5433:5432 --tmpfs /var/lib/postgresql/data \
  pgvector/pgvector@sha256:5b07d56d9dff59b4dcfa6bb385f1870c9c4a2f30389bab4444e8d361e0739061

# 2. Install
python3 -m venv .venv && . .venv/bin/activate
pip install ".[mcp]"

# 3. Run the synthetic demo (builds the digest-pinned runner image, then runs one task)
export SHAMAN_RUNPROOF_DSN=postgresql://runproof:runproof@127.0.0.1:5433/runproof
shaman-runproof demo --dir ./runproof-demo
```

Expected output (abridged):

```
[demo] run 6f0c…: SUCCEEDED (OK) in 2 step(s)
[demo]   step 1 attempt 1: FAIL  ASSERTION_FAILED  expected=137 observed=138 cleanup_confirmed=True
[demo]   step 2 attempt 1: PASS  OK                expected=137 observed=137 cleanup_confirmed=True
```

Step 1 is deliberately naive: the planner starts with `has_header=false`, the script counts the header row and returns
perfectly valid JSON with the wrong number. The verifier rejects it, a `FailureContract` tells the planner why, an
inactive rule candidate is recorded, and step 2 succeeds. The full JSON report follows on stdout.

## Use it from an MCP client

```bash
shaman-runproof mcp --config ./runproof-demo/config.toml     # stdio; protocol on stdout, logs on stderr
```

Example client config: [examples/mcp-config.json](examples/mcp-config.json). The server is named `shaman-runproof`
and exposes exactly three tools:

* `list_tasks` — tasks this instance may run, with typed parameters
* `run_task(task_id, params)` — run an approved task (typed parameters only: no code, shell, paths, URLs or settings)
* `get_report(run_id)` — bounded report for a run of *this* instance and scope

MCP has no administrative capability: no rule activation, no migrations, no dev mode.

## CLI

```
shaman-runproof demo | init-demo DIR | build-runner | migrate | run TASK -p k=v | report RUN_ID
shaman-runproof reconcile                       # after a crash/restart: clean up abandoned attempts
shaman-runproof rules list|activate|reject|expire|history|similar|expire-due   # operator only
shaman-runproof dev-run FILE.py                 # TRUSTED dev mode, CLI only, disabled by default
shaman-runproof mcp --config config.toml
```

## Optional: your own model as planner

Point `[model]` in `config.toml` at a local OpenAI-compatible server (e.g. vLLM) and run `shaman-runproof run --model`.
The operator fixes `base_url`, `model`, `timeout_s` and the *name* of the environment variable holding the key.
Non-local endpoints are refused unless `allow_remote = true`; redirects and proxy variables are ignored. The model only
proposes values for planner parameters; anything outside the approved choices is rejected.

## Architecture

```
core/          contracts, task registry & policy, verifiers, planner(s), agent loop (engine)
runner/        trusted Docker runner (isolation, limits, ownership labels, confirmed cleanup, reconcile)
store/         PostgreSQL: migrations, short transactions, evidence, facts, execution log, guard rules
integrations/  OpenAI-compatible client (vLLM) and MCP server over stdio — both use the same contracts
cli.py         demo, run, report, operator commands
```

Documentation: [trust boundaries](docs/trust-boundaries.md) · [verifiers & VLM observations](docs/verifiers.md) ·
[security policy](SECURITY.md) · [GitHub settings to enable](docs/github-settings.md) · [release checklist](docs/release-checklist.md)

## Tests

```bash
pip install ".[test]"
pytest                                    # unit tests run anywhere
SHAMAN_RUNPROOF_TEST_DSN=postgresql://… pytest   # + integration tests (needs Docker and a throwaway PostgreSQL)
```

Integration tests are *skipped*, not passed, when PostgreSQL or Docker is missing.

## License

Shaman RunProof is licensed under the [Apache License, Version 2.0](LICENSE). Contributions are accepted under the same
license (Apache-2.0, section 5).
