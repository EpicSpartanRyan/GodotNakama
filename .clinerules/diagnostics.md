# Diagnostics first

`workspace_get_diagnostics` on the `blackbox` MCP server is the source for errors in the code. Call it whenever errors are in question, or before running code, running tests, or building, and report file, line, and message for each issue.

- When the user asks about errors in the code ("¿hay errores?", "revisa el código", "dime si hay algún error"), call `workspace_get_diagnostics` and answer from its output: diagnostics reports the editor's errors, text search only finds words in the code.
- Call `workspace_get_diagnostics` before running code, running tests, building, or launching the game — the editor's language servers already know the errors, so read them there first.
- Fix the reported errors first, then run the task, test, or build.
- After editing code, call `workspace_get_diagnostics` again on the edited files and confirm zero errors before running anything.
- Scope the check with `file` for one file, or leave it out for the whole workspace. Filter with `severity`: `error` for errors only, `warning` for errors and warnings.
