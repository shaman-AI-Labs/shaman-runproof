# Verifiers

The task registry — not the model — names the verifier for each task (`verifier = "count_records"`). Verifiers are
registered in `shaman_runproof.core.verify.VERIFIERS`.

Every verifier checks, in order:

1. runner state (did the container start?),
2. timeout,
3. output limit,
4. exit code,
5. output completeness,
6. strict JSON (one value, UTF-8, no duplicate keys, no NaN/Infinity, nothing trailing) and a strict schema
   (`additionalProperties: false`, integers are not booleans),
7. an **independent merit assertion**.

A fact is recorded as VERIFIED only from an observation the verifier builds itself, inside the scope of its assertion.
The demo verifier counts the CSV records on its own and compares; it also checks the program reported the hash of the
approved input. If a failure has a *recognised cause* (e.g. "header counted as a record"), the verifier returns it and the
engine may create an inactive rule candidate linked to the evidence.

## Vision-model (VLM) observations: provenance/format vs. truth

`vlm_observation_provenance` is an example extension point. It checks only that an observation:

* is well-formed and matches its schema,
* refers to the approved image by hash,
* was produced by the attempt being verified.

That is **provenance and format**, not truth. It never records a fact about the image content
(`claim_confirmed: false`). Confirming a claim such as "the image shows a cat" needs a separate verifier with an
independent source — labelled ground truth, a second independent method, or a human review — registered under its own
id and version. Keep these two kinds of check distinct in reports and in downstream decisions.
