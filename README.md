# Budgeted implementation for GitHub Spec Kit

Give one checklist task to a worker and have a second agent review the result. If the task is incomplete, the supervisor identifies what to keep, what to discard and the smallest next step. A task gets up to five worker attempts. At the end of each phase the supervisor checks how the tasks work together.

This extension runs on a vanilla GitHub Spec Kit project. Claude Code and Codex CLI can each fill either role. An optional overlay integrates the same runner with OpsMill Implement.

## Install

You need Git, Python 3.11 or later on Linux, macOS or WSL, and Spec Kit 1.5.1 or later. Install and sign in to the agent CLIs you choose. The default pairing uses both. The runner uses Python's standard library.

From the root of your initialized Spec Kit project, install the tagged release.

```sh
specify extension add budgeted-implement --from https://github.com/iddocohen/speckit-budgeted-implement/archive/refs/tags/v0.2.1.zip
```

Starting a new project? Initialize it with `specify init my-project --integration claude` or `--integration codex`. Make a Git commit before running the extension so it has a base for reviewing changes. [GitHub Spec Kit](https://github.com/github/spec-kit) · [Installing extensions](https://github.com/github/spec-kit/blob/main/extensions/README.md)

## Run your first task

1. Use the usual Spec Kit specify, plan and tasks commands. The extension reads the resulting feature directory. A task looks like `- [ ] T001 Add a greeting` under a `## Phase 1` heading. Existing checked tasks count as completed.
2. Run the installed **speckit-budgeted-implement-run** command or skill with the feature directory. You can also use the terminal command below directly.
3. Read the ledger path printed by the runner. Inspect the worktree and run your project's final checks before committing.

```sh
python3 .specify/extensions/budgeted-implement/scripts/runner.py specs/001-greeting
```

Use the same command with a different feature directory for the next task list. Each feature has its own saved state. To continue an interrupted run, use the same directory and working tree. Changing task IDs, descriptions or phase headings after a run starts requires reconciling the task plan. A second runner for the same feature is rejected. Run one feature at a time in each worktree.

## Choose agents and models

Claude works and Codex supervises by default. To reverse the roles, add `--worker codex --supervisor claude`. To use one provider for both roles, select it twice. The supervisor still gets a separate session. Omit a model to use the provider's configured default, or pass model IDs available on your account.

```sh
python3 .specify/extensions/budgeted-implement/scripts/runner.py specs/001-greeting \
  --worker codex --worker-model "$CODEX_MODEL" \
  --supervisor claude --supervisor-model "$CLAUDE_MODEL"
```

Set the two shell variables to your selected model IDs before running that example. To save project defaults, create `.specify/budgeted-implement.json`. Every key is optional. Command-line options override project defaults.

```json
{
  "worker": "claude",
  "supervisor": "codex",
  "phase_check": ["python3", "-m", "unittest", "discover", "-s", "tests"]
}
```

The same file accepts `worker_model`, `supervisor_model`, `instructions` (the path to a project-specific instruction file), and `context` and `tools` (the worker budget per attempt, as whole numbers). To supply instructions for just one run, use `--instructions path/to/instructions.md`. Point `claude_mcp_config` to an MCP configuration file if the Claude worker needs project tools.

## Budgets, checks and handoffs

- Short tasks start with up to 6,000 tokens of context growth. Other attempts use `--context` (default 30,000). `--tools` defaults to 30. A worker usually reads the repository's instructions and the task's files, edits code and runs tests in one attempt, and in a mid-size Python project that took 7,000 to 18,000 tokens of growth and 7 to 17 tool calls. Set `context` and `tools` in the project defaults to change both for every run of the project. The budget measures growth from the first observed input, including reported output. A tool result or model turn can cross the threshold. Tool-call limits still apply when a provider omits token usage.
- Workers make focused changes and run task-specific checks. At the budget threshold they receive a handoff instruction or lose further tool calls. The supervisor can accept the evidence, recommend a different approach, or request human help. It has a separate budget of 20,000 tokens of growth and 20 tool calls per review. Set `supervisor_context` and `supervisor_tools` in the configuration file, or `BUDGET_SUPERVISOR_CONTEXT` and `BUDGET_SUPERVISOR_TOOLS` in the environment, to change it. Claude as supervisor often needs more than 10 tool calls; with too few, its answer is cut off and the review counts as malformed.
- Set `phase_check` to an argument list for a shared local check. The runner executes it from the project root before phase review. On retry it reuses a passing result for that phase when the command and Git-visible file inputs match. Choose a deterministic check whose inputs live in the worktree. Checks depending on time, external services or ignored files need separate verification.
- The phase supervisor looks for an interaction the individual tasks could miss, such as a late delivery or a mismatch between a screenshot and its instructions. It may reopen a task within its five-attempt limit.
- A failed shared check or a human dependency stops the run. Resolve the cause and resume with `--resolve-block "what I changed and verified"`. To accept a task you finished manually, check its box first. After five attempts, manually complete and check the blocked task before resuming. The ledger records the intervention. A malformed supervisor response is retried once, then the runner exits. Rerunning reviews the saved work.

The agent processes use their own account, tools and filesystem permissions. Run in a trusted project with the access intended for the worker. Claude workers use edit-acceptance mode. Codex workers request workspace-write; supervisors use read-only tools or a read-only sandbox. Review and publishing workflows remain up to the project.

## Read the evidence

Each run writes under `.specify/budgeted-implement/runs/<feature-key>/`. The runner creates a Git ignore rule there. Standard Spec Kit task checkboxes update in the feature directory.

| File | Contents |
| --- | --- |
| `ledger.md` | Worker reports and supervisor reasons per attempt, phase decisions, human interventions, elapsed agent time and tool calls |
| `state.json` | Machine-readable attempts, role models, context growth, tool use, shared checks and phase reviews |
| `T001-attempt-1.md` | Worker checkpoint when the worker writes one before stopping |

To evaluate this experiment, start two worktrees at the same commit with the same task list, acceptance checks and worker model. Use ordinary Spec Kit implementation in one and this extension in the other. Compare defects found in the same independent review, active agent time, user interventions and provider usage. Count retries that changed the deliverable separately from retries that only repeated evidence. Use provider billing data to compare cost.

## Optional OpsMill integration

In a project that already has the `opsmill-implement` workflow, install the extension and add its overlay.

```sh
specify workflow overlay add .specify/extensions/budgeted-implement/overlay.yml
specify workflow resolve opsmill-implement
```

The overlay replaces the `chunks` step and mirrors the attempt ledger into the feature's `opsmill-implement-ledger.md`. It preserves the pre-existing ledger prefix. The remaining OpsMill workflow steps run as configured.

## Development

Clone this repository and run the offline tests.

```sh
python3 -m unittest discover -s tests
```

To try a local edit, use `specify extension add --dev /path/to/speckit-budgeted-implement` in a disposable Spec Kit project. Remove an installation with `specify extension remove budgeted-implement`.

[Apache License 2.0](LICENSE)
