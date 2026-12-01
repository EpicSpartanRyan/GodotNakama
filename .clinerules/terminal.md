# Terminal

The terminal MCP server is the only shell: Cline runs with the
built-in terminal disabled, so run every shell command through the
server's `terminal__shell` tool.

- Call `terminal__shell` for every shell command — builds, tests, git,
  docker, logs, file reads by shell, everything.
- Before running a build, test, or run command, call
  `workspace_get_diagnostics` on the `blackbox` MCP server first and fix
  what it reports (see `.clinerules/diagnostics.md`).
- When `terminal__shell` returns a result starting with `REDIRECT:`, call
  the MCP tool it names, with the arguments it names, and use that
  result as the outcome of the step.
- A REDIRECT result is an instruction: the command stayed unrun. Call
  the tool it names, and report the outcome from that tool's output.
- When `terminal__shell` returns command output, use that output directly
  — the command already ran.
- For shell work the gate leaves alone, `terminal__shell` runs it and
  returns the output — keep using `terminal__shell` for it too.
- File discovery goes to the code graph: when `terminal__shell` redirects
  an `ls -R`, `find`, `tree`, `fd`, `locate`, `rg --files` or
  `git ls-files` command, call `get_minimal_context_tool` on the
  `code-review-graph` MCP server with the `task` parameter describing
  what you are looking for. For a question about a specific symbol (who
  calls it, which tests cover it, what imports it), call
  `query_graph_tool` with `pattern` and `target` instead.
- Content search goes to Semble: when `terminal__shell` redirects a
  `grep` or `rg` command, call `search` on the `semble` MCP server with
  the question as `query` and the repo root as `repo`.
- A bare `ls`, a piped `grep` or `head` (filtering output, not reading a
  file), and a `find` with `-delete` or `-exec` are not redirected — the
  command already ran; use its output.
