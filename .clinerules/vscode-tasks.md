# VS Code tasks

Work matching a VS Code task — build, test, restart, export, run the game,
open the panel, anything in `.vscode/tasks.json` — goes through that task's
own tool on the `vscode-tasks` MCP server. Call the tool directly, by name.
One tool per task: `nakama_test` runs "Nakama: Test", `godot_build` runs
"Godot: Build". The tool IS the task.

Before calling a build, test, or run task tool, call
`workspace_get_diagnostics` on the `blackbox` MCP server first and fix
what it reports (see `.clinerules/diagnostics.md`). `environment_run_doctor`
checks the environment setup, not code errors — code errors go to
`workspace_get_diagnostics`.

Area to tool — match the work to the area, call the tool of that area:

- Go code in `backend/` IS the Nakama server: RPCs (`healthcheck` and
  every RPC), match handlers, modules, all backend Go code. Test it with
  `nakama_test`. Rebuild the plugin and restart the server with
  `nakama_build_and_restart`. Build the plugin alone with
  `nakama_build_plugin`. Vendor the Go modules with `nakama_go_vendor`.
  Restart the server alone with `nakama_restart_server`. Read the live
  server logs with `docker_view_logs_nakama_db`. Open the web panel with
  `nakama_open_panel`.
- C# and Godot work in `client/sample-game` — scenes, scripts, shaders,
  the game itself: build with `godot_build`, test with `dotnet_test`,
  export with `godot_export_game`, open the editor with `godot_start`,
  run the game with profiling using `godot_run_game_and_profile_direct`,
  stop the profiler and convert the trace with
  `godot_stop_profiler_and_convert_trace`.
- Docs RAG in Qdrant (Godot docs, Nakama docs, the 20 pinned libraries):
  build the index with `docs_build_rag`.
- Agent skills and MCP servers: install them with
  `skills_and_mcp_servers_install` (skills from the lockfile, the MCP
  servers configuration, the code-review-graph index, and the Semble
  search warm-up).
- MCP servers: install their configuration with `mcp_install_servers`.
- First-time setup of the whole environment: run
  `environment_run_all_first_time_recommended_tasks`.
- Environment checks: run `environment_run_doctor`.
- Git: preview a clean with `git_simulate_clean`, clean with `git_clean`.
- Docker logs for the Nakama server or the database:
  `docker_view_logs_nakama_db`.
- .NET tools and profiler: `dotnet_restore_tools`,
  `dotnet_install_profiler`.
- Aseprite art in `client/sample-game/assets`: `aseprite_start`,
  `aseprite_install_languages`, `aseprite_install_tools`,
  `aseprite_fix_and_override_psd`.
- GDExtension native code in `client/gdextension`:
  `gdextension_initialize_submodules`,
  `gdextension_clean_and_build_with_scons`.
- Templates: `templates_instantiate`.
- Inochi Creator: `inochi_start`, `inochi_start_software_rendering`.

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
