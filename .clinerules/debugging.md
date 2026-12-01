# Debugging

Debug logic errors with the `debugmcp` MCP server: it drives the VS Code debugger through DAP. Reach for it when diagnostics report a logic error, when a test fails, or when the user reports wrong behavior.

- Start a session with `start_debugging`, passing the entry file as `fileFullPath` and the project folder as `workingDirectory`.
- Set breakpoints with `add_breakpoint` at the suspect lines (add a `condition` to stop only on the failing case) and list them with `list_breakpoints`.
- Step through execution with `step_over`, `step_into`, and `step_out`; resume with `continue_execution` and interrupt a running program with `pause_execution`.
- Inspect state at a pause with `list_variable_names` and `get_variables_values`, and test a hypothesis with `evaluate_expression`.
- Check the session state with `get_debug_status` and read captured output with `get_debug_output`.
- Fix the code from what the debugger shows, then re-check with `workspace_get_diagnostics` and run the failing case again.
- Stop the session with `stop_debugging` when the investigation ends and clear breakpoints with `clear_all_breakpoints`.
