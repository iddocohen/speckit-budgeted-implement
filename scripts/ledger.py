"""Render local run evidence from the controller's structured state."""

from pathlib import Path


def render(path: Path, state: dict) -> None:
    lines = ["# Implementation ledger", "", f"Base commit: {state['base']}"]
    attempts = [a for task in state["tasks"].values() for a in task["attempts"]]
    reviews = [r for a in attempts for r in a.get("reviews", [])] + state.get(
        "phase_reviews", []
    )
    lines.extend(
        ["", f"Worker attempts: {len(attempts)}. Supervisor responses: {len(reviews)}."]
    )
    for role, samples in [("Worker", attempts), ("Supervisor", reviews)]:
        seconds = sum(s.get("elapsed_seconds", 0) for s in samples)
        tools = sum(s.get("metrics", s).get("tool_calls", 0) for s in samples)
        lines.append(f"{role} time: {seconds:.1f} s. Tool calls: {tools}.")
    for task_id, task in state["tasks"].items():
        status = "accepted" if task["accepted"] else "open"
        lines.extend(["", f"## Chunk: {task_id} ({status})"])
        for number, attempt in enumerate(task["attempts"], 1):
            verdict = attempt.get("decision", {})
            lines.extend(
                [
                    "",
                    f"### Attempt {number}: {verdict.get('decision', 'in progress')}",
                    "",
                ]
            )
            metrics = attempt.get("metrics", {})
            lines.append(
                f"Worker: {attempt['worker']} ({attempt.get('model') or 'CLI default'}). "
                f"Tool calls: {metrics.get('tool_calls', 'pending')}. "
                f"Context growth: {metrics.get('context_growth', 'pending')}."
            )
            for label, message in [
                ("Worker report", attempt.get("report")),
                ("Supervisor", verdict.get("reason")),
            ]:
                if message:
                    lines.extend(["", label, ""])
                    lines.extend("    " + line for line in message.splitlines())
    lines.extend(["", "## Phase decisions and human interventions"])
    for event in state.get("events", []):
        lines.extend(["", f"### {event['time']} {event['kind']}", ""])
        lines.extend("    " + line for line in event["detail"].splitlines())
    if state.get("blocked"):
        lines.extend(
            ["", "## Blocked", "", "    " + state["blocked"].replace("\n", "\n    ")]
        )
    tmp = path.with_suffix(".tmp.md")
    tmp.write_text("\n".join(lines) + "\n")
    tmp.replace(path)
