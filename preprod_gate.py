"""Pre-production gate: replay the golden set on production and on the candidate, score both in Foundry, compare, block or pass.

Production = the agent (agent.yaml + its prompt) on the baseline git ref, usually origin/main.
Candidate  = the agent in the working copy, usually the pull request.

Local:   python preprod_gate.py --baseline-ref main          (signs in through the browser)
Offline: python preprod_gate.py --baseline-ref main --mock   (no Azure call, fake scores)
CI:      see .github/workflows/preprod-eval.yml              (signs in with azure/login, OIDC)

Exit code 0 = ready for expert sign-off, 1 = blocked, 2 = setup error.
"""
import argparse, hashlib, json, os, random, subprocess, sys, time, warnings
from datetime import datetime
from pathlib import Path

import pandas as pd
import yaml

warnings.filterwarnings("ignore", message="The Evals API is deprecated")   # about OpenAI's own platform, not Foundry
ROOT = Path(__file__).resolve().parent
LLM_EVALUATORS = {   # name: (Foundry built-in, data mapping)
    "groundedness": ("builtin.groundedness", {"query": "{{item.query}}", "context": "{{item.context}}", "response": "{{sample.output_text}}"}),
    "relevance": ("builtin.relevance", {"query": "{{item.query}}", "response": "{{sample.output_text}}"}),
    "response_completeness": ("builtin.response_completeness", {"ground_truth": "{{item.ground_truth}}", "response": "{{sample.output_text}}"}),
    "similarity": ("builtin.similarity", {"query": "{{item.query}}", "response": "{{sample.output_text}}", "ground_truth": "{{item.ground_truth}}"}),
    "coherence": ("builtin.coherence", {"query": "{{item.query}}", "response": "{{sample.output_text}}"}),
}
CODE_EVALUATORS = {"expert_checks"}


# ---------- 1. Load the config, the golden set and both agents ----------

