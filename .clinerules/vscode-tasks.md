# VS Code tasks

When the work matches a VS Code task — build, test, restart, export, run
the game, open the panel, or anything else in `.vscode/tasks.json` —
use the `vscode-tasks` MCP server FIRST, before reinventing the wheel
with `run_commands`.

- First call `list_tasks` to find the task's exact label, its inputs
  (with defaults and options), and its dependsOn chain.
- Then call `run_task` with that exact label, passing input values as
  `inputs={id: value}` when the task needs them. The server executes
  the baked command itself — the model never sees the command as text
  to retype, so it cannot paraphrase it.
- An omitted input falls back to its declared default. An input with
  no default returns an error — ask the user for it in chat
  (`ask_question`) first, then call `run_task` again.
- Command-type tasks cannot run from a shell: for "Nakama: Open Panel",
  tell the user to open http://localhost:7351/#/ instead.
- The terminal stays allowed for work no task covers — the point is to
  prefer the MCP tools for task work, not to ban `run_commands`.
