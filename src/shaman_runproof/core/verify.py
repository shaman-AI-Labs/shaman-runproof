"""Verifiers. The task policy (operator registry) picks the verifier — never the model.

A verifier checks, in order: runner state, exit code, timeout, output completeness, strict JSON schema and an
independent *merit* assertion. A VERIFIED fact is created only from an observation the verifier builds itself
(e.g. a count it computed from the approved input), never from the program's claim.
"""
from __future__ import annotations

import csv
import dataclasses
import hashlib
import json
import pathlib
import re
from typing import Any, Callable

from .contracts import ErrorCode


@dataclasses.dataclass
class RunObservation:
    """Runner facts the verifier consumes (built by the trusted runner, not by the program)."""
    started: bool
    exit_code: int | None
    timed_out: bool
    output_limit: bool
    stdout: bytes
    stdout_complete: bool


@dataclasses.dataclass
class VerifyResult:
    code: ErrorCode
    summary: str
    assertion: dict[str, Any]
    facts: list[dict[str, Any]]
    cause: dict[str, Any] | None = None


class StrictJSONError(ValueError):
    pass


def parse_strict_json(raw: bytes) -> Any:
    """Exactly one JSON value, UTF-8, no duplicate keys, no NaN/Infinity, nothing after it but whitespace."""
    def no_dupes(pairs):
        d = {}
        for k, v in pairs:
            if k in d:
                raise StrictJSONError("duplicate key")
            d[k] = v
        return d

    def bad_const(c):
        raise StrictJSONError(f"non-standard constant {c}")

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as e:
        raise StrictJSONError("output is not UTF-8") from e
    try:
        return json.loads(text, object_pairs_hook=no_dupes, parse_constant=bad_const)
    except json.JSONDecodeError as e:
        raise StrictJSONError(f"invalid JSON at position {e.pos}") from e


def check_schema(value: Any, schema: dict[str, Any], path: str = "$") -> None:
    """Minimal strict validator: object (properties/required/additionalProperties=false), integer, string."""
    t = schema["type"]
    if t == "object":
        if not isinstance(value, dict):
            raise StrictJSONError(f"{path}: object expected")
        props = schema.get("properties", {})
        for k in schema.get("required", []):
            if k not in value:
                raise StrictJSONError(f"{path}: missing {k}")
        if schema.get("additionalProperties", True) is False:
            extra = set(value) - set(props)
            if extra:
                raise StrictJSONError(f"{path}: unexpected keys")
        for k, sub in props.items():
            if k in value:
                check_schema(value[k], sub, f"{path}.{k}")
    elif t == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            raise StrictJSONError(f"{path}: integer expected")
        if "minimum" in schema and value < schema["minimum"]:
            raise StrictJSONError(f"{path}: below minimum")
    elif t == "string":
        if not isinstance(value, str):
            raise StrictJSONError(f"{path}: string expected")
        if "pattern" in schema and not re.fullmatch(schema["pattern"], value):
            raise StrictJSONError(f"{path}: pattern mismatch")
    else:
        raise StrictJSONError(f"{path}: unsupported schema type {t}")


def runner_gate(obs: RunObservation) -> VerifyResult | None:
    """Common checks before any content is trusted."""
    if not obs.started:
        return VerifyResult(ErrorCode.INFRA_START, "container did not start", {}, [])
    if obs.timed_out:
        return VerifyResult(ErrorCode.TIMEOUT, "attempt exceeded the container time budget", {}, [])
    if obs.output_limit:
        return VerifyResult(ErrorCode.OUTPUT_LIMIT, "output exceeded the configured limit", {}, [])
    if obs.exit_code != 0:
        return VerifyResult(ErrorCode.EXIT_NONZERO, f"exit code {obs.exit_code}", {}, [])
    if not obs.stdout_complete:
        return VerifyResult(ErrorCode.OUTPUT_INCOMPLETE, "output stream was not received completely", {}, [])
    return None


# ---------------------------------------------------------------- count_records
COUNT_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["records", "input_sha256"],
                "properties": {"records": {"type": "integer", "minimum": 0},
                               "input_sha256": {"type": "string", "pattern": "[0-9a-f]{64}"}}}


