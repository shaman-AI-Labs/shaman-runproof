"""Operator-defined task registry (TOML). Callers and models can only *name* a task and pass typed parameters;
image, script, budgets, verifier and input locations come from this file."""
from __future__ import annotations

import os
import pathlib
import re
import stat
import tomllib
from typing import Any

from .contracts import Budgets, ErrorCode, InputSpec, ParamSpec, PolicyError, TaskSpec, sha256_bytes

PKG_SCRIPTS = pathlib.Path(__file__).resolve().parent.parent / "tasks" / "scripts"
DIGEST_RE = re.compile(r"^(?:[a-z0-9][a-z0-9._/-]*@)?sha256:[0-9a-f]{64}$")
SAFE_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$")
MAX_INPUT_BYTES = 10 * 1024 * 1024


class TaskRegistry:
    def __init__(self, tasks: dict[str, TaskSpec], scripts_dir: pathlib.Path, data_dir: pathlib.Path):
        self.tasks = tasks
        self.scripts_dir = scripts_dir.resolve()
        self.data_dir = data_dir.resolve()

    # ---------- loading ----------
    @classmethod
    def load(cls, path: str | os.PathLike, data_dir: str | os.PathLike, image_lock: str | os.PathLike | None = None,
             default_budgets: Budgets | None = None) -> "TaskRegistry":
        path = pathlib.Path(path)
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
        sd = raw.get("scripts_dir") or ""
        scripts_dir = (path.parent / sd) if sd else PKG_SCRIPTS
        lock = None
        if image_lock and pathlib.Path(image_lock).exists():
            lock = pathlib.Path(image_lock).read_text(encoding="utf-8").strip()
        tasks: dict[str, TaskSpec] = {}
        for t in raw.get("task", []):
            image = t["image"]
            if image == "lock":
                if not lock:
                    raise ValueError(f"task {t['id']}: image = \"lock\" but no runner image lock file (run `shaman-runproof build-runner`)")
                image = lock
            if not DIGEST_RE.match(image):
                raise ValueError(f"task {t['id']}: image must be pinned by digest (sha256:...), got a mutable reference")
            b = (default_budgets or Budgets()).replace(**t.get("budgets", {}))
            params = {k: ParamSpec(kind=v["kind"], choices=tuple(v.get("choices", ())), minimum=v.get("min"),
                                   maximum=v.get("max"), default=v.get("default"), planner_chosen=v.get("planner", False))
                      for k, v in t.get("params", {}).items()}
            inputs = {k: InputSpec(name=k, relpath=v["path"], fmt=v.get("format", "csv"), has_header=v.get("has_header", True))
                      for k, v in t.get("inputs", {}).items()}
            if set(t.get("args", [])) - set(params):
                raise ValueError(f"task {t['id']}: args must name declared parameters")
            for k in list(params) + list(inputs):
                if not SAFE_NAME.match(k):
                    raise ValueError(f"task {t['id']}: unsafe name {k!r}")
            tasks[t["id"]] = TaskSpec(task_id=t["id"], version=str(t["version"]), description=t.get("description", ""),
                                      script=t["script"], image=image, verifier=t["verifier"], acceptance=t["acceptance"],
                                      params=params, inputs=inputs, budgets=b,
                                      argv=tuple(t.get("args") or ([k for k in sorted(params) if params[k].kind == "input"]
                                                                    + [k for k in sorted(params) if params[k].kind != "input"])))
        return cls(tasks, scripts_dir, pathlib.Path(data_dir))

    # ---------- lookups (policy) ----------
    def get(self, task_id: str, allowed: set[str] | None = None) -> TaskSpec:
        if not isinstance(task_id, str) or task_id not in self.tasks or (allowed is not None and task_id not in allowed):
            raise PolicyError(ErrorCode.TASK_NOT_ALLOWED, "task is not available in this instance")
        return self.tasks[task_id]

    def script(self, spec: TaskSpec) -> tuple[pathlib.Path, str]:
        p = (self.scripts_dir / spec.script).resolve()
        if p.parent != self.scripts_dir:
            raise PolicyError(ErrorCode.TASK_NOT_ALLOWED, "script outside the approved scripts directory")
        st = os.lstat(p)
        if not stat.S_ISREG(st.st_mode):
            raise PolicyError(ErrorCode.TASK_NOT_ALLOWED, "approved script is not a regular file")
        return p, sha256_bytes(p.read_bytes())

    def input_file(self, spec: TaskSpec, name: str) -> tuple[pathlib.Path, str]:
        """Resolve an approved input by name. Rejects symlinks, non-regular files and anything outside data_dir."""
        if name not in spec.inputs:
            raise PolicyError(ErrorCode.INPUT_REJECTED, "input is not approved for this task")
        rel = pathlib.PurePosixPath(spec.inputs[name].relpath)
        if rel.is_absolute() or ".." in rel.parts:
            raise PolicyError(ErrorCode.INPUT_REJECTED, "approved input path must be relative to the data directory")
        p = self.data_dir.joinpath(*rel.parts)
        # walk every component: no symlinks anywhere below data_dir
        cur = self.data_dir
        for part in rel.parts:
            cur = cur / part
            try:
                st = os.lstat(cur)
            except FileNotFoundError:
                raise PolicyError(ErrorCode.INPUT_REJECTED, "approved input is missing") from None
            if stat.S_ISLNK(st.st_mode):
                raise PolicyError(ErrorCode.INPUT_REJECTED, "symbolic links are not accepted as inputs")
        st = os.lstat(p)
        if not stat.S_ISREG(st.st_mode):
            raise PolicyError(ErrorCode.INPUT_REJECTED, "input must be a regular file")
        if st.st_size > MAX_INPUT_BYTES:
            raise PolicyError(ErrorCode.INPUT_REJECTED, "input file too large")
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as f:
            data = f.read(MAX_INPUT_BYTES + 1)
        return p, sha256_bytes(data)

    def public_listing(self, allowed: set[str] | None = None) -> list[dict[str, Any]]:
        out = []
        for tid, t in sorted(self.tasks.items()):
            if allowed is not None and tid not in allowed:
                continue
            out.append({"task_id": tid, "version": t.version, "description": t.description,
                        "params": {k: {"kind": p.kind, "choices": list(p.choices), "min": p.minimum, "max": p.maximum,
                                       "default": p.default} for k, p in t.params.items() if not p.planner_chosen}})
        return out


