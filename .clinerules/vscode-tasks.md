# VS Code tasks

When the work matches a VS Code task — build, test, restart, export, run
the game, open the panel, or anything else in `.vscode/tasks.json` —
use that task's own tool on the `vscode-tasks` MCP server directly, by
name (one tool per task, e.g. `nakama_test` for "Nakama: Test",
`godot_build` for "Godot: Build"). There is no list step and no generic
run step — the tool IS the task.

- Pick the tool whose name matches the work. The server executes the
  baked command itself — the model never sees the command as text to
  retype, so it cannot paraphrase it.
- Pass inputs as the tool's parameters. An omitted parameter falls back
  to its declared default. A parameter with no default returns an
  error — ask the user for it in chat (`ask_question`) first, then call
  the tool again.
- Command-type tasks cannot run from a shell: for "Nakama: Open Panel",
  tell the user to open http://localhost:7351/#/ instead.
- The terminal stays allowed for work no task covers — the point is to
  prefer the task tools for task work, not to ban `run_commands`.
