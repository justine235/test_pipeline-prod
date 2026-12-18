# Pre-production evaluation gate (Microsoft Foundry + GitHub Actions)

Every pull request that changes the agent replays the golden set on **production** (the agent on `main`) and on the
**candidate** (the pull request), scores both in Foundry, compares them, and **blocks the merge** if quality drops.

```
PR changes prompt / model / data
  → replay the golden set on production and candidate
  → score in Foundry (LLM judges) + expert checks in code
  → compare per evaluator, per slice, per row
  → PASS (ready for expert sign-off) or BLOCKED, posted as a PR comment
```

| File | What it is |
|---|---|
| `agent.yaml` | The agent under test: model deployment + prompt file |
| `prompts/agent.md` | The system prompt (`{context}` = the refund policy) |
| `eval-config.yaml` | Golden set, evaluators and targets, judge, gate rules |
| `data/golden.jsonl` | 10 expert questions, answers, intents and `must_mention` terms |
| `preprod_gate.py` | Replay, score, compare, gate |
| `.github/workflows/preprod-eval.yml` | Runs the gate on every pull request |
| `demo-changes/` | Two prompt changes for the demo: one that breaks, one that passes |

## Step-by-step setup

### 1. Put the folder in a GitHub repository

The contents of this folder must be at the **root** of the repository (GitHub only reads workflows from `.github/workflows` at the root).

```bash
cd eval-workshop-preprod
git init -b main
git add .
git commit -m "Pre-production evaluation gate"
git remote add origin https://github.com/<you>/<repo>.git
git push -u origin main
```

### 2. Let GitHub sign in to Azure without a password (OIDC)

In the Azure portal:

1. **Microsoft Entra ID → App registrations → New registration.** Name it `github-preprod-eval`, keep the defaults, then **Register**.
2. Copy the **Application (client) ID** and the **Directory (tenant) ID**.
3. **Certificates & secrets → Federated credentials → Add credential.**
   - Scenario: **GitHub Actions deploying Azure resources**
   - Organization: your GitHub user or org · Repository: your repo
   - Entity type: **Pull request** · Name: `pull-requests`
4. Add a second credential, the same way, with Entity type **Branch** and branch `main` (for manual runs from the Actions tab).

### 3. Give the app access to the Foundry project

On your **Foundry resource → Access control (IAM) → Add role assignment**:
role **Azure AI User** (called **Foundry User** in newer portals) → Members: the `github-preprod-eval` app → Review + assign.
Role assignments can take a few minutes to apply.

### 4. Add three repository secrets

GitHub repo → **Settings → Secrets and variables → Actions → New repository secret**:

| Secret | Value |
|---|---|
| `AZURE_CLIENT_ID` | Application (client) ID from step 2 |
| `AZURE_TENANT_ID` | Directory (tenant) ID from step 2 |
| `FOUNDRY_PROJECT_ENDPOINT` | `https://<resource>.services.ai.azure.com/api/projects/<project>` |

### 5. Check the model names

- `agent.yaml` → `deployment`: a model deployed in your project (default `gpt-5.4-mini`).
- `eval-config.yaml` → `judge`: the judge deployment (default `gpt-5.2`).

The gate stops early and lists the deployed models if a name is wrong.

### 6. (Optional) Try it on your machine first

```bash
python -m venv .venv
.venv/Scripts/activate            # Windows (PowerShell: .venv\Scripts\Activate.ps1); macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env              # then fill in the endpoint and tenant
python preprod_gate.py --baseline-ref main --mock    # offline rehearsal, no Azure call
python preprod_gate.py --baseline-ref main           # real run, opens the browser to sign in
```

To try the blocked case locally, put a change in the working copy: `cp demo-changes/shorter-answers.md prompts/agent.md`, run, then `git checkout prompts/agent.md`.

### 7. Run the demo: a change that breaks

```bash
git checkout -b shorter-answers
cp demo-changes/shorter-answers.md prompts/agent.md
git commit -am "Shorter answers for mobile"
git push -u origin shorter-answers
```

Open a pull request on GitHub. In the **Actions** tab, the *Pre-production evaluation gate* runs for a few minutes.
Result: **BLOCKED**. The answers lose the exceptions (defective items, 90 days), and the expert checks and completeness drop.
The PR comment lists the regressed questions with the new answers. The run summary and the Foundry report links show the details.

### 8. Run the demo: a change that passes

Same steps with `demo-changes/friendlier-tone.md` on a new branch. Result: **PASSED, ready for expert sign-off**.

### 9. Make the gate required

GitHub repo → **Settings → Rules → Rulesets → New branch ruleset** → target `main` →
**Require status checks to pass** → add **gate**. A blocked PR can no longer be merged.

## How the gate decides

For each evaluator in `eval-config.yaml`:

| Situation | Result |
|---|---|
| Candidate drops more than `max_drop_points` vs production | **FAIL** (regression) |
| Candidate below target, production was above | **FAIL** (the change broke a target) |
| Both below target | **WARN** (existing gap, not caused by this PR) |
| Otherwise | pass |

`expert_checks` is a code check: every `must_mention` term of a golden row must appear in the answer (`a|b` accepts either spelling).
It turns the experts' annotations into a cheap, deterministic test. The other evaluators are Foundry built-in LLM judges.

With 10 rows, one row is 10 points, so `max_drop_points` is 10. With 100 or more rows, use 2.

If the PR only changes data or config, both sides are the same agent: the gate replays once.

## Troubleshooting

| Error | Fix |
|---|---|
| `AADSTS700213` / `AADSTS70021` "no matching federated identity" | The federated credential doesn't match: check org, repo and entity type (Pull request, or Branch `main` for manual runs) |
| `PermissionDenied` / 401 / 403 on Foundry | Role missing on the Foundry resource (step 3), or not applied yet: wait a few minutes |
| `Not deployed in this project` | Fix `deployment` in `agent.yaml` or `judge` in `eval-config.yaml` |
| `Cannot read agent.yaml on 'origin/main'` | Push `main` first. Locally, use `--baseline-ref main` |
| The workflow doesn't start | The PR must change one of the watched files, and the workflow must already be on `main` |
| No secrets in a PR from a fork | GitHub hides secrets from fork PRs: push branches to the repo itself |

## Next steps (not in this folder)

- **Simulated conversations** on every release: see notebook 3 in the workshop repo.
- **Red teaming** with the AI Red Teaming Agent (preview): attack success rate as one more gate line.
- **Expert sign-off**: a required reviewer on the PR (CODEOWNERS) after the gate passes.