def validate_params(spec: TaskSpec, params: dict[str, Any] | None) -> dict[str, Any]:
    """Typed validation of caller parameters. Planner-chosen parameters cannot be set by callers."""
    params = dict(params or {})
    caller_keys = {k for k, p in spec.params.items() if not p.planner_chosen}
    extra = set(params) - caller_keys
    if extra:
        raise PolicyError(ErrorCode.INPUT_REJECTED, "unknown or non-caller parameters")
    out: dict[str, Any] = {}
    for k, p in spec.params.items():
        if p.planner_chosen:
            continue
        v = params.get(k, p.default)
        if v is None:
            raise PolicyError(ErrorCode.INPUT_REJECTED, f"missing parameter {k}")
        out[k] = check_value(spec, k, p, v)
    return out


def check_value(spec: TaskSpec, k: str, p: ParamSpec, v: Any) -> Any:
    if p.kind == "int":
        if isinstance(v, bool) or not isinstance(v, int):
            raise PolicyError(ErrorCode.INPUT_REJECTED, f"{k}: integer expected")
        if (p.minimum is not None and v < p.minimum) or (p.maximum is not None and v > p.maximum):
            raise PolicyError(ErrorCode.INPUT_REJECTED, f"{k}: out of range")
        return v
    if p.kind == "bool":
        if not isinstance(v, bool):
            raise PolicyError(ErrorCode.INPUT_REJECTED, f"{k}: boolean expected")
        return v
    if p.kind in ("enum", "input"):
        if not isinstance(v, str) or v not in p.choices:
            raise PolicyError(ErrorCode.INPUT_REJECTED, f"{k}: value not among approved choices")
        if p.kind == "input" and v not in spec.inputs:
            raise PolicyError(ErrorCode.INPUT_REJECTED, f"{k}: not an approved input")
        return v
    raise PolicyError(ErrorCode.INPUT_REJECTED, f"{k}: unsupported parameter kind")
