# Terminal

The terminal MCP server is the only shell: Cline runs with the
built-in terminal disabled, so run every shell command through the
server's `run_command` tool.

- Call `run_command` for every shell command — builds, tests, git,
  docker, logs, file reads by shell, everything.
- When `run_command` returns a result starting with `REDIRECT:`, call
  the MCP tool it names, with the arguments it names, and use that
  result as the outcome of the step.
- When `run_command` returns command output, use that output directly
  — the command already ran.
- For shell work the gate leaves alone, `run_command` runs it and
  returns the output — keep using `run_command` for it too.
