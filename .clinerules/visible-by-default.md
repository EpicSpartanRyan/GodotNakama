# Visible by default

Whenever the user asks to run, test, or check the sample game, show it:
launch the game in a visible window (`timeout 30 godot --quit-after 20`
from `client/sample-game`) or open the editor (`godot -e`). The user
should not have to ask for a visible window.

- A headless run (`godot --headless`) only checks for errors — it shows
  nothing. Use it only to check for errors, alongside a visible run, or
  when the user explicitly asks for headless.
- If a game instance is already running, do not launch another; tell the
  user to close it first.
- After the visible run, capture a screenshot of the running game with the
  godot-mcp runtime screenshot tool (`runtime_screenshot`) and show it in
  the reply, so the user can see the change in chat without hunting for
  the window.
