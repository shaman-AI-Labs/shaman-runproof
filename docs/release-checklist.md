# Release checklist (owner decisions first)

Creating the public repository, pushing, registering the PyPI package and publishing a release each need a separate,
explicit approval by the owner.

## Decisions required before publishing

1. **License** — DECIDED: **Apache-2.0** (approved by the owner). `LICENSE` holds the canonical text (byte-identical to
   apache.org LICENSE-2.0, SHA-256 `cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30`);
   `pyproject.toml` declares `license = "Apache-2.0"` (PEP 639) and `license-files = ["LICENSE"]`.
2. **GitHub namespace** — publish under a GitHub **organization** owned by the maintainer's existing account (a second
   personal account would break GitHub's one-free-account rule). The organization is created by the owner in the
   browser; its name is chosen and checked outside this repository. Its public URL is allowed in
   `scripts/release_check.py`.
3. **Package name on PyPI**: `shaman-runproof` (free when checked 2026-12-14); decide whether to publish to PyPI at all.
4. Approve the public file list in `RELEASE_MANIFEST.txt`.

## Before the first push

- [ ] `python scripts/release_check.py --history` → `0 finding(s)`, no manifest mismatch
- [ ] the same with your private names: `RUNPROOF_PRIVATE_PATTERNS_FILE=/path/outside/repo/patterns.txt python scripts/release_check.py --history`
      (keep that file out of the repository — never list private names in a public file, not even in a scanner)
- [ ] start a **new** Git repository from this tree (no history from any private repository)
- [ ] `pytest -v -rs` with `SHAMAN_RUNPROOF_TEST_DSN` set → all passed, none skipped
- [ ] re-check name availability on GitHub and PyPI (`shaman-runproof`)
- [ ] after creation: apply and *verify* `docs/github-settings.md`

## Naming history

The project's working names were "Truth Engine" / "Truth & Execution Engine". It was renamed to **Shaman RunProof**
before any release: there are no published packages, no users of the old import and no deployed databases, so no
compatibility alias (`truth_engine`) or table migration is shipped. Tables use the `rp_` prefix from the first migration.

## Remaining references to the old name (kept on purpose)

| Where | Text | Why it stays |
|---|---|---|
| `docs/release-checklist.md` (this file) | "Truth Engine", "Truth & Execution Engine", `truth_engine` | naming history: explains why no compatibility alias or table migration exists |
| `docs/verifiers.md` | "provenance/format vs. truth", "not truth" | plain English word, not the project name |
| `src/shaman_runproof/core/verify.py` | "ground truth" | plain English term, not the project name |

No package, import, CLI command, MCP server name, environment variable, container label or database table uses the old
name. The pre-rename local draft directory is outside the release tree and is not shipped.
