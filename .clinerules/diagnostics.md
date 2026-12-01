# Diagnostics first

Check the editor's diagnostics before running code, running tests, or building. Call `workspace_get_diagnostics` on the `blackbox` MCP server first and report file, line, and message for each issue.

- Call `workspace_get_diagnostics` before running code, running a test, building, or launching the game — the editor's language servers already know the errors, so read them there first.
- Scope the check with `file` for one file, or leave it out for the whole workspace. Filter with `severity`: `error` for errors only, `warning` for errors and warnings.
- Fix the reported errors first, then run the task, test, or build.
- After editing code, call `workspace_get_diagnostics` again on the edited files and confirm zero errors before running anything.
- When the user asks about errors in the code, call `workspace_get_diagnostics` and answer from its output.
