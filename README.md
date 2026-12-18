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

### 1. Get your GitHub owner ID and repository ID

This project is already installed at the root of [`justine235/test_pipeline-prod`](https://github.com/justine235/test_pipeline-prod), on `main`.
GitHub reads the evaluation workflow from `.github/workflows` at the repository root.

| Setting | Value |
|---|---|
| GitHub owner | `justine235` (personal account, not an organisation) |
| Owner ID | `41502533` |
| Repository | `test_pipeline-prod` |
| Repository ID | `1501739142` |

To look up these IDs with the GitHub CLI:

```bash
gh api users/justine235 --jq '.id'
gh api repos/justine235/test_pipeline-prod --jq '.id'
```

### 2. Create the Azure identity for GitHub (OIDC, no password)

In the Azure portal:

1. **Microsoft Entra ID → App registrations → New registration.** Name it `github-preprod-eval`, keep the defaults, then **Register**.
2. Copy the **Application (client) ID** and the **Directory (tenant) ID**.
3. **Certificates & secrets → Federated credentials → Add credential.**
   - Scenario: **GitHub Actions deploying Azure resources**
   - Organization: `justine235` · Repository: `test_pipeline-prod`
   - Entity type: **Pull request** · Name: `pull-requests`
4. Add a second credential, the same way, with Entity type **Branch** and branch `main` (for manual runs from the Actions tab).

This repository uses **immutable OIDC subjects**, which include the owner and repository IDs.
The expected pull request subject format is:

```text
repo:<owner>@<owner_id>/<repo>@<repo_id>:pull_request
```

Set the two federated credentials to these exact subjects:

| Credential | Subject |
|---|---|
| Pull request | `repo:justine235@41502533/test_pipeline-prod@1501739142:pull_request` |
| Branch `main` | `repo:justine235@41502533/test_pipeline-prod@1501739142:ref:refs/heads/main` |

Use issuer `https://token.actions.githubusercontent.com` and audience `api://AzureADTokenExchange`.
If the GitHub scenario generates a subject without the IDs, edit it to match the value above.
If that form does not allow editing the subject, use the **Other issuer** scenario to enter the issuer, subject and audience explicitly.
Do not create a client secret: the workflow signs in through OIDC.

### 3. Give the identity access to Foundry

On your **Foundry resource → Access control (IAM) → Add role assignment**:
role **Foundry User** (formerly **Azure AI User**) → Members: the `github-preprod-eval` app → **Review + assign**.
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

### 6. Smoke test the production baseline

Go to **Actions → Pre-production evaluation gate → Run workflow**, select branch `main`, then run it.

Expected result: a green `gate` job and **PASSED** in the run **Summary**, with **Production = Candidate** on every evaluator.
This is your production baseline: both sides use the same agent on `main`.
If an evaluator is below its target on both sides, the gate reports an existing-gap warning rather than a regression.
The workflow also keeps the reports in the `preprod-results` artifact.

### Optional: try it on your machine first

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
| `AADSTS700213` / `AADSTS70021` "no matching federated identity" | Check the issuer, audience and exact subject from step 2, including both numeric IDs. Use the pull request subject for PRs and the branch `main` subject for manual runs |
| `PermissionDenied` / 401 / 403 on Foundry | Role missing on the Foundry resource (step 3), or not applied yet: wait a few minutes |
| `Not deployed in this project` | Fix `deployment` in `agent.yaml` or `judge` in `eval-config.yaml` |
| `Cannot read agent.yaml on 'origin/main'` | Push `main` first. Locally, use `--baseline-ref main` |
| The workflow doesn't start | The PR must change one of the watched files, and the workflow must already be on `main` |
| No secrets in a PR from a fork | GitHub hides secrets from fork PRs: push branches to the repo itself |

## Next steps (not in this folder)

- **Simulated conversations** on every release: see notebook 3 in the workshop repo.
- **Red teaming** with the AI Red Teaming Agent (preview): attack success rate as one more gate line.
- **Expert sign-off**: a required reviewer on the PR (CODEOWNERS) after the gate passes.
