"""Run one budgeted worker per task and supervise its evidence before advancing."""

import argparse
import time
import asyncio
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ledger import render
from providers import Budget, ask

MAX_ATTEMPTS = 5
TASK = re.compile(r"^- \[([ xX])\] (T\d+) (.+)$")
HEADING = re.compile(r"^## (.+)$")
RULES = """Follow repository instructions and the acceptance criteria. Preserve required behavior and tests.
Do not push or send messages or publish artifacts.
Keep credentials, tokens and session data out of reports, Git and screenshots."""


@dataclass
class Task:
    id: str
    phase: str
    text: str
    checked: bool


def parse_tasks(text):
    tasks = []
    phase = None
    current = None
    for line in text.splitlines():
        if heading := HEADING.match(line):
            phase = heading[1]
        if match := TASK.match(line):
            if not phase or any(t.id == match[2] for t in tasks):
                raise ValueError(f"Missing heading or duplicate ID at {match[2]}")
            current = Task(match[2], phase, match[3], match[1] != " ")
            tasks.append(current)
        elif current and line.startswith((" ", "\t")):
            current.text += "\n" + line
        elif line.strip():
            current = None
    if not tasks:
        raise ValueError("No task IDs found")
    return tasks


def git(*args):
    return subprocess.check_output(["git", *args], text=True)


