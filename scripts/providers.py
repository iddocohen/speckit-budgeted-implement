"""Stream provider events without persisting prompts, command output or credentials."""

import asyncio
import json
import os
import shlex
import signal
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

HANDOFF = "Budget reached. Stop using tools. Summarize completed work, evidence, and what remains now."


DECISION_SCHEMA = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "enum": ["accept", "retry", "human"]},
        "reason": {"type": "string"},
        "task_id": {"type": ["string", "null"]},
    },
    "required": ["decision", "reason", "task_id"],
    "additionalProperties": False,
}


@dataclass
class Budget:
    tokens: int
    tools: int
    baseline: int | None = None
    peak_growth: int = 0
    calls: int = 0

    def observe(self, input_tokens, output_tokens):
        if self.baseline is None:
            self.baseline = input_tokens
        self.peak_growth = max(
            self.peak_growth, input_tokens - self.baseline + output_tokens
        )

    @property
    def near_limit(self):
        return self.calls >= self.tools or self.peak_growth >= self.tokens - min(
            1500, self.tokens // 4
        )

    def metrics(self):
        return {
            "mode": "measured" if self.baseline is not None else "tool-limit",
            "context_growth": self.peak_growth,
            "initial_context": self.baseline,
            "tool_calls": self.calls,
        }


@asynccontextmanager
async def session(*args):
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
        limit=32 * 1024 * 1024,
    )
    try:
        yield proc
    finally:
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                await asyncio.wait_for(proc.wait(), 4)
            except TimeoutError:
                os.killpg(proc.pid, signal.SIGKILL)
                await proc.wait()
            except ProcessLookupError:
                pass


async def events(proc):
    async for line in proc.stdout:
        if line.strip():
            yield json.loads(line)


async def claude(prompt, budget, directory, readonly, model=None):
    marker = directory / "handoff"
    marker.unlink(missing_ok=True)
    guard = shlex.join([sys.executable, str(Path(__file__).resolve()), str(marker)])
    settings = {
        "hooks": {
            "PreToolUse": [
                {"matcher": "*", "hooks": [{"type": "command", "command": guard}]}
            ]
        }
    }
    toolset = "Read,Grep,Glob" if readonly else "Read,Grep,Glob,Edit,Write,Bash,Skill"
    options = ["--strict-mcp-config"]
    if model:
        options += ["--model", model]
    config = os.getenv("BUDGET_CLAUDE_MCP_CONFIG")
    if readonly:
        options += ["--json-schema", json.dumps(DECISION_SCHEMA)]
    if not readonly:
        options += ["--permission-mode", "acceptEdits"]
    if config and not readonly:
        options += ["--mcp-config", config]
    async with session(
        "claude",
        *options,
        "-p",
        "--verbose",
        "--no-session-persistence",
        "--output-format",
        "stream-json",
        "--max-turns",
        str(budget.tools + 3),
        "--tools",
        toolset,
        "--settings",
        json.dumps(settings),
        "--",
        prompt,
    ) as proc:
        proc.stdin.close()
        async for event in events(proc):
            if event.get("type") == "assistant":
                msg = event["message"]
                usage = msg.get("usage") or {}
                if "input_tokens" in usage:
                    inputs = sum(
                        usage.get(k, 0)
                        for k in (
                            "input_tokens",
                            "cache_read_input_tokens",
                            "cache_creation_input_tokens",
                        )
                    )
                    budget.observe(inputs, usage.get("output_tokens", 0))
                budget.calls += sum(
                    block.get("type") == "tool_use" for block in msg.get("content", [])
                )
                if budget.near_limit:
                    marker.touch()
            if event.get("type") == "result":
                if event.get("is_error") or event.get("subtype") != "success":
                    return "Provider stopped: " + str(event.get("subtype", "error"))
                if readonly and isinstance(event.get("structured_output"), dict):
                    return json.dumps(event["structured_output"])
                return str(event.get("result") or "")
    raise RuntimeError("Claude exited without a result")


async def codex(prompt, budget, directory, readonly, model=None):
    # The app server exposes last-request token usage and mid-turn steering.
    async with session("codex", "app-server", "--listen", "stdio://") as proc:

        def send(message):
            proc.stdin.write((json.dumps(message) + "\n").encode())

        send(
            {
                "id": 1,
                "method": "initialize",
                "params": {
                    "clientInfo": {
                        "name": "speckit-budgeted-implement",
                        "version": "0.2.1",
                    }
                },
            }
        )
        thread = turn = answer = None
        steered = False
        async for event in events(proc):
            method = event.get("method")
            params = event.get("params", {})
            seq = event.get("id")
            result = event.get("result", {})
            if "error" in event and seq is not None:
                raise RuntimeError(
                    f"Codex rejected request {seq}: {event['error'].get('code')}"
                )
            if method and seq is not None:
                # The experiment never accepts approval or elicitation on the user's behalf.
                send(
                    {
                        "id": seq,
                        "error": {
                            "code": -32601,
                            "message": "Interactive request unavailable",
                        },
                    }
                )
            elif seq == 1:
                send({"method": "initialized"})
                send(
                    {
                        "id": 2,
                        "method": "thread/start",
                        "params": {
                            "cwd": os.getcwd(),
                            "ephemeral": True,
                            **({"model": model} if model else {}),
                            "approvalPolicy": "never",
                            "sandbox": "read-only" if readonly else "workspace-write",
                        },
                    }
                )
            elif seq == 2:
                thread = result["thread"]["id"]
                request = {
                    "threadId": thread,
                    "input": [{"type": "text", "text": prompt}],
                }
                if readonly:
                    request["outputSchema"] = DECISION_SCHEMA
                send({"id": 3, "method": "turn/start", "params": request})
            elif seq == 3:
                turn = result["turn"]["id"]
            elif method == "thread/tokenUsage/updated":
                usage = params["tokenUsage"]["last"]
                budget.observe(usage["inputTokens"], usage["outputTokens"])
            elif method == "item/completed":
                item = params["item"]
                if item["type"] == "agentMessage":
                    answer = item.get("text", "")
                elif item["type"] in {
                    "commandExecution",
                    "fileChange",
                    "mcpToolCall",
                    "dynamicToolCall",
                    "webSearch",
                    "collabAgentToolCall",
                    "imageView",
                    "toolCall",
                }:
                    budget.calls += 1
            elif method == "turn/completed":
                if params["turn"]["status"] != "completed":
                    return "Provider stopped: " + params["turn"]["status"]
                return answer or ""
            if turn and budget.near_limit and not steered:
                send(
                    {
                        "id": 4,
                        "method": "turn/steer",
                        "params": {
                            "threadId": thread,
                            "expectedTurnId": turn,
                            "input": [
                                {
                                    "type": "text",
                                    "text": (
                                        "Stop using tools. Return your JSON decision now."
                                        if readonly
                                        else HANDOFF
                                    ),
                                }
                            ],
                        },
                    }
                )
                steered = True
            if steered and (
                budget.calls > budget.tools + 2
                or budget.peak_growth > budget.tokens + 2500
            ):
                return HANDOFF
    raise RuntimeError("Codex exited without a result")


async def ask(provider, prompt, budget, directory, readonly=False, model=None):
    adapter = {"claude": claude, "codex": codex}[provider]
    try:
        return await asyncio.wait_for(
            adapter(prompt, budget, directory, readonly, model), timeout=900
        )
    except TimeoutError:
        return "Provider timed out. Inspect the checkpoint and working diff."


if __name__ == "__main__":
    if Path(sys.argv[1]).exists():
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": HANDOFF,
                    }
                }
            )
        )