class CountRecordsVerifier:
    """Independently counts records in the approved CSV input and compares with the program's claim."""
    id = "count_records"
    version = "1.0"

    def verify(self, obs: RunObservation, *, inputs: dict[str, pathlib.Path], input_specs: dict[str, Any],
               action_params: dict[str, Any]) -> VerifyResult:
        gate = runner_gate(obs)
        if gate:
            return gate
        try:
            claim = parse_strict_json(obs.stdout)
            check_schema(claim, COUNT_SCHEMA)
        except StrictJSONError as e:
            return VerifyResult(ErrorCode.SCHEMA_INVALID, f"output rejected by strict schema: {e}", {}, [])
        name = action_params["input"]
        data = inputs[name].read_bytes()
        rows = [r for r in csv.reader(data.decode("utf-8").splitlines()) if r]
        has_header = bool(input_specs[name].has_header)
        expected = len(rows) - (1 if has_header and rows else 0)      # independent observation
        input_hash = hashlib.sha256(data).hexdigest()
        assertion = {"name": "record_count_equals_independent_count", "expected": expected,
                     "observed": claim["records"], "input_hash_matches": claim["input_sha256"] == input_hash}
        if claim["input_sha256"] != input_hash:
            assertion["passed"] = False
            return VerifyResult(ErrorCode.ASSERTION_FAILED, "program reported a hash of a different input", assertion, [])
        if claim["records"] != expected:
            assertion["passed"] = False
            cause = None
            if has_header and claim["records"] == expected + 1 and action_params.get("has_header") is False:
                cause = {"kind": "header_counted_as_record", "param": "has_header", "bad_value": False}
            return VerifyResult(ErrorCode.ASSERTION_FAILED, "valid JSON, but the count disagrees with the independent count",
                                assertion, [], cause)
        assertion["passed"] = True
        fact = {"fact_key": f"record_count:{name}", "value": expected, "input_sha256": input_hash,
                "statement": f"input '{name}' contains {expected} data records"}
        return VerifyResult(ErrorCode.OK, "count confirmed independently", assertion, [fact])


# ---------------------------------------------------------------- VLM observation (extension point)
class VLMObservationProvenanceVerifier:
    """Example extension point for vision-model observations.

    It checks ONLY provenance and format: the observation is well-formed JSON, names the approved image by hash and
    was produced by the attempt that is being verified. It does NOT confirm that the claim about the image is true;
    such a fact needs an independent checker (ground truth, a second method, or a human) registered separately.
    """
    id = "vlm_observation_provenance"
    version = "0.1"
    SCHEMA = {"type": "object", "additionalProperties": False, "required": ["image_sha256", "label"],
              "properties": {"image_sha256": {"type": "string", "pattern": "[0-9a-f]{64}"}, "label": {"type": "string"}}}

    def verify(self, obs: RunObservation, *, inputs: dict[str, pathlib.Path], input_specs: dict[str, Any],
               action_params: dict[str, Any]) -> VerifyResult:
        gate = runner_gate(obs)
        if gate:
            return gate
        try:
            claim = parse_strict_json(obs.stdout)
            check_schema(claim, self.SCHEMA)
        except StrictJSONError as e:
            return VerifyResult(ErrorCode.SCHEMA_INVALID, str(e), {}, [])
        name = action_params["input"]
        ok = claim["image_sha256"] == hashlib.sha256(inputs[name].read_bytes()).hexdigest()
        a = {"name": "provenance_and_format_only", "passed": ok, "claim_confirmed": False}
        if not ok:
            return VerifyResult(ErrorCode.ASSERTION_FAILED, "observation refers to a different image", a, [])
        # deliberately no fact about the image content: provenance/format only
        return VerifyResult(ErrorCode.OK, "provenance and format checked; content claim NOT confirmed", a, [])


VERIFIERS: dict[str, Callable[[], Any]] = {
    CountRecordsVerifier.id: CountRecordsVerifier,
    VLMObservationProvenanceVerifier.id: VLMObservationProvenanceVerifier,
}


def get_verifier(verifier_id: str):
    try:
        return VERIFIERS[verifier_id]()
    except KeyError:
        raise ValueError(f"unknown verifier {verifier_id!r} (register it in shaman_runproof.core.verify.VERIFIERS)") from None
