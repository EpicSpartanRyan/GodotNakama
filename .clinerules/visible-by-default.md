# Visible by default

Run, test, or check the sample game in a visible window, every time the
user asks: launch the game (`timeout 30 godot --quit-after 20` from
`client/sample-game`) or open the editor (`godot -e`). Show the game
before the user asks for a window. Before launching the game or opening
the editor, call `workspace_get_diagnostics` on the `blackbox` MCP server
first and fix what it reports (see `.clinerules/diagnostics.md`).

- Reserve headless runs (`godot --headless`) for error checks: run one
  next to a visible run, or run one when the user asks for headless.
- A running game instance means one already open: tell the user to close
  it first, then launch.
- After the visible run, capture a screenshot of the running game with the
  godot-mcp runtime screenshot tool (`runtime_screenshot`) and show it in
  the reply, so the user sees the change in chat, right there.
