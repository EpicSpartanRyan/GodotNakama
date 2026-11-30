# VS Code tasks

When the user asks to run a VS Code task — by its exact label or by area of
work (e.g. Nakama) — the `UserPromptSubmit` hook injects that task's exact
command, working directory, inputs and dependencies into this chat. An
exact task label wins over area matching: if the prompt names a task label
verbatim, only that task is injected.

- Ask the user for any missing `${input:}` values in chat (ask_question)
  before running. Offer the task's options and defaults as the choices.
- Run the exact command from the injected context with run_commands, from
  the stated working directory (cd there first). Run `dependsOn` tasks
  first, in order — read each dependency's exact command from its file in
  `.clinerules/hooks/tasks/` and run it the same way.
- Never retype, paraphrase or reconstruct a task command from memory. If
  the hook did not inject a task, read its file in
  `.clinerules/hooks/tasks/` directly.
- A `command`-type input (e.g. Nakama: Open Panel → `simpleBrowser.show`)
  is a VS Code command and cannot run from the terminal: tell the user to
  open the URL themselves.
- Background tasks (`isBackground`) keep running after launch: start them
  detached and do not wait for them to finish.
- The hook only injects context; it never runs a task. Hooks must be
  enabled in Cline settings and the hook files executable
  (`chmod +x .clinerules/hooks/UserPromptSubmit`).
