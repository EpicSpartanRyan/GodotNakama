# VS Code tasks

Work matching a VS Code task — build, test, restart, export, run the game,
open the panel, anything in `.vscode/tasks.json` — goes through that task's
own tool on the `vscode-tasks` MCP server. Call the tool directly, by name.
One tool per task: `nakama_test` runs "Nakama: Test", `godot_build` runs
"Godot: Build". The tool IS the task.

- Pick the tool whose name matches the work. The server runs the baked
  command itself. The model sends the tool call; the command text stays
  on the server side.
- Pass inputs as the tool's own parameters. An omitted parameter uses its
  declared default. A parameter lacking a declared default returns an
  error: ask the user for the value in chat (`ask_question`) first, then
  call the tool again with it.
- "Nakama: Open Panel" is a command-type task: tell the user to open
  http://localhost:7351/#/ instead.
- Work outside every task goes through the terminal. For task work, reach
  for the task tool first.