def git_show(ref, path):
    """A file as it is on a git ref (production), or None if missing."""
    out = subprocess.run(["git", "show", f"{ref}:{path}"], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
    return out.stdout if out.returncode == 0 else None


def repo_prefix():
    """Path of this folder inside the git repo (empty if the folder is the repo root)."""
    out = subprocess.run(["git", "rev-parse", "--show-prefix"], cwd=ROOT, capture_output=True, text=True)
    return out.stdout.strip() if out.returncode == 0 else ""


def load_agent(ref=None):
    """agent.yaml + prompt text, from the working copy (ref=None) or from a git ref."""
    if ref is None:
        spec = yaml.safe_load((ROOT / "agent.yaml").read_text(encoding="utf-8"))
        spec["prompt_text"] = (ROOT / spec["prompt"]).read_text(encoding="utf-8")
        spec["label"] = "candidate"
        return spec
    prefix = repo_prefix()
    raw = git_show(ref, prefix + "agent.yaml")
    if raw is None:
        sys.exit(f"Cannot read agent.yaml on '{ref}'. Fetch it first (git fetch origin) or pass --baseline-ref.")
    spec = yaml.safe_load(raw)
    spec["prompt_text"] = git_show(ref, prefix + spec["prompt"])
    if spec["prompt_text"] is None:
        sys.exit(f"Cannot read {spec['prompt']} on '{ref}'.")
    spec["label"] = "production"
    return spec


# ---------- 2. Run an agent on every golden question ----------

def answer_all(agent, rows, context, client, mock):
    instructions = agent["prompt_text"].replace("{context}", context)
    out = []
    for row in rows:
        if mock:   # fake agent: a prompt that asks for one short sentence drops the exceptions
            text = row["ground_truth"]
            if "one short sentence" in instructions:
                text = text.split(". ")[0].rstrip(".") + "."
        else:
            resp = retry(lambda: client.responses.create(model=agent["deployment"], instructions=instructions, input=row["query"]),
                         agent["label"])
            text = resp.output_text
        out.append(text)
    return out


def retry(op, what, attempts=6):
    delay = 10
    for attempt in range(1, attempts + 1):
        try:
            return op()
        except Exception as exc:
            if "429" not in str(exc) or attempt == attempts:
                raise
            print(f"  {what} throttled, retry in {delay}s")
            time.sleep(delay)
            delay = min(delay * 2, 120)


# ---------- 3. Score: code checks here, LLM judges in Foundry ----------

def expert_check(answer, must_mention):
    """Every term must appear; 'a|b' accepts either spelling. None when the row has no check."""
    if not must_mention:
        return None
    low = answer.lower()
    return all(any(alt.lower() in low for alt in term.split("|")) for term in must_mention)


def row_id_of(item, rows):
    d = item.get("datasource_item") or {}
    for src in (d, d.get("item") or {}):
        if isinstance(src, dict) and src.get("id") is not None:
            return src["id"]
    i = item.get("datasource_item_id")
    return rows[int(i)]["id"] if i is not None else None


def score_in_foundry(client, cfg, rows, context, answers, title):
    """One Foundry evaluation, one run per side. Returns (scores, report URLs)."""
    names = [e for e in cfg["evaluators"] if e in LLM_EVALUATORS]
    criteria = [{"type": "azure_ai_evaluator", "name": n, "evaluator_name": LLM_EVALUATORS[n][0],
                 "data_mapping": LLM_EVALUATORS[n][1], "initialization_parameters": {"deployment_name": cfg["judge"]}}
                for n in names]
    evaluation = client.evals.create(
        name=title,
        data_source_config={"type": "custom", "include_sample_schema": True, "item_schema": {
            "type": "object", "required": ["query", "context", "ground_truth"],
            "properties": {k: {"type": "string"} for k in ("id", "query", "context", "ground_truth", "intent")}}},
        testing_criteria=criteria)
    runs = {}
    for side, texts in answers.items():
        content = [{"item": {"id": r["id"], "query": r["query"], "context": context, "ground_truth": r["ground_truth"],
                             "intent": r.get("intent", "")}, "sample": {"output_text": t}} for r, t in zip(rows, texts)]
        runs[side] = retry(lambda: client.evals.runs.create(
            eval_id=evaluation.id, name=side,
            data_source={"type": "jsonl", "source": {"type": "file_content", "content": content}}), side)
        print(f"  Foundry run started: {side}")
    scores, urls = [], {}
    for side, run in runs.items():
        while str(getattr(run.status, "value", run.status)).lower() not in {"completed", "failed", "canceled", "partial"}:
            time.sleep(15)
            run = client.evals.runs.retrieve(eval_id=evaluation.id, run_id=run.id)
        urls[side] = getattr(run, "report_url", "") or ""
        print(f"  {side}: {run.status}  {urls[side]}")
        for item in client.evals.runs.output_items.list(eval_id=evaluation.id, run_id=run.id):
            item = item.model_dump(mode="json")
            rid = row_id_of(item, rows)
            for res in item.get("results") or []:
                if res.get("name") in names:
                    ok = res.get("passed")
                    if ok is None and isinstance(res.get("label"), str):
                        ok = res["label"].lower() == "pass"
                    scores.append({"side": side, "id": rid, "evaluator": res["name"], "passed": bool(ok)})
    return scores, urls


def mock_scores(cfg, rows, answers):
    scores = []
    for side, texts in answers.items():
        for r, t in zip(rows, texts):
            for e in cfg["evaluators"]:
                if e in LLM_EVALUATORS:
                    seed = hashlib.sha256(f"{e}{r['id']}{t}".encode()).hexdigest()
                    p = 0.97 if len(t) > 0.6 * len(r["ground_truth"]) else 0.6
                    scores.append({"side": side, "id": r["id"], "evaluator": e, "passed": random.Random(seed).random() < p})
    return scores


# ---------- 4. Compare and decide ----------

def decide(cfg, rows, scores, answers):
    df = pd.DataFrame(scores)
    rates = df.pivot_table(index="evaluator", columns="side", values="passed", aggfunc="mean")
    max_drop = cfg["max_drop_points"] / 100
    table, blocked = [], False
    for e, target in cfg["evaluators"].items():
        if e not in rates.index:
            continue
        prod, cand = rates.loc[e, "production"], rates.loc[e, "candidate"]
        change = round((cand - prod) * 100)
        if cand < prod - max_drop:
            gate, blocked = f"FAIL: {change} points vs production", True
        elif cand < target and prod >= target:
            gate, blocked = "FAIL: below target", True
        elif cand < target:
            gate = "WARN: below target, already in production"
        else:
            gate = "pass"
        table.append({"evaluator": e, "target": target, "production": prod, "candidate": cand, "change": change, "gate": gate})

    # Slices: share of rows where every evaluator passed, per intent
    row_ok = df.groupby(["side", "id"])["passed"].all().unstack("side")
    intents = pd.Series({r["id"]: r.get("intent", "") for r in rows}, name="intent")
    slices = row_ok.join(intents).groupby("intent")[["production", "candidate"]].mean()

    # Regressions: passed in production, failed in the candidate
    wide = df.pivot_table(index=["id", "evaluator"], columns="side", values="passed", aggfunc="first")
    reg = wide[(wide["production"] == True) & (wide["candidate"] == False)].reset_index()
    by_id = {r["id"]: (r, a) for r, a in zip(rows, answers["candidate"])}
    regressions = [{"id": i, "query": by_id[i][0]["query"], "evaluators": ", ".join(g["evaluator"]),
                    "candidate_answer": by_id[i][1][:200]} for i, g in reg.groupby("id")]
    return pd.DataFrame(table), slices, regressions, blocked


def write_summary(path, prod, cand, table, slices, regressions, blocked, urls, n_rows, same_agent):
    pct = lambda x: f"{x:.0%}"
    lines = [f"## Pre-production gate: {'BLOCKED' if blocked else 'PASSED, ready for expert sign-off'}", "",
             f"Production: `{prod['deployment']}` + `{prod['prompt']}` · Candidate: `{cand['deployment']}` + `{cand['prompt']}` · "
             f"{n_rows} golden questions", ""]
    if same_agent:
        lines += ["_The agent did not change (only data or config): both sides are the same run._", ""]
    lines += ["| Evaluator | Target | Production | Candidate | Change | Gate |", "|---|---|---|---|---|---|"]
    for _, r in table.iterrows():
        lines.append(f"| {r.evaluator} | {pct(r.target)} | {pct(r.production)} | {pct(r.candidate)} | {r.change:+d} | {r.gate} |")
    lines += ["", "**By slice** (rows where every evaluator passed)", "", "| Intent | Production | Candidate |", "|---|---|---|"]
    for intent, r in slices.iterrows():
        lines.append(f"| {intent} | {pct(r.production)} | {pct(r.candidate)} |")
    lines += ["", f"**Regressions** (passed in production, fail in the candidate): {len(regressions)}", ""]
    for g in regressions:
        lines.append(f"- `{g['id']}` {g['query']} — fails {g['evaluators']}  \n  > {g['candidate_answer']}")
    if any(urls.values()):
        lines += ["", "Foundry reports: " + " · ".join(f"[{k}]({v})" for k, v in urls.items() if v)]
    if n_rows < 100:
        lines += ["", f"_Small golden set ({n_rows} rows): one row = {100 / n_rows:.0f} points. Read the regressions, not only the rates._"]
    text = "\n".join(lines) + "\n"
    path.write_text(text, encoding="utf-8")
    return text


# ---------- main ----------

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--baseline-ref", help="git ref of production (default: baseline_ref in eval-config.yaml)")
    ap.add_argument("--mock", action="store_true", help="no Azure call: fake answers and scores, to rehearse")
    ap.add_argument("--title", default=None, help="name of the evaluation in Foundry")
    args = ap.parse_args()

    cfg = yaml.safe_load((ROOT / "eval-config.yaml").read_text(encoding="utf-8"))
    unknown = [e for e in cfg["evaluators"] if e not in LLM_EVALUATORS and e not in CODE_EVALUATORS]
    if unknown:
        sys.exit(f"Unknown evaluators in eval-config.yaml: {unknown}")
    rows = [json.loads(l) for l in (ROOT / cfg["dataset"]).read_text(encoding="utf-8").splitlines() if l.strip()]
    context = (ROOT / cfg["context"]).read_text(encoding="utf-8")
    ref = args.baseline_ref or cfg["baseline_ref"]
    prod, cand = load_agent(ref), load_agent()
    same_agent = (prod["deployment"], prod["prompt_text"]) == (cand["deployment"], cand["prompt_text"])
    print(f"1. Golden set: {len(rows)} rows · production = {ref} ({prod['deployment']}) · candidate = working copy ({cand['deployment']})")

    client = None
    if not args.mock:
        from dotenv import load_dotenv
        from azure.ai.projects import AIProjectClient
        load_dotenv(ROOT / ".env")
        endpoint = os.environ.get("FOUNDRY_PROJECT_ENDPOINT")
        if not endpoint:
            sys.exit("Set FOUNDRY_PROJECT_ENDPOINT (in .env locally, as a repository secret in GitHub).")
        if os.environ.get("GITHUB_ACTIONS"):
            from azure.identity import AzureCliCredential          # signed in by azure/login (OIDC)
            credential = AzureCliCredential()
        else:
            from azure.identity import InteractiveBrowserCredential  # opens the browser once
            credential = InteractiveBrowserCredential(tenant_id=os.environ.get("AZURE_TENANT_ID"))
        project = AIProjectClient(endpoint=endpoint, credential=credential)
        client = project.get_openai_client()
        try:
            deployed = {d.name for d in project.deployments.list()}
            missing = {prod["deployment"], cand["deployment"], cfg["judge"]} - deployed
            if missing:
                sys.exit(f"Not deployed in this project: {sorted(missing)}. Deployed: {sorted(deployed)}")
        except SystemExit:
            raise
        except Exception as exc:
            print(f"  (could not list deployments, going on: {type(exc).__name__})")

    print("2. Replaying the golden set")
    answers = {"candidate": answer_all(cand, rows, context, client, args.mock)}
    answers["production"] = answers["candidate"] if same_agent else answer_all(prod, rows, context, client, args.mock)
    if same_agent:
        print("  agent unchanged: production = candidate, one replay only")

    print("3. Scoring")
    scores = []
    if "expert_checks" in cfg["evaluators"]:
        for side, texts in answers.items():
            for r, t in zip(rows, texts):
                ok = expert_check(t, r.get("must_mention"))
                if ok is not None:
                    scores.append({"side": side, "id": r["id"], "evaluator": "expert_checks", "passed": ok})
    urls = {}
    if args.mock:
        scores += mock_scores(cfg, rows, answers)
    elif any(e in LLM_EVALUATORS for e in cfg["evaluators"]):
        title = args.title or f"Pre-prod gate {datetime.now():%Y-%m-%d %H:%M}"
        sides = {"candidate": answers["candidate"]} if same_agent else answers
        llm, urls = score_in_foundry(client, cfg, rows, context, sides, title)
        if same_agent:
            llm += [dict(s, side="production") for s in llm]
        scores += llm

    print("4. Comparing")
    table, slices, regressions, blocked = decide(cfg, rows, scores, answers)
    out = ROOT / "results" / datetime.now().strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(scores).to_csv(out / "scores.csv", index=False)
    pd.DataFrame([{"id": r["id"], "query": r["query"], "production": p, "candidate": c}
                  for r, p, c in zip(rows, answers["production"], answers["candidate"])]).to_csv(out / "answers.csv", index=False)
    text = write_summary(out / "summary.md", prod, cand, table, slices, regressions, blocked, urls, len(rows), same_agent)
    (ROOT / "results" / "summary.md").write_text(text, encoding="utf-8")   # stable path for CI
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(text)
    print("\n" + text)
    print(f"Details in {out}")
    sys.exit(1 if blocked else 0)


if __name__ == "__main__":
    main()
