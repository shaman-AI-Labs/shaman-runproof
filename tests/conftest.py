"""Fixtures. Integration tests need SHAMAN_RUNPROOF_TEST_DSN (a throwaway PostgreSQL 17) and a working Docker daemon;
without them they are SKIPPED (and reported as skipped, never as passed)."""
import os
import pathlib
import shutil
import subprocess
import uuid

import pytest

from shaman_runproof.config import build_engine, load_config
from shaman_runproof.demo import synthetic_csv

DSN = os.environ.get("SHAMAN_RUNPROOF_TEST_DSN")
SCRIPTS = pathlib.Path(__file__).resolve().parent / "scripts"
DOCKERFILE = pathlib.Path(__file__).resolve().parent.parent / "src" / "shaman_runproof" / "runner" / "Dockerfile"


def _docker_ok() -> bool:
    return bool(shutil.which("docker")) and subprocess.run(["docker", "info"], capture_output=True).returncode == 0


INTEGRATION = bool(DSN) and _docker_ok()
needs_integration = pytest.mark.skipif(not INTEGRATION, reason="needs SHAMAN_RUNPROOF_TEST_DSN and Docker")

TEST_TASKS = """
scripts_dir = "{scripts}"

[[task]]
id = "count_records"
version = "1"
description = "Count data records in an approved synthetic CSV file."
script = "count_records.py"
image = "lock"
verifier = "count_records"
acceptance = "fact:record_count:{{input}}"
[task.params.input]
kind = "input"
choices = ["records"]
default = "records"
[task.params.has_header]
kind = "bool"
planner = true
default = false
[task.inputs.records]
path = "records.csv"
has_header = true

[[task]]
id = "lying"
version = "1"
description = "Valid JSON with a false value."
script = "lying.py"
image = "lock"
verifier = "count_records"
acceptance = "fact:record_count:{{input}}"
[task.params.input]
kind = "input"
choices = ["records"]
default = "records"
[task.inputs.records]
path = "records.csv"
has_header = true

[[task]]
id = "sleeper"
version = "1"
description = "Never finishes."
script = "sleep.py"
image = "lock"
verifier = "count_records"
acceptance = "pass"
[task.budgets]
container_s = 2
task_s = 30
max_steps = 1
[task.params.input]
kind = "input"
choices = ["records"]
default = "records"
[task.inputs.records]
path = "records.csv"

[[task]]
id = "flood"
version = "1"
description = "Floods stdout."
script = "flood.py"
image = "lock"
verifier = "count_records"
acceptance = "pass"
[task.budgets]
stdout_max = 4096
max_steps = 1
[task.params.input]
kind = "input"
choices = ["records"]
default = "records"
[task.inputs.records]
path = "records.csv"

[[task]]
id = "missing_image"
version = "1"
description = "Pinned image that does not exist locally."
script = "count_records.py"
image = "sha256:{zeros}"
verifier = "count_records"
acceptance = "pass"
[task.budgets]
max_infra_retries = 1
max_steps = 1
[task.params.input]
kind = "input"
choices = ["records"]
default = "records"
[task.inputs.records]
path = "records.csv"
"""

CONFIG = """
[instance]
id = "{iid}"
scope = "{scope}"
allowed_tasks = {allowed}
[database]
dsn_env = "SHAMAN_RUNPROOF_TEST_DSN"
[tasks]
registry = "tasks.toml"
data_dir = "data"
image_lock = "runner-image.lock"
[runner]
work_dir = "{work}"
[budgets]
container_s = 30
task_s = 120
"""


@pytest.fixture(scope="session")
def runner_image():
    if not INTEGRATION:
        pytest.skip("needs SHAMAN_RUNPROOF_TEST_DSN and Docker")
    tag = "shaman-runproof-runner:test"
    subprocess.run(["docker", "build", "-q", "-t", tag, "-f", str(DOCKERFILE), str(DOCKERFILE.parent)], check=True,
                   stdout=subprocess.DEVNULL)
    return subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", tag], check=True, capture_output=True,
                          text=True).stdout.strip()


def make_workspace(root: pathlib.Path, image: str, allowed=None, scope=None, iid=None, dev=False, model=None) -> pathlib.Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "data").mkdir(exist_ok=True)
    (root / "data" / "records.csv").write_text(synthetic_csv())
    (root / "tasks.toml").write_text(TEST_TASKS.format(scripts=SCRIPTS, zeros="0" * 64))
    (root / "runner-image.lock").write_text(image + "\n")
    allowed = allowed or ["count_records", "lying", "sleeper", "flood", "missing_image"]
    iid = iid or f"t-{uuid.uuid4().hex[:10]}"
    scope = scope or f"test-{uuid.uuid4().hex[:8]}"          # isolated rules/reports per test
    cfg = root / "config.toml"
    text = CONFIG.format(iid=iid, scope=scope, allowed=str(allowed).replace("'", '"'), work=root / "work")
    if dev:
        text += "[dev]\ntrusted_actions = true\n"
    if model:
        text += (f'[model]\nenabled = true\nbase_url = "{model["url"]}"\nmodel = "{model["name"]}"\ntimeout_s = 300\n')
    cfg.write_text(text)
    return cfg


@pytest.fixture
def workspace(tmp_path, runner_image):
    return make_workspace(tmp_path / "ws", runner_image)


@pytest.fixture
async def env(workspace):
    cfg = load_config(workspace)
    engine, store, client = await build_engine(cfg)
    yield engine, store, cfg
    await store.close()
