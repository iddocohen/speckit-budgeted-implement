---
description: Implement a prepared Spec Kit task list with a budgeted worker and an independent supervisor.
---

Use the feature directory supplied by the user, for example `specs/001-greeting`. If none was supplied, use the active Spec Kit feature directory when it is unambiguous. Confirm that it contains `tasks.md`.

From the project root, run `python3 .specify/extensions/budgeted-implement/scripts/runner.py <feature-directory>`, substituting the actual directory as one quoted argument. Pass through any explicit role, model or budget options. Let the controller update the checkboxes. Report its exit status and the local ledger path. If it stops for human input, show the recorded reason.
