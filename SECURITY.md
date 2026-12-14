# Security policy

## Supported versions

Pre-release (`0.1.x` release candidates). Security fixes go to the latest release candidate.

## Reporting a vulnerability

Please use GitHub's **private vulnerability reporting** for this repository ("Security" tab → "Report a vulnerability").
Do not open public issues for vulnerabilities. Expect an acknowledgement within 7 days.

## Scope and threat model (summary)

Shaman RunProof is software you run **yourself, on your own machine**. It is not a shared execution service.

In scope:
* escaping the policy layer (making MCP/model input change the image, script, budgets, verifier, inputs or endpoint);
* getting a fact recorded as VERIFIED without the verifier's independent observation;
* duplicate or partial evidence/fact writes; a FAIL recorded as PASS;
* the sandbox receiving the Docker socket, secrets, host paths, symlinked files or network access;
* reports leaking raw inputs, secrets or other instances' runs.

Out of scope:
* kernel or container-runtime escapes (Docker is a strong isolation layer, not a hard security boundary — see
  [docs/trust-boundaries.md](docs/trust-boundaries.md));
* an operator deliberately approving a malicious script or image;
* trusted dev mode (`dev-run`), which by design runs operator-supplied code.

## Hardening defaults

No network, read-only root filesystem, `--cap-drop ALL`, `no-new-privileges`, unprivileged user `65534`, CPU/RAM/swap/PID
limits, small `noexec` tmpfs, read-only per-attempt copy of approved regular files, capped stdout/stderr and Docker logs,
digest-pinned local image, labelled containers with confirmed cleanup.
