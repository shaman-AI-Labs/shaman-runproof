"""Synthetic demo workspace: operator config, task registry and a generated CSV. No real data, no LLM, no GPU."""
from __future__ import annotations

import pathlib
import random

CONFIG = """# Shaman RunProof — demo instance (synthetic). Everything that grants capability is set here by the operator.
[instance]
id = "demo-local"
scope = "demo"
allowed_tasks = ["count_records"]          # what MCP clients of THIS instance may run

[database]
dsn_env = "SHAMAN_RUNPROOF_DSN"            # e.g. postgresql://runproof:runproof@127.0.0.1:5433/runproof

[runner]
docker_bin = "docker"
active_containers = 1

[tasks]
registry = "tasks.toml"
data_dir = "data"
image_lock = "runner-image.lock"           # written by `shaman-runproof build-runner`

[budgets]                                  # pilot defaults
container_s = 30
model_s = 60
task_s = 180
max_steps = 3
cpus = 2.0
memory_mb = 1024

[model]                                    # optional; the demo does not use a model
enabled = false
base_url = "http://127.0.0.1:8000/v1"      # your local vLLM (OpenAI-compatible)
model = "your-model"
timeout_s = 60
api_key_env = "SHAMAN_RUNPROOF_MODEL_KEY"  # name of the env var, never the key itself

[dev]
trusted_actions = false                    # dev-run is CLI-only and also needs SHAMAN_RUNPROOF_DEV_MODE=1
"""

TASKS = """# Operator-approved task registry. Callers can only name a task and pass typed parameters.
[[task]]
id = "count_records"
version = "1"
description = "Count data records in an approved synthetic CSV file."
script = "count_records.py"                # from the package's approved scripts directory
image = "lock"                             # the digest-pinned image recorded in runner-image.lock
verifier = "count_records"                 # chosen by policy, never by the model
acceptance = "fact:record_count:{input}"   # separate acceptance criterion

[task.params.input]
kind = "input"
choices = ["records"]
default = "records"

[task.params.has_header]                   # chosen by the planner among approved values
kind = "bool"
planner = true
default = false

[task.inputs.records]
path = "records.csv"
format = "csv"
has_header = true
"""


def synthetic_csv(n: int = 137, seed: int = 7) -> str:
    rng = random.Random(seed)
    cats = ["alpha", "beta", "gamma", "delta"]
    lines = ["record_id,category,value"]
    for i in range(1, n + 1):
        lines.append(f"{i},{rng.choice(cats)},{rng.randint(10, 999)}")
    return "\n".join(lines) + "\n"


def init_workspace(d: pathlib.Path, overwrite: bool = False) -> pathlib.Path:
    d.mkdir(parents=True, exist_ok=True)
    (d / "data").mkdir(exist_ok=True)
    for name, text in (("config.toml", CONFIG), ("tasks.toml", TASKS), ("data/records.csv", synthetic_csv())):
        p = d / name
        if overwrite or not p.exists():
            p.write_text(text, encoding="utf-8")
    return d / "config.toml"
