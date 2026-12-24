import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import runner
from providers import Budget


class ExperimentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        origin = os.getcwd()
        self.addCleanup(os.chdir, origin)
        os.chdir(tmp.name)
        self.spec = Path("specs/sample")
        self.spec.mkdir(parents=True)
        (self.spec / "tasks.md").write_text(
            "## Phase 1\n- [ ] T001 Change the value\n  Verify the result\n"
        )
        for args in [
            ["init", "-q"],
            ["add", "."],
            [
                "-c",
                "user.name=Tester",
                "-c",
                "user.email=t@example.org",
                "commit",
                "-qm",
                "test fixture",
            ],
        ]:
            subprocess.run(["git", *args], check=True)

    def simulate(self, decisions):
        responses = iter(decisions)

        async def fake(provider, prompt, budget, directory, readonly=False, model=None):
            if readonly:
                return json.dumps(
                    {
                        "decision": next(responses),
                        "reason": "Inspect the current value",
                        "task_id": "T001",
                    }
                )
            return "Observed the requested value"

        with patch.object(runner, "ask", fake):
            asyncio.run(
                runner.run(self.spec, Path("state"), "codex", "claude", 6000, 6)
            )

    def test_budget_counts_context_growth_and_falls_back_to_tool_limit(self):
        budget = Budget(6000, 6)
        budget.observe(20000, 50)
        self.assertFalse(budget.near_limit)
        budget.observe(24800, 50)
        self.assertTrue(budget.near_limit)
        budget = Budget(6000, 6)
        budget.calls = 6
        self.assertTrue(budget.near_limit)
        self.assertEqual(budget.metrics()["mode"], "tool-limit")

    def test_budget_defaults_come_from_project_config_and_flags_override(self):
        budgets = []

        async def capture(spec, directory, worker, supervisor, context, calls, *a, **k):
            budgets.append((context, calls))

        config = Path(".specify/budgeted-implement.json")
        config.parent.mkdir()
        with patch.object(runner, "run", capture):
            for settings, flags in [
                (None, []),
                ({"context": 40000, "tools": 20}, []),
                ({"context": 40000, "tools": 20}, ["--context", "50000"]),
            ]:
                if settings:
                    config.write_text(json.dumps(settings))
                with patch.object(sys, "argv", ["runner.py", str(self.spec), *flags]):
                    runner.main()
        self.assertEqual(budgets, [(30000, 30), (40000, 20), (50000, 20)])

    def test_retry_reopen_and_resume(self):
        self.simulate(["retry", "accept", "retry", "accept", "accept"])
        state = json.loads(Path("state/state.json").read_text())
        self.assertEqual(len(state["tasks"]["T001"]["attempts"]), 3)
        self.assertEqual(len(state["gates"]), 1)
        self.assertIn("[X] T001", (self.spec / "tasks.md").read_text())
        self.simulate([])

    def test_exhausted_budget_stops_and_survives_restart(self):
        with self.assertRaisesRegex(RuntimeError, "five attempts"):
            self.simulate(["retry"] * 5)
        with self.assertRaisesRegex(RuntimeError, "five attempts"):
            self.simulate([])
        self.assertIn("[ ] T001", (self.spec / "tasks.md").read_text())

    def test_human_dependency_stops_immediately(self):
        with self.assertRaises(RuntimeError):
            self.simulate(["human"])
        self.assertEqual(
            len(
                json.loads(Path("state/state.json").read_text())["tasks"]["T001"][
                    "attempts"
                ]
            ),
            1,
        )

    def test_role_models_phase_check_ledger_and_opsmill(self):
        calls = []
        check = [sys.executable, "-c", "pass"]
        ledger = self.spec / "opsmill-implement-ledger.md"
        ledger.write_text("Base commit: example\n")

        async def fake(provider, prompt, budget, directory, readonly=False, model=None):
            calls.append((provider, readonly, model))
            if readonly:
                return json.dumps(
                    {
                        "decision": "accept",
                        "reason": "Verified | task\nsecond line",
                        "task_id": "T001",
                    }
                )
            return "Completed | test\nsecond line"

        with patch.object(runner, "ask", fake):
            asyncio.run(
                runner.run(
                    self.spec,
                    Path("state"),
                    "claude",
                    "codex",
                    6000,
                    6,
                    worker_model="worker-model",
                    supervisor_model="review-model",
                    phase_check=check,
                    opsmill=True,
                )
            )
        self.assertEqual(
            calls,
            [
                ("claude", False, "worker-model"),
                ("codex", True, "review-model"),
                ("codex", True, "review-model"),
            ],
        )
        state = json.loads(Path("state/state.json").read_text())
        self.assertEqual(state["events"][0]["kind"], "phase check")
        self.assertEqual(len(state["phase_reviews"]), 1)
        self.assertIn("    Completed | test\n    second line", ledger.read_text())
        self.assertEqual(
            ledger.read_text().count("<!-- budgeted-implement ledger -->"), 1
        )

    def test_manual_resolution_preserves_attempt_history(self):
        with self.assertRaises(RuntimeError):
            self.simulate(["human"])
        plan = self.spec / "tasks.md"
        plan.write_text(plan.read_text().replace("[ ]", "[X]"))

        async def supervisor(
            provider, prompt, budget, directory, readonly=False, model=None
        ):
            self.assertTrue(readonly)
            return '{"decision":"accept","reason":"Verified the operator fix","task_id":null}'

        with patch.object(runner, "ask", supervisor):
            asyncio.run(
                runner.run(
                    self.spec,
                    Path("state"),
                    "codex",
                    "claude",
                    6000,
                    6,
                    resolve_block="Fixed by hand",
                )
            )
        state = json.loads(Path("state/state.json").read_text())
        self.assertEqual(len(state["tasks"]["T001"]["attempts"]), 1)
        self.assertIn("human resolution", [entry["kind"] for entry in state["events"]])

    def test_check_inputs_track_staged_unstaged_and_untracked_content(self):
        initial = runner.check_inputs()
        file = Path("example.txt")
        file.write_text("before")
        untracked = runner.check_inputs()
        file.write_text("after")
        self.assertNotEqual(untracked, runner.check_inputs())
        subprocess.run(["git", "add", "example.txt"], check=True)
        staged = runner.check_inputs()
        self.assertNotEqual(initial, staged)
        file.write_text("new edit")
        self.assertNotEqual(staged, runner.check_inputs())

    def test_bad_phase_response_resumes_without_repeating_check_or_worker(self):
        plan = self.spec / "tasks.md"
        plan.write_text(plan.read_text().replace("[ ]", "[X]"))
        directory = Path(".git/budget-test")
        args = (self.spec, directory, "codex", "claude", 6000, 6)
        check = [
            sys.executable,
            "-c",
            "from pathlib import Path; p=Path('.git/log-check'); p.open('a').write('x')",
        ]

        async def invalid(*args):
            return "invalid"

        with (
            patch.object(runner, "ask", invalid),
            self.assertRaisesRegex(RuntimeError, "no valid decision"),
        ):
            asyncio.run(runner.run(*args, phase_check=check))

        async def accept(*args):
            return '{"decision":"accept","reason":"Verified","task_id":null}'

        with patch.object(runner, "ask", accept):
            asyncio.run(runner.run(*args, phase_check=check))
        self.assertEqual(Path(".git/log-check").read_text(), "x")
        state = json.loads((directory / "state.json").read_text())
        self.assertEqual(len(state["phase_reviews"]), 3)
        self.assertEqual(state["tasks"]["T001"]["attempts"], [])

    def test_parser_keeps_criteria_and_rejects_duplicate_ids(self):
        text = (self.spec / "tasks.md").read_text()
        self.assertIn("Verify the result", runner.parse_tasks(text)[0].text)
        with self.assertRaises(ValueError):
            runner.parse_tasks(text + text)

    def test_supervisor_budget_defaults_and_overrides(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BUDGET_SUPERVISOR_CONTEXT", None)
            os.environ.pop("BUDGET_SUPERVISOR_TOOLS", None)
            budget = runner.supervisor_budget()
            self.assertEqual((budget.tokens, budget.tools), (20000, 20))
        with patch.dict(
            os.environ,
            {"BUDGET_SUPERVISOR_CONTEXT": "12000", "BUDGET_SUPERVISOR_TOOLS": "14"},
        ):
            budget = runner.supervisor_budget()
            self.assertEqual((budget.tokens, budget.tools), (12000, 14))

    def test_supervise_uses_the_supervisor_budget(self):
        seen = []

        async def capture(provider, prompt, budget, directory, readonly=False, model=None):
            seen.append((budget.tokens, budget.tools))
            return '{"decision":"accept","reason":"ok","task_id":"T001"}'

        with (
            patch.object(runner, "ask", capture),
            patch.dict(os.environ, {"BUDGET_SUPERVISOR_TOOLS": "25"}),
        ):
            asyncio.run(
                runner.supervise("claude", "q", Path("."), ["accept"], None, [], lambda: None)
            )
        self.assertEqual(seen, [(int(os.getenv("BUDGET_SUPERVISOR_CONTEXT", "20000")), 25)])
