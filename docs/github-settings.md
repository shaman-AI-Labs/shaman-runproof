# GitHub settings to enable after the repository is created

None of these are active yet. Mark each one done only after checking it on GitHub (Settings pages or `gh api`).

| Setting | Where | Value |
|---|---|---|
| Review before merging to `main` | Settings → Rules → Rulesets (target: default branch) | require a pull request, ≥1 approval, dismiss stale approvals, require conversation resolution, require status check `test` (the job name in `.github/workflows/ci.yml`, from GitHub Actions), block force pushes and deletions; bypass: repository admins, for pull requests only |
| Actions permissions | Settings → Actions → General | allow only GitHub-owned actions + actions pinned by SHA; workflow permissions **read-only**; do not allow Actions to create or approve pull requests |
| Fork pull requests | Settings → Actions → General | require approval for first-time contributors; never send secrets to fork workflows (the CI uses none) |
| Secret scanning | Settings → Code security | enabled |
| Push protection | Settings → Code security | enabled |
| Dependabot alerts | Settings → Code security | enabled (plus Dependabot security updates) |
| Private vulnerability reporting | Settings → Code security | enabled (referenced in SECURITY.md) |

Verification commands (after creation):

```bash
gh api repos/OWNER/shaman-runproof --jq '.security_and_analysis'
gh api repos/OWNER/shaman-runproof/actions/permissions
gh api repos/OWNER/shaman-runproof/actions/permissions/workflow
gh api repos/OWNER/shaman-runproof/rulesets
```
