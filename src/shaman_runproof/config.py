"""Operator configuration (TOML) and engine assembly. Everything that grants capability lives here, not in requests."""
from __future__ import annotations

import dataclasses
import os
import pathlib
import tempfile
import tomllib
from typing import Any

from .core.contracts import Budgets


@dataclasses.dataclass
class Config:
    path: pathlib.Path
    instance_id: str
    scope: str
    allowed_tasks: set[str]
    dsn_env: str
    docker_bin: str
    work_dir: pathlib.Path
    active_containers: int
    registry: pathlib.Path
    data_dir: pathlib.Path
    image_lock: pathlib.Path
    budgets: Budgets
    model: dict[str, Any] | None
    dev_trusted_actions: bool

    @property
    def dsn(self) -> str:
        v = os.environ.get(self.dsn_env)
        if not v:
            raise RuntimeError(f"database DSN not set: export {self.dsn_env}=postgresql://...")
        return v


def load_config(path: str | os.PathLike) -> Config:
    path = pathlib.Path(path).expanduser().resolve()
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    base = path.parent
    inst, db, runner, tasks = raw.get("instance", {}), raw.get("database", {}), raw.get("runner", {}), raw.get("tasks", {})
    rel = lambda v, d: (base / v).resolve() if v else (base / d).resolve()
    model = raw.get("model")
    if model and not model.get("enabled", False):
        model = None
    allowed_budget_keys = {f.name for f in dataclasses.fields(Budgets)}
    b = raw.get("budgets", {})
    if set(b) - allowed_budget_keys:
        raise ValueError(f"unknown budget keys: {sorted(set(b) - allowed_budget_keys)}")
    work = runner.get("work_dir") or str(pathlib.Path(tempfile.gettempdir()) / f"shaman-runproof-{inst.get('id', 'default')}")
    return Config(path=path, instance_id=inst["id"], scope=inst.get("scope", "default"),
                  allowed_tasks=set(inst.get("allowed_tasks", [])), dsn_env=db.get("dsn_env", "SHAMAN_RUNPROOF_DSN"),
                  docker_bin=runner.get("docker_bin", "docker"), work_dir=pathlib.Path(work).expanduser(),
                  active_containers=int(runner.get("active_containers", 1)),
                  registry=rel(tasks.get("registry"), "tasks.toml"), data_dir=rel(tasks.get("data_dir"), "data"),
                  image_lock=rel(tasks.get("image_lock"), "runner-image.lock"), budgets=Budgets(**b), model=model,
                  dev_trusted_actions=bool(raw.get("dev", {}).get("trusted_actions", False)))


async def build_engine(cfg: Config, *, use_model: bool = False):
    from .core.engine import Engine
    from .core.planner import DeterministicPlanner, LLMPlanner
    from .core.tasks import TaskRegistry
    from .runner.docker import DockerRunner
    from .store.pg import Store

    store = await Store.connect(cfg.dsn)
    await store.migrate()
    runner = DockerRunner(cfg.instance_id, cfg.docker_bin, cfg.work_dir, cfg.active_containers)
    registry = TaskRegistry.load(cfg.registry, cfg.data_dir, cfg.image_lock, cfg.budgets)
    planner = DeterministicPlanner()
    client = None
    if use_model and cfg.model:
        from .integrations.openai_compat import OpenAICompatClient
        client = OpenAICompatClient(cfg.model["base_url"], cfg.model["model"], float(cfg.model.get("timeout_s", cfg.budgets.model_s)),
                                    cfg.model.get("api_key_env"), allow_remote=bool(cfg.model.get("allow_remote", False)))
        planner = LLMPlanner(client)
    engine = Engine(store=store, runner=runner, registry=registry, instance_id=cfg.instance_id, scope=cfg.scope,
                    allowed_tasks=cfg.allowed_tasks, planner=planner)
    return engine, store, client