def save(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(path)
    render(path.with_name("ledger.md"), data)


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def decision(raw, allowed):
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    response = json.loads(text)
    if (
        response.get("decision") not in allowed
        or not isinstance(response.get("reason"), str)
        or not response["reason"].strip()
    ):
        raise ValueError("Invalid supervisor decision or empty reason")
    return response


def supervisor_budget():
    """Budget of one supervisor review. Claude needs more tool calls than Codex to inspect a diff."""
    return Budget(
        int(os.getenv("BUDGET_SUPERVISOR_CONTEXT", "20000")),
        int(os.getenv("BUDGET_SUPERVISOR_TOOLS", "20")),
    )


async def supervise(provider, question, directory, allowed, model, reviews, persist):
    prompt = f"""You are the independent read-only supervisor. {RULES}
Accept a complete, verified solution even if another implementation could be shorter. Request a retry only for an unmet acceptance criterion, missing evidence needed for that criterion, or a concrete defect. Identify it and state what to keep, what to discard, and the simplest next step that can satisfy it. Treat the worker's report as evidence alongside the diff and focused checks. An optional checkpoint, stylistic preference, or a check assigned to a later task does not by itself justify a retry.
Inspect the supplied evidence. Use read-only file inspection when needed. Never edit or execute project code.
Use focused checks per task. Defer shared checks to their phase unless required sooner. Reuse passing evidence when the inputs are unchanged.
Return only JSON with decision ({", ".join(allowed)}), reason and task_id. For retry give the best
different feasible approach: what to keep, discard, and verify. Recommend human only for a
specific dependency that cannot be resolved inside the authorized scope. Do not drop required checks.
Paths in the working tree are local. Return no credentials.
{question}"""
    for _ in range(2):
        budget = supervisor_budget()
        start = time.monotonic()
        raw = await ask(provider, prompt, budget, directory, True, model)
        reviews.append(
            {
                "provider": provider,
                "model": model,
                "elapsed_seconds": round(time.monotonic() - start, 2),
                **budget.metrics(),
            }
        )
        try:
            verdict = decision(raw, allowed)
            reviews[-1]["decision"] = verdict["decision"]
            persist()
            return verdict
        except (ValueError, AttributeError, TypeError):
            reviews[-1]["decision"] = "invalid response"
            persist()
            prompt += "\nYour answer must be a single JSON object using the stated decision values."
    raise RuntimeError("Supervisor returned no valid decision after two reads")


def publish(spec, task):
    path = spec / "tasks.md"
    original = path.read_text()
    updated, count = re.subn(
        rf"(?m)^- \[[ xX]\] {task.id} ", f"- [X] {task.id} ", original
    )
    if count != 1:
        raise ValueError(f"Task {task.id} disappeared")
    if updated != original:
        path.write_text(updated)


def snapshot(base):
    # Include bounded tracked changes plus filenames of newly created files. No ignored files or binary bodies.
    return (
        git("status", "--short")[:2500]
        + "\n"
        + git("diff", "--stat", base)[:3000]
        + "\n"
        + git(
            "diff",
            "--no-ext-diff",
            "--no-color",
            "--unified=2",
            base,
            "--",
            ".",
            ":(exclude)specs",
            ":(exclude,glob)**/media/**",
        )[:18000]
    )


def check_inputs():
    """Fingerprint Git-visible files, including untracked work and unstaged edits."""
    digest = hashlib.sha256(
        subprocess.check_output(["git", "ls-files", "--stage", "-z"])
    )
    changed = subprocess.check_output(
        ["git", "ls-files", "--modified", "--others", "--exclude-standard", "-z"]
    )
    for name in sorted(set(changed.split(b"\0")) - {b""}):
        path = Path(os.fsdecode(name))
        digest.update(name + b"\0")
        if path.is_symlink():
            digest.update(b"L" + os.fsencode(os.readlink(path)))
        elif path.is_file():
            with path.open("rb") as stream:
                digest.update(b"F" + hashlib.file_digest(stream, "sha256").digest())
            digest.update(str(path.stat().st_mode).encode())
        elif path.exists():
            return None
        else:
            digest.update(b"D")
    return digest.hexdigest()


async def work(
    task,
    history,
    record,
    spec,
    directory,
    worker,
    worker_model,
    context,
    calls,
    instructions,
    persist,
):
    attempt_context = min(
        context, 6000 if len(task.text) < 400 and not history else context
    )
    attempt = {"start": now(), "worker": worker, "model": worker_model}
    started = time.monotonic()
    history.append(attempt)
    persist()  # A killed worker still consumes an attempt.
    number = len(history)
    print(f"TASK {task.id} attempt {number}/{MAX_ATTEMPTS} ({worker})", flush=True)
    checkpoint = directory / f"{task.id}-attempt-{number}.md"
    previous = directory / f"{task.id}-attempt-{number - 1}.md"
    prompt = f"""Implement ONLY {task.id} in {spec.relative_to(Path.cwd())}.
{task.text}
{RULES}
Make the smallest readable change that meets the task's acceptance criteria. Follow the surrounding code's conventions. Reuse an existing helper, platform feature, or installed dependency when it fits. Trace affected callers, preserve validation and error handling, and update any callers, tests, or fixtures the change breaks. Add a focused check for new behavior or a regression. If a shortcut has a material limit, record the limit and when to revisit it.
Workflow-specific instructions: {instructions}
Tasks, checkboxes, ledger and commits belong to the controller. Leave useful edits in the worktree.
Run only checks specific to this task. Leave repository-wide checks to the phase unless the project requires them sooner.
Use the spec and contracts as needed. Budget: {attempt_context} tokens of context growth, {calls} tools.
Before long work, save a short checkpoint at {checkpoint}. Include completed work, exact focused
test commands and results, remaining work and external operations already performed. If resuming,
inspect existing changes before repeating side effects. Finish with concise evidence, test ID(s),
commands, UTC timestamp and verbatim result lines. For an explicit red-test task record the expected
failure; the implementation task must supply passing proof. Do not invent evidence.
Prior supervisor direction: {record.get("guidance", "Start with the smallest direct change.")}
Prior checkpoint: {previous if previous.exists() else "none"}"""
    budget = Budget(attempt_context, calls)
    try:
        result = await ask(worker, prompt, budget, directory, model=worker_model)
    except (OSError, RuntimeError, ValueError) as err:
        result = f"Worker stopped ({type(err).__name__}): {err}"
    attempt.update(
        report=result[:6500],
        metrics=budget.metrics(),
        finish=now(),
        elapsed_seconds=round(time.monotonic() - started, 2),
    )
    persist()
    return attempt


async def run(
    spec,
    directory,
    worker,
    supervisor,
    context,
    calls,
    instructions="",
    *,
    worker_model=None,
    supervisor_model=None,
    phase_check=None,
    resolve_block=None,
    opsmill=False,
):
    spec = spec.resolve()
    spec.relative_to(Path.cwd())
    plan = spec / "tasks.md"
    tasks = parse_tasks(plan.read_text())
    fingerprint = hashlib.sha256(
        json.dumps([(t.id, t.phase, t.text) for t in tasks]).encode()
    ).hexdigest()
    directory.mkdir(parents=True, exist_ok=True)
    state_path = directory / "state.json"
    with (directory / "run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = (
            json.loads(state_path.read_text())
            if state_path.exists()
            else {
                "fingerprint": fingerprint,
                "tasks": {},
                "gates": {},
                "base": git("rev-parse", "HEAD").strip(),
            }
        )

        def persist():
            save(state_path, state)
            if opsmill:
                ledger = spec / "opsmill-implement-ledger.md"
                previous = (
                    ledger.read_text()
                    if ledger.exists()
                    else f"Base commit: {state['base']}\n"
                )
                marker = "<!-- budgeted-implement ledger -->"
                prefix = previous.partition(marker)[0].rstrip()
                body = (
                    state_path.with_name("ledger.md").read_text().partition("\n\n")[2]
                )
                tmp = ledger.with_suffix(".tmp.md")
                tmp.write_text(f"{prefix}\n\n{marker}\n\n{body}")
                tmp.replace(ledger)

        if state["fingerprint"] != fingerprint:
            raise ValueError(
                "Task definitions changed since the checkpoint. Reconcile the task plan before resuming."
            )

        def event(kind, detail):
            state.setdefault("events", []).append(
                {"time": now(), "kind": kind, "detail": detail}
            )

        if resolve_block:
            if not state.get("blocked"):
                raise ValueError("No outstanding block to resolve")
            task_id = state.get("blocked_task")
            if task_id and next(t for t in tasks if t.id == task_id).checked:
                state["tasks"][task_id]["accepted"] = True
            elif task_id and len(state["tasks"][task_id]["attempts"]) >= MAX_ATTEMPTS:
                raise ValueError(
                    f"Finish {task_id} manually and check it in tasks.md before resolving the block"
                )
            event("human resolution", f"{state['blocked']}\n{resolve_block}")
            state.pop("blocked")
            state.pop("blocked_task", None)
            persist()
        if state.get("blocked"):
            raise RuntimeError(state["blocked"])
        for task in tasks:
            if task.id not in state["tasks"]:
                state["tasks"][task.id] = {"accepted": task.checked, "attempts": []}
        persist()

        def stop(reason, task_id=None):
            event("stop", reason)
            state["blocked_task"] = task_id
            state["blocked"] = reason
            persist()
            raise RuntimeError(reason)

        for phase in dict.fromkeys(t.phase for t in tasks):
            if phase in state["gates"]:
                continue
            phase_tasks = [t for t in tasks if t.phase == phase]
            print("PHASE", phase, flush=True)
            while True:
                for task in phase_tasks:
                    record = state["tasks"][task.id]
                    if record["accepted"] and record["attempts"]:
                        publish(spec, task)
                    while not record["accepted"]:
                        history = record["attempts"]
                        if history and "decision" not in history[-1]:
                            attempt = history[-1]
                            attempt.setdefault(
                                "report",
                                "Worker interrupted. Check the checkpoint and working diff.",
                            )
                        else:
                            if len(history) >= MAX_ATTEMPTS:
                                stop(
                                    f"{task.id}: five attempts exhausted. {record.get('guidance', '')}",
                                    task.id,
                                )
                            attempt = await work(
                                task,
                                history,
                                record,
                                spec,
                                directory,
                                worker,
                                worker_model,
                                context,
                                calls,
                                instructions,
                                persist,
                            )
                        checkpoint = directory / f"{task.id}-attempt-{len(history)}.md"
                        verdict = await supervise(
                            supervisor,
                            f"""Task {task.id} in {spec}, phase {phase}
{task.text}
Worker: {attempt["report"]}
Checkpoint: {checkpoint if checkpoint.exists() else "none"}
Prior recommendations: {[a["decision"]["reason"] for a in history[:-1] if "decision" in a]}
Current changes: {snapshot(state["base"])}
Accept only with concrete evidence for this task, including the expected failure for a red-test task.""",
                            directory,
                            ["accept", "retry", "human"],
                            supervisor_model,
                            attempt.setdefault("reviews", []),
                            persist,
                        )
                        attempt["decision"] = verdict
                        record["guidance"] = verdict["reason"]
                        record["accepted"] = verdict["decision"] == "accept"
                        persist()
                        print(f"DECISION {task.id} {verdict['decision']}", flush=True)
                        if verdict["decision"] == "human":
                            stop(f"{task.id}: {verdict['reason']}", task.id)
                        if record["accepted"]:
                            publish(spec, task)

                if phase_check:
                    checks = state.setdefault("phase_checks", {})
                    inputs = check_inputs()
                    evidence = {"command": phase_check, "inputs": inputs}
                    if inputs is None or checks.get(phase) != evidence:
                        print("PHASE CHECK", phase_check, flush=True)
                        check = subprocess.run(phase_check, check=False)
                        event(
                            "phase check",
                            f"{phase}: {phase_check!r}, exit {check.returncode}",
                        )
                        if check.returncode:
                            checks.pop(phase, None)
                            stop(
                                f"{phase}: shared check exited {check.returncode}. Fix it and resume."
                            )
                        checks[phase] = evidence
                        persist()
                brief = [
                    (t.id, t.text, state["tasks"][t.id].get("guidance"))
                    for t in phase_tasks
                ]
                gate = await supervise(
                    supervisor,
                    f"""Phase gate in {spec}: {phase}. Tasks and acceptance: {brief}
Shared check: {phase_check or "none configured"} (any configured check passed).
Test the assumption connecting these tasks. Inspect a relevant interaction, such as a late delivery,
an interrupted write, or whether the screenshots and walkthrough agree. Cite the evidence for the interaction.
Changes: {snapshot(state["base"])}
If a focused fix is needed return retry and its task_id. If accepted, summarize evidence.""",
                    directory,
                    ["accept", "retry", "human"],
                    supervisor_model,
                    state.setdefault("phase_reviews", []),
                    persist,
                )
                event(
                    "phase " + gate["decision"],
                    f"{phase} {gate.get('task_id') or ''}: {gate['reason']}",
                )
                if gate["decision"] == "human":
                    stop(f"{phase}: {gate['reason']}")
                if gate["decision"] == "accept":
                    state["gates"][phase] = gate
                    persist()
                    print("GATE accepted", phase, flush=True)
                    break
                if gate.get("task_id") not in [t.id for t in phase_tasks]:
                    stop(f"Invalid phase retry target: {gate.get('task_id')}")
                target = state["tasks"][gate["task_id"]]
                target.update(accepted=False, guidance=gate["reason"])
                persist()
                plan.write_text(
                    re.sub(
                        rf"(?m)^- \[[xX]\] {gate['task_id']} ",
                        f"- [ ] {gate['task_id']} ",
                        plan.read_text(),
                    )
                )
        print("Ledger:", state_path.with_name("ledger.md"))
        print(
            f"Accepted {len(tasks)} tasks across {len(state['gates'])} phase gates.",
            flush=True,
        )


def main():
    config_path = Path(".specify/budgeted-implement.json")
    config = json.loads(config_path.read_text()) if config_path.is_file() else {}
    if not isinstance(config, dict):
        raise ValueError("Expected a JSON object in .specify/budgeted-implement.json")
    if config.get("claude_mcp_config"):
        os.environ.setdefault("BUDGET_CLAUDE_MCP_CONFIG", config["claude_mcp_config"])
    for key, env in (
        ("supervisor_context", "BUDGET_SUPERVISOR_CONTEXT"),
        ("supervisor_tools", "BUDGET_SUPERVISOR_TOOLS"),
    ):
        if key in config:
            value = config[key]
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ValueError(f"{key} must be a positive whole number")
            os.environ.setdefault(env, str(value))
    parser = argparse.ArgumentParser()
    parser.add_argument("spec", type=Path)
    parser.add_argument(
        "--worker",
        choices=["claude", "codex"],
        default=os.getenv("BUDGET_WORKER", config.get("worker", "claude")),
    )
    parser.add_argument(
        "--supervisor",
        choices=["claude", "codex"],
        default=os.getenv("BUDGET_SUPERVISOR", config.get("supervisor", "codex")),
    )
    parser.add_argument("--context", type=int, default=config.get("context", 30000))
    parser.add_argument("--tools", type=int, default=config.get("tools", 30))
    parser.add_argument(
        "--instructions",
        type=Path,
        default=os.getenv("BUDGET_INSTRUCTIONS", config.get("instructions")),
    )
    parser.add_argument("--worker-model", default=config.get("worker_model"))
    parser.add_argument("--supervisor-model", default=config.get("supervisor_model"))
    parser.add_argument("--opsmill-ledger", action="store_true")
    parser.add_argument("--resolve-block", metavar="REASON")
    args = parser.parse_args()
    if {args.worker, args.supervisor} - {"claude", "codex"}:
        parser.error("Choose claude or codex for each role")
    check = config.get("phase_check")
    if check is not None and (
        not isinstance(check, list)
        or not check
        or not all(isinstance(s, str) and s for s in check)
    ):
        parser.error("phase_check must be a nonempty argument list")
    if not all(
        isinstance(n, int) and not isinstance(n, bool) for n in (args.context, args.tools)
    ):
        parser.error("context and tools must be whole numbers")
    if args.context < 2000 or args.tools < 1:
        parser.error("Use a budget of at least 2000 tokens and one tool")
    key = hashlib.sha256(str(args.spec.resolve()).encode()).hexdigest()[:16]
    directory = Path(".specify/budgeted-implement/runs", key).resolve()
    directory.parent.mkdir(parents=True, exist_ok=True)
    (directory.parent / ".gitignore").write_text("*\n")
    print("Run directory:", directory, flush=True)
    asyncio.run(
        run(
            args.spec,
            directory,
            args.worker,
            args.supervisor,
            args.context,
            args.tools,
            args.instructions.read_text() if args.instructions else "",
            worker_model=args.worker_model,
            supervisor_model=args.supervisor_model,
            phase_check=check,
            resolve_block=args.resolve_block,
            opsmill=args.opsmill_ledger,
        )
    )


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError, OSError) as exc:
        sys.exit(f"BLOCKED: {exc}")
