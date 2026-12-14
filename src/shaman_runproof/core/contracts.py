"""Shared contracts: task specs, budgets, actions, attempt states, error codes, failure contracts, evidence.

Everything the model may influence is an `Action` built from operator-approved choices. Everything that decides
*how* code runs (image, budgets, verifier, runner flags) lives in `TaskSpec`/`Budgets`, which only the operator sets.
"""
from __future__ import annotations

import dataclasses
import enum
import hashlib
import json
from typing import Any


class ErrorCode(str, enum.Enum):
    OK = "OK"
    # execution outcome (deterministic for the same action + inputs => "merit")
    TIMEOUT = "TIMEOUT"
    OUTPUT_LIMIT = "OUTPUT_LIMIT"
    EXIT_NONZERO = "EXIT_NONZERO"
    OUTPUT_INCOMPLETE = "OUTPUT_INCOMPLETE"
    SCHEMA_INVALID = "SCHEMA_INVALID"
    ASSERTION_FAILED = "ASSERTION_FAILED"
    # infrastructure (bounded retry budget)
    INFRA_START = "INFRA_START"
    INFRA_RUNTIME = "INFRA_RUNTIME"
    CANCELLED = "CANCELLED"
    # policy (never executed)
    TASK_NOT_ALLOWED = "TASK_NOT_ALLOWED"
    INPUT_REJECTED = "INPUT_REJECTED"
    GUARD_RULE_BLOCKED = "GUARD_RULE_BLOCKED"
    REPEAT_BLOCKED = "REPEAT_BLOCKED"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
    ACCEPTANCE_NOT_MET = "ACCEPTANCE_NOT_MET"


INFRA_CODES = {ErrorCode.INFRA_START, ErrorCode.INFRA_RUNTIME}
MERIT_CODES = {ErrorCode.TIMEOUT, ErrorCode.OUTPUT_LIMIT, ErrorCode.EXIT_NONZERO, ErrorCode.OUTPUT_INCOMPLETE,
               ErrorCode.SCHEMA_INVALID, ErrorCode.ASSERTION_FAILED}


def category(code: ErrorCode) -> str:
    if code in INFRA_CODES:
        return "infra"
    if code in MERIT_CODES:
        return "merit"
    if code is ErrorCode.OK:
        return "ok"
    return "policy"


class AttemptState(str, enum.Enum):
    RESERVED = "RESERVED"
    RUNNING = "RUNNING"
    PASS = "PASS"
    FAIL = "FAIL"
    ROLLBACK = "ROLLBACK"
    ABANDONED = "ABANDONED"


class RunState(str, enum.Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


class PolicyError(Exception):
    """Raised for requests refused by policy before anything runs."""

    def __init__(self, code: ErrorCode, message: str):
        super().__init__(message)
        self.code = code


@dataclasses.dataclass(frozen=True)
class Budgets:
    container_s: float = 30.0       # one container attempt
    model_s: float = 60.0           # one model call
    task_s: float = 180.0           # whole task run
    max_steps: int = 3              # agent steps
    max_infra_retries: int = 2      # extra attempts per step for infrastructure errors
    cpus: float = 2.0
    memory_mb: int = 1024
    pids: int = 64
    tmpfs_mb: int = 16
    stdout_max: int = 65536
    stderr_max: int = 16384
    active_containers: int = 1
    lease_s: float = 60.0           # attempt ownership lease (heartbeat extends it)

    def replace(self, **kw: Any) -> "Budgets":
        return dataclasses.replace(self, **kw)


@dataclasses.dataclass(frozen=True)
class ParamSpec:
    """A typed task parameter. `kind`: int | bool | enum | input (name of an operator-approved input file)."""
    kind: str
    choices: tuple[Any, ...] = ()
    minimum: int | None = None
    maximum: int | None = None
    default: Any = None
    planner_chosen: bool = False   # True: chosen by the planner among `choices`, not by the caller


@dataclasses.dataclass(frozen=True)
class InputSpec:
    name: str
    relpath: str                   # relative to the operator data dir; never supplied by callers
    fmt: str = "csv"
    has_header: bool = True


@dataclasses.dataclass(frozen=True)
class TaskSpec:
    task_id: str
    version: str
    description: str
    script: str                    # file name inside the package's approved scripts directory
    image: str                     # digest-pinned: "sha256:<64 hex>" or "name@sha256:<64 hex>"
    verifier: str
    acceptance: str
    params: dict[str, ParamSpec]
    inputs: dict[str, InputSpec]
    budgets: Budgets = Budgets()
    argv: tuple[str, ...] = ()        # parameter order on the script's command line (operator-defined)


def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


@dataclasses.dataclass(frozen=True)
class Action:
    """What one attempt runs. Built only from validated parameters; the key detects identical repeats."""
    task_id: str
    task_version: str
    script_sha256: str
    params: dict[str, Any]
    input_sha256: dict[str, str]

    @property
    def key(self) -> str:
        return sha256_bytes(canonical(dataclasses.asdict(self)).encode())


@dataclasses.dataclass
class FailureContract:
    """Structured failure handed to the planner (no raw output, no secrets)."""
    attempt_id: str
    step_no: int
    code: str
    category: str
    summary: str
    verifier_id: str
    verifier_version: str
    evidence_id: str | None
    forbidden_action_key: str | None
    retryable: bool
    cause: dict[str, Any] | None = None
    hints: list[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class Evidence:
    evidence_id: str
    attempt_id: str
    run_id: str
    scope: str
    verifier_id: str
    verifier_version: str
    code_sha256: str
    input_sha256: dict[str, str]
    image_digest: str
    output_sha256_full: str | None       # only when the whole output was received
    output_sha256_prefix: str            # hash of the received (possibly truncated) prefix
    output_complete: bool
    output_bytes_received: int
    exit_code: int | None
    timed_out: bool
    started_at: str
    finished_at: str
    assertion: dict[str, Any]
    result_code: str

    def as_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)
