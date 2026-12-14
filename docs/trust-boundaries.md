# Trust boundaries

```
 ┌──────────── operator (trusted) ────────────┐
 │ config.toml · tasks.toml · approved scripts │──► policy: image digest, script, budgets, verifier, inputs, scope
 │ rules activation · dev-run · migrations     │
 └─────────────────────────────────────────────┘
          ▲ CLI only
 ┌──────── MCP client / agent (untrusted) ─────┐      ┌──── model (untrusted) ────┐
 │ list_tasks · run_task(id, typed params)     │      │ proposes planner values   │
 │ get_report(run_id)                          │      │ among approved choices    │
 └─────────────────────────────────────────────┘      └───────────────────────────┘
          ▼                                                   ▼
 ┌──────────────────────── engine (trusted code) ───────────────────────────────┐
 │ validates params · enforces hard rules · refuses identical repeats ·         │
 │ reserves attempt (DB) · runs sandbox · verifier · commits evidence/facts     │
 └──────────────────────────────────────────────────────────────────────────────┘
          ▼                                              ▼
 ┌──── Docker sandbox (untrusted code) ────┐   ┌──── PostgreSQL (trusted store) ────┐
 │ approved script + copies of approved     │   │ runs, attempts, evidence, facts,    │
 │ regular files, read-only, no network     │   │ execution log, guard rules, history │
 └──────────────────────────────────────────┘   └─────────────────────────────────────┘
```

## What crosses each boundary

| From → to | Allowed | Never |
|---|---|---|
| MCP client → engine | task id, typed parameter values (int/bool/enum/approved input *name*) | code, shell commands, host paths, URLs, rules, runner settings, admin actions |
| model → engine | values for planner parameters, among approved choices | image, script, budgets, verifier, endpoint, permissions |
| engine → sandbox | approved script copy, copies of approved regular files (read-only), argv | Docker socket, secrets, env with credentials, NFS, the user's home, any repository, network |
| sandbox → engine | stdout (capped), stderr (capped), exit code | anything else; its JSON is a *claim*, never a fact |
| engine → reports | hashes, codes, verifier assertions, bounded facts | raw inputs, raw outputs, secrets, other instances' runs |

## Docker isolation limits

Docker namespaces + cgroups + dropped capabilities + `no-new-privileges` + an unprivileged user + no network make
accidental or opportunistic damage very unlikely. They do **not** protect against kernel or container-runtime exploits.
If you need to run hostile code, add a stronger runtime (gVisor `runsc`, Kata Containers) or a VM per attempt.

Conditions for local use:
* run the engine as a normal user who can reach the Docker daemon (membership in the `docker` group is
  root-equivalent on that host — use a dedicated machine or rootless Docker if that matters to you);
* keep the database bound to `127.0.0.1` or a private network;
* review every script and image you add to the registry: approving them is the trust decision.

## Distribution model

This repository is **code you run yourself**. It is not a hosted or shared execution service, and the MCP server is
meant for a local client on the same machine (stdio). Do not expose it over a network.
