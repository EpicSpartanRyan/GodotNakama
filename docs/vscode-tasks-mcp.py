#!/usr/bin/env python3
"""docs/vscode-tasks-mcp.py — MCP server exposing the repo's VS Code tasks.

One MCP tool per task (39 tools, the godot-mcp pattern): each tool is
one VS Code task, named after its label, and runs that task's exact
baked command. There are no generic tools — no list, no run-by-label.
The model picks the tool whose name matches the work, instead of
needing to look a label up first.

The task registry below is HARDCODED, hand-written from
`.vscode/tasks.json` — the server never reads tasks.json at runtime, so
what Cline gets is exactly what this file says. If tasks.json changes,
update the registry here to match (the registry is the single source of
truth for this server; there is no runtime sync or generator).

The model NEVER sees a task command as text to retype: it calls the
task's own tool (passing input values as parameters), and this server
executes the baked command. Only commands from this registry ever run —
the model cannot pass an arbitrary command. Input values are
shell-quoted (shell tasks) or passed as argv (process tasks), so a value
cannot break out of the command. An omitted input falls back to its
declared default, baked into the registry; only an input with no
default errors out, telling Cline to ask the user in chat first.

Runs over stdio under the RAG venv python (same as docs-rag):

    /home/ubuntu/.godotnakama-rag/venv/bin/python docs/vscode-tasks-mcp.py

Build, test, and run tools enforce two gates before running: the
diagnostics gate asks the Blackbox MCP server for error-severity
diagnostics and refuses to run when the editor reports any (see
_diagnostics_gate), and the Semgrep gate scans the repo's code with
semgrep_scan on the Semgrep MCP server and refuses to run when it
reports ERROR-severity findings (see _semgrep_gate). Rules and
descriptions never enforced this, so the checks live in the tool
itself, where the model cannot skip them.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from typing import Annotated, Literal, Optional

from pydantic import Field

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as MCPServer

REPO_ROOT = Path(__file__).resolve().parent.parent
# Per-command timeout for normal (foreground) tasks. Long tasks such as
# "Docs: Build RAG" need minutes; most tasks finish in seconds.
COMMAND_TIMEOUT_SECONDS = 1800
# Streaming tasks (docker logs -f) never exit: capture this many seconds
# of output, then stop and return what was captured.
STREAM_CAPTURE_SECONDS = 15
# Cap on the text returned per task, so one verbose task cannot flood
# the model's context.
OUTPUT_MAX_CHARS = 20000

mcp = MCPServer(
    "godotnakama-vscode-tasks",
    instructions="VS Code tasks for the GodotNakama repo. Build, test, and run tools check the editor's diagnostics with workspace_get_diagnostics on the blackbox MCP server and the repo for ERROR-severity findings with semgrep_scan on the semgrep MCP server before running, and refuse to run if either check reports errors. Test runs do not compile the whole codebase, so errors outside the tested packages pass silently without these checks.",
)

# Input definitions, hand-written from the "inputs" section of
# .vscode/tasks.json. "default" is the value a tool uses when the
# caller omits the parameter; an input with no default is required.
INPUTS = {
    "asepriteProjectSelect": {
        "type": "pickString",
        "description": "Select the working directory for Aseprite:",
        "default": "client/sample-game/assets",
        "options": [
            {"label": "client/sample-game/assets", "value": "client/sample-game/assets"},
            {"label": "Workspace root", "value": "."},
        ],
    },
    "psdFilePath": {
        "type": "promptString",
        "description": "Path of PSD file to repair (eg: assets/personaje.psd)",
        "default": "assets/",
    },
    "godotExportPlatform": {
        "type": "pickString",
        "description": "Select export platform:",
        "default": "Windows Desktop",
        "options": [
            {"label": "Windows Desktop", "value": "Windows Desktop"},
            {"label": "Linux", "value": "Linux"},
            {"label": "macOS", "value": "macOS"},
            {"label": "All (Build all platforms)", "value": "All"},
        ],
    },
    "godotProjectSelect": {
        "type": "pickString",
        "description": "Select the Godot project to open:",
        "default": "client/sample-game",
        "options": [
            {"label": "client/sample-game", "value": "client/sample-game"},
            {"label": "Workspace root (No --path)", "value": ""},
        ],
    },
    "pluginNameInput": {
        "type": "promptString",
        "description": "Name of compiled plugin (without .so)",
        "default": "backend",
    },
    "serviceLogSelect": {
        "type": "pickString",
        "description": "Select the service to view its real-time logs:",
        "default": "nakama",
        "options": [
            {"label": "Nakama Server (Game Backend)", "value": "nakama"},
            {"label": "PostgreSQL (Database)", "value": "postgres"},
            {"label": "All services", "value": ""},
        ],
    },
    "logHighlight": {
        "type": "promptString",
        "description": "Text to highlight in blue color:",
        "default": "go-project/main.go5",
    },
    "traceFormatSelect": {
        "type": "pickString",
        "description": "Select trace conversion format (Default: Speedscope):",
        "default": "Chromium",
        "options": [
            {"label": "Chromium (chrome://tracing / Perfetto UI)", "value": "Chromium"},
            {"label": "Speedscope (JSON - speedscope.app / VS Code)", "value": "Speedscope"},
            {"label": "NetTrace (Re-export / Keep nettrace)", "value": "NetTrace"},
            {"label": "None (Keep raw .nettrace binary only)", "value": "none"},
        ],
    },
    "openNakamaPanel": {
        "type": "command",
        "label": "Open Nakama Web Panel",
        "command": "simpleBrowser.show",
        "args": ["http://localhost:7351/#/"],
    },
}

# Task registry, hand-written from .vscode/tasks.json. One entry per task.
# Fields: label, type ("shell" or "process"), command (shell: the full
# command string; process: the executable), args (process, or the rare
# shell task with args), cwd (repo-relative, None = repo root), env
# (extra environment variables), depends_on (labels, in order), inputs
# (input ids referenced by the command/args), mode:
#   "run" (default) — wait for the command, return output + exit code.
#   "background" — isBackground in tasks.json: start detached, return
#     immediately with the PID; the process keeps running.
#   "launch" — opens a GUI app (Godot editor, Aseprite, Inochi): start
#     detached and return immediately, as "background".
#   "streaming" — never exits on its own (docker logs -f): capture
#     STREAM_CAPTURE_SECONDS of output, then stop.
#   "interactive" — reads an answer from the terminal: refuse with a
#     message instead of hanging.
#   "manual" — the task is a VS Code command, not a shell command:
#     return the manual step instead of running anything.
TASKS = [
    {
        "label": "Environment: Run all first time recommended tasks",
        "type": "shell",
        "command": r"""echo 'Environment setup completed successfully.'""",
        "cwd": None,
        "depends_on": [
            "Skills and MCP Servers: Install",
            "Atuin: Install",
            "Docs: Build RAG",
            ".NET: Restore Tools",
            ".NET: Install Profiler",
            "Templates: Instantiate",
            "Aseprite: Install Languages",
            "Aseprite: Install Tools",
            "Godot: Install Export Templates",
            "Godot: Install Addons",
            "Godot: Build",
            "Godot: Export Game",
            "Nakama: Build & Restart",
            "Nakama: Open Panel",
            "Environment: Run Doctor",
        ],
        "inputs": [],
    },
    {
        "label": "Skills and MCP Servers: Install",
        "type": "shell",
        "command": r"""set -Eeuo pipefail; npx skills install; uvx code-review-graph build; uvx --from "semble[mcp]" semble search "healthcheck" .""",
        "cwd": None,
        "depends_on": ["MCP: Install Servers"],
        "inputs": [],
    },
    {
        "label": "Atuin: Install",
        "type": "shell",
        "command": r"""set -Eeuo pipefail; ATUIN_BIN="$HOME/.atuin/bin/atuin"; if [[ ! -x "$ATUIN_BIN" ]]; then curl --proto '=https' --tlsv1.2 -LsSf https://setup.atuin.sh | sh -s -- --non-interactive --sync off; fi; "$ATUIN_BIN" setup --yes --sync off; "$ATUIN_BIN" daemon status; echo 'Atuin is ready. Open a new terminal for Ctrl-R history search; Cline loads the atuin MCP server from cline_mcp_settings.json (refresh the MCP panel if it does not appear).'""",
        "cwd": None,
        "depends_on": [],
        "inputs": [],
    },
    {
        "label": "Docs: Build RAG",
        "type": "shell",
        "command": r"""bash ${workspaceFolder}/docs/build-rag.sh""",
        "cwd": None,
        "depends_on": [],
        "inputs": [],
    },
    {
        "label": "MCP: Install Servers",
        "type": "shell",
        "command": r"""set -Eeuo pipefail; src="${workspaceFolder}/.vscode/cline_mcp_settings.json"; dest="$HOME/.cline/data/settings/cline_mcp_settings.json"; mkdir -p "$(dirname "$dest")"; if [[ -e "$dest" ]]; then echo 'cline_mcp_settings.json already exists, skipping (merge manually if needed).'; else cp -- "$src" "$dest"; echo 'Installed cline_mcp_settings.json. If godot-mcp does not appear in Cline, refresh the MCP panel.'; fi""",
        "cwd": None,
        "depends_on": [],
        "inputs": [],
    },
    {
        "label": "Environment: Run Doctor",
        "type": "shell",
        "command": r"""set -o pipefail; mkdir -p logs; log_file="logs/doctor-$(date +%Y%m%d-%H%M%S).log"; ./doctor.sh --verbose 2>&1 | tee "$log_file"; pipeline_status=("${PIPESTATUS[@]}"); sed -i 's/\x1B\[[0-9;]*[mK]//g' "$log_file"; if (( pipeline_status[0] != 0 )); then exit "${pipeline_status[0]}"; elif (( pipeline_status[1] != 0 )); then echo 'ERROR: Failed to write the doctor log.' >&2; exit "${pipeline_status[1]}"; fi; printf 'Doctor output saved to %s\n' "$log_file""" + '"',
        "cwd": None,
        "depends_on": [],
        "inputs": [],
    },
    {
        "label": ".NET: Restore Tools",
        "type": "shell",
        "command": r"""dotnet tool restore""",
        "cwd": None,
        "depends_on": [],
        "inputs": [],
    },
    {
        "label": ".NET: Install Profiler",
        "type": "shell",
        "command": r"""set -o pipefail; if dotnet tool list --global | grep -Eq '^[[:space:]]*dotnet-trace[[:space:]]'; then echo 'dotnet-trace is already installed globally.'; else dotnet tool install --global dotnet-trace; fi""",
        "cwd": None,
        "depends_on": [],
        "inputs": [],
    },
    {
        "label": "Aseprite: Start",
        "type": "shell",
        "command": r"""DIR="${workspaceFolder}/${input:asepriteProjectSelect}"; mkdir -p ~/.config/aseprite && touch ~/.config/aseprite/aseprite.ini && if grep -q 'current_folder' ~/.config/aseprite/aseprite.ini; then sed -i "s|^current_folder = .*|current_folder = $DIR|" ~/.config/aseprite/aseprite.ini; else echo -e "\n[file_selector]\ncurrent_folder = $DIR" >> ~/.config/aseprite/aseprite.ini; fi; cd "$DIR" && aseprite""",
        "cwd": None,
        "depends_on": [],
        "inputs": ["asepriteProjectSelect"],
        "mode": "launch",
    },
    {
        "label": "Aseprite: Install Languages",
        "type": "shell",
        "command": r"""bash "${workspaceFolder}/.vscode/scripts/install-aseprite-assets.sh" languages "${workspaceFolder}/aseprite-languages.txt""" + '"',
        "cwd": None,
        "depends_on": [],
        "inputs": [],
    },
    {
        "label": "Aseprite: Install Tools",
        "type": "shell",
        "command": r"""bash "${workspaceFolder}/.vscode/scripts/install-aseprite-assets.sh" tools "${workspaceFolder}/aseprite-tools.txt""" + '"',
        "cwd": None,
        "depends_on": [],
        "inputs": [],
    },
    {
        "label": "Aseprite: Fix and Override PSD",
        "type": "shell",
        "command": r"""gimp -i -b '(let* ((image (car (gimp-file-load RUN-NONINTERACTIVE "${input:psdFilePath}" "${input:psdFilePath}"))) (layers (gimp-image-get-layers image))) (if (> (car layers) 0) (gimp-file-save RUN-NONINTERACTIVE image (aref (cadr layers) 0) "${input:psdFilePath}" "${input:psdFilePath}")) (gimp-image-delete image))' -b '(gimp-quit 0)'""",
        "cwd": "client/sample-game",
        "depends_on": [],
        "inputs": ["psdFilePath"],
    },
    {
        "label": "Inochi: Start",
        "type": "shell",
        "command": r"""export SDL_VIDEODRIVER=x11; export XDG_STATE_HOME="${HOME}/.local/state"; mkdir -p "$XDG_STATE_HOME"; dbus-launch /opt/inochi-creator/inochi-creator""",
        "cwd": None,
        "depends_on": [],
        "inputs": [],
        "mode": "launch",
    },
    {
        "label": "Inochi: Start (Software Rendering)",
        "type": "shell",
        "command": r"""mkdir -p /tmp/inochi-state && dbus-run-session -- env GALLIUM_DRIVER=llvmpipe LIBGL_ALWAYS_SOFTWARE=1 SDL_VIDEODRIVER=x11 XDG_STATE_HOME=/tmp/inochi-state /opt/inochi-creator/inochi-creator""",
        "cwd": None,
        "depends_on": [],
        "inputs": [],
        "mode": "launch",
    },
    {
        "label": "Docker: View Logs (Nakama / DB)",
        "type": "shell",
        "command": r"""set -o pipefail; service='${input:serviceLogSelect}'; if [[ -n "$service" ]]; then docker logs -f --tail 100 "$service" 2>&1; else project="$(docker inspect -f '{{ index .Config.Labels "com.docker.compose.project" }}' nakama 2>/dev/null)"; if [[ -z "$project" || "$project" == "<no value>" ]]; then echo 'ERROR: Cannot determine the container project.' >&2; exit 1; fi; docker ps --filter "label=com.docker.compose.project=$project" --format '{{.Names}}' | xargs -r -P 0 -I{} sh -c 'docker logs -f --tail 100 "$1" 2>&1 | sed -u "s/^/[$1] /"' _ {}; fi | GREP_COLORS='mt=01;36' grep --color=always -E '${input:logHighlight}|$'""",
        "cwd": None,
        "depends_on": [],
        "inputs": ["serviceLogSelect", "logHighlight"],
        "mode": "streaming",
    },
    {
        "label": "Git: Simulate Clean",
        "type": "shell",
        "command": r"""git clean -ndx -e .secrets -e .vscode/vscode-kanban.json -e nakama/my-config.yml -e client/sample-game/src/config/Secrets.cs""",
        "cwd": None,
        "depends_on": [],
        "inputs": [],
    },
    {
        "label": "Git: Clean",
        "type": "shell",
        "command": r"""printf 'Continue cleanup? [\033[32myes\033[0m/\033[31mno\033[0m] (default: \033[31mno\033[0m): '; read -r answer; if [ "$answer" != "yes" ]; then printf '\033[31mCleanup cancelled.\033[0m\n'; exit 0; fi; git clean -fdx -e .secrets -e .vscode/vscode-kanban.json -e nakama/my-config.yml -e client/sample-game/src/config/Secrets.cs""",
        "cwd": None,
        "depends_on": ["Git: Simulate Clean"],
        "inputs": [],
        "mode": "interactive",
    },
    {
        "label": "Godot: Build",
        "type": "process",
        "command": "dotnet",
        "args": ["build", "Sample-Game.csproj"],
        "cwd": "client/sample-game",
        "depends_on": [],
        "inputs": [],
    },
    {
        "label": "GDExtension: Initialize Submodules",
        "type": "process",
        "command": "git",
        "args": ["submodule", "update", "--init", "--recursive"],
        "cwd": None,
        "depends_on": [],
        "inputs": [],
    },
    {
        "label": "GDExtension: Clean and Build with SCons",
        "type": "shell",
        "command": r"""scons -c && scons -Q""",
        "cwd": "client/gdextension",
        "depends_on": [],
        "inputs": [],
    },
    {
        "label": ".NET: Test",
        "type": "process",
        "command": "dotnet",
        "args": ["test", "${workspaceFolder}/client/sample-game.Tests/Sample-Game.Tests.csproj"],
        "cwd": None,
        "depends_on": [],
        "inputs": [],
    },
    {
        "label": "Godot: Export Game",
        "type": "shell",
        "command": r"""set -Eeuo pipefail; target="${input:godotExportPlatform}"; mkdir -p builds/windows builds/linux builds/macos; if [[ "$target" == "All" ]]; then for platform in "Windows Desktop" Linux macOS; do godot --headless --export-release "$platform"; done; else godot --headless --export-release "$target"; fi""",
        "cwd": "client/sample-game",
        "depends_on": [],
        "inputs": ["godotExportPlatform"],
    },
    {
        "label": "Godot: Fix game input",
        "type": "shell",
        "command": r"""set -Eeuo pipefail; settings="$HOME/.config/godot/editor_settings-4.7.tres"; if [[ ! -f "$settings" ]]; then echo "ERROR: Godot editor settings not found: $settings" >&2; exit 1; fi; if ! grep -q '^run/window_placement/game_embed_mode = ' "$settings"; then echo 'ERROR: game_embed_mode setting not found in Godot editor settings.' >&2; exit 1; fi; sed -i 's|^run/window_placement/game_embed_mode = .*|run/window_placement/game_embed_mode = -1|' "$settings"; echo 'Godot game input setting is fixed.'""",
        "cwd": None,
        "depends_on": [],
        "inputs": [],
    },
    {
        "label": "Godot: Install Addons",
        "type": "shell",
        "command": r"""set -Eeuo pipefail; godot --headless -s plug.gd install debug""",
        "cwd": "client/sample-game",
        "depends_on": [],
        "inputs": [],
    },
    {
        "label": "Godot: Install Export Templates",
        "type": "shell",
        "command": r"""bash "${workspaceFolder}/.vscode/scripts/install-godot-export-templates.sh" "${workspaceFolder}""" + '"',
        "cwd": None,
        "depends_on": [],
        "inputs": [],
    },
    {
        "label": "Godot: Start",
        "type": "shell",
        "command": r"""P="${input:godotProjectSelect}"; godot -e ${P:+"--path" "$P"}""",
        "cwd": None,
        "depends_on": [],
        "inputs": ["godotProjectSelect"],
        "mode": "launch",
    },
    {
        "label": "Godot: Start (Wayland)",
        "type": "shell",
        "command": r"""P="${input:godotProjectSelect}"; godot --display-driver wayland -e ${P:+"--path" "$P"}""",
        "cwd": None,
        "depends_on": [],
        "inputs": ["godotProjectSelect"],
        "mode": "launch",
    },
    {
        "label": "Godot: Start Profiler Server",
        "type": "process",
        "command": "bash",
        "args": ["${workspaceFolder}/.vscode/scripts/start-godot-profiler.sh", "${workspaceFolder}/client/sample-game"],
        "cwd": "client/sample-game",
        "depends_on": ["Godot: Build"],
        "inputs": [],
        "mode": "background",
    },
    {
        "label": "Godot: Run Game & Profile (direct)",
        "type": "shell",
        "command": r"""godot --path "${workspaceFolder}/client/sample-game" --verbose --debug""",
        "cwd": "client/sample-game",
        "env": {"DOTNET_DiagnosticPorts": "/tmp/godot-diag,nosuspend", "COMPlus_ForceEnc": "1"},
        "depends_on": ["Godot: Start Profiler Server"],
        "inputs": [],
        "mode": "background",
    },
    {
        "label": "Godot: Run Game & Profile (direct / Wayland)",
        "type": "shell",
        "command": r"""godot --display-driver wayland --path "${workspaceFolder}/client/sample-game" --verbose --debug""",
        "cwd": "client/sample-game",
        "env": {"DOTNET_DiagnosticPorts": "/tmp/godot-diag,nosuspend", "COMPlus_ForceEnc": "1"},
        "depends_on": ["Godot: Start Profiler Server"],
        "inputs": [],
        "mode": "background",
    },
    {
        "label": "Godot: Stop all processes",
        "type": "shell",
        "command": r"""ps -eo pid=,comm= | awk 'tolower($2) ~ /^godot/ {print $1}' | xargs -r kill -TERM""",
        "cwd": None,
        "depends_on": [],
        "inputs": [],
    },
    {
        "label": "Godot: Stop Profiler & Convert Trace",
        "type": "process",
        "command": "bash",
        "args": ["${workspaceFolder}/.vscode/scripts/stop-godot-profiler.sh", "${workspaceFolder}/client/sample-game", "${input:traceFormatSelect}"],
        "cwd": "client/sample-game",
        "depends_on": [],
        "inputs": ["traceFormatSelect"],
    },
    {
        "label": "Nakama: Go Vendor",
        "type": "shell",
        "command": r"""go mod vendor""",
        "cwd": "backend",
        "depends_on": [],
        "inputs": [],
    },
    {
        "label": "Nakama: Test",
        "type": "process",
        "command": "go",
        "args": ["test", "-v", "-count=1", "--mod=vendor", "./..."],
        "cwd": "backend",
        "depends_on": [],
        "inputs": [],
    },
    {
        "label": "Nakama: Build Plugin",
        "type": "process",
        "command": "bash",
        "args": ["${workspaceFolder}/.vscode/scripts/build-nakama-plugin.sh", "${input:pluginNameInput}", "${workspaceFolder}"],
        "cwd": None,
        "depends_on": [],
        "inputs": ["pluginNameInput"],
    },
    {
        "label": "Nakama: Build & Restart",
        "type": "shell",
        "command": r"""echo 'Nakama plugin built and server restart completed. Use Docker: View Logs to follow server output.'""",
        "cwd": None,
        "depends_on": ["Nakama: Go Vendor", "Nakama: Build Plugin", "Nakama: Restart Server"],
        "inputs": [],
    },
    {
        "label": "Nakama: Restart Server",
        "type": "shell",
        "command": r"""docker restart nakama""",
        "cwd": None,
        "depends_on": [],
        "inputs": [],
    },
    {
        "label": "Nakama: Open Panel",
        "type": "shell",
        "command": "echo",
        "args": ["Done. ${input:openNakamaPanel}"],
        "cwd": None,
        "depends_on": [],
        "inputs": ["openNakamaPanel"],
        "mode": "manual",
    },
    {
        "label": "Templates: Instantiate",
        "type": "shell",
        "command": r"""set -Eeuo pipefail; created=0; while IFS= read -r -d '' template; do destination="${template%.template}"; if [[ ! -e "$destination" ]]; then cp -- "$template" "$destination"; printf 'Created: %s\n' "$destination"; ((created += 1)); fi; done < <(find . -type f -name '*.template' -print0); if (( created == 0 )); then echo 'All template files are already instantiated.'; else printf 'Instantiated %s template file(s).\n' "$created"; fi""",
        "cwd": None,
        "depends_on": [],
        "inputs": [],
    },
]

_TASKS_BY_LABEL = {t["label"]: t for t in TASKS}

_INPUT_RE = re.compile(r"\$\{input:([^}]+)\}")
_WORKSPACE_RE = re.compile(r"\$\{workspaceFolder\}")


def _task_cwd(task):
    """Working directory for a task, resolved against the repo root."""
    cwd = task.get("cwd")
    return REPO_ROOT if cwd is None else REPO_ROOT / cwd


def _substitute(text, values, quote):
    """Replace ${workspaceFolder} and ${input:id} in one string.

    Shell tasks get shlex.quote() around input values so a value cannot
    break out of the command; process tasks pass argv directly, so no
    quoting is needed there. ${workspaceFolder} is always the repo root.
    Other $ expansions ($HOME, ${P:+...}) are left for bash.
    """
    text = _WORKSPACE_RE.sub(str(REPO_ROOT), text)

    def _repl(m):
        value = values[m.group(1)]
        return shlex.quote(value) if quote else value

    return _INPUT_RE.sub(_repl, text)


def _resolve_inputs(task, inputs):
    """Resolve a task's inputs. Returns (values, notes, error).

    A caller-supplied value wins; an omitted input falls back to its
    declared default from the registry. An input with no default and no
    supplied value is an error: the reply tells Cline to ask the user
    in chat (ask_question) first and call the tool again.
    """
    values = {}
    notes = []
    inputs = inputs or {}
    for input_id in task.get("inputs", []):
        spec = INPUTS[input_id]
        if spec["type"] == "command":
            continue  # a VS Code command, not a value — see "manual" mode
        if input_id in inputs and inputs[input_id] is not None:
            value = str(inputs[input_id])
            if spec["type"] == "pickString":
                allowed = [o["value"] for o in spec.get("options", [])]
                if allowed and value not in allowed:
                    return None, [], (
                        f"ERROR: input {input_id!r} must be one of "
                        f"{allowed} (got {value!r}). Ask the user to pick "
                        "one in chat (ask_question) and call the tool again."
                    )
            values[input_id] = value
        elif spec.get("default") is not None:
            values[input_id] = spec["default"]
            notes.append(
                f"input {input_id!r} not given — using default "
                f"{spec['default']!r}."
            )
        else:
            return None, [], (
                f"ERROR: task {task['label']!r} needs input {input_id!r} "
                f"({spec.get('description', '')}) and it has no default. "
                "Ask the user for the value in chat (ask_question) first, "
                "then call the tool again with the parameter."
            )
    return values, notes, None


def _truncate(text):
    if len(text) > OUTPUT_MAX_CHARS:
        return (
            text[:OUTPUT_MAX_CHARS]
            + f"\n[... output truncated at {OUTPUT_MAX_CHARS} chars ...]"
        )
    return text


def _format_result(label, argv, cwd, returncode, stdout, stderr):
    lines = [f"[{label}] exit {returncode} (cwd {cwd})"]
    if stdout:
        lines.append("--- stdout ---")
        lines.append(stdout)
    if stderr:
        lines.append("--- stderr ---")
        lines.append(stderr)
    return _truncate("\n".join(lines))


def _execute(task, values):
    """Run one task's own command. Returns (ok, manual, text)."""
    label = task["label"]
    mode = task.get("mode", "run")
    cwd = _task_cwd(task)
    env = dict(os.environ)
    for key, val in task.get("env", {}).items():
        env[key] = _substitute(val, values, quote=False)
    if mode == "interactive":
        return (False, False,
                f"Task {label!r} is interactive: its command reads an "
                "answer from the terminal, so it cannot run unattended "
                "through this server. Ask the user in chat whether to proceed; "
                "if yes, run it from VS Code (Terminal > Run Task) instead.")
    if mode == "manual":
        spec = INPUTS[task["inputs"][0]]
        url = spec["args"][0]
        return (True, True,
                f"MANUAL STEP: task {label!r} opens the Nakama web panel "
                f"via the VS Code command {spec['command']}, which cannot "
                f"run from a shell. Open {url} in the browser.")
    if task["type"] == "shell":
        command = _substitute(task["command"], values, quote=True)
        extra = " ".join(
            _substitute(a, values, quote=True) for a in task.get("args", [])
        )
        argv = ["bash", "-c", command + (" " + extra if extra else "")]
    else:  # process: executable + argv, no shell, no quoting
        argv = [_substitute(task["command"], values, quote=False)]
        argv += [_substitute(a, values, quote=False)
                 for a in task.get("args", [])]
    if mode in ("background", "launch"):
        try:
            proc = subprocess.Popen(
                argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as e:
            return (False, False, f"[{label}] could not start: {e}")
        what = "background task" if mode == "background" else "app"
        return (True, False,
                f"[{label}] started as a {what} (PID {proc.pid}); it keeps "
                "running after this call returns.")
    if mode == "streaming":
        try:
            proc = subprocess.Popen(
                argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, start_new_session=True,
            )
            try:
                out, _ = proc.communicate(timeout=STREAM_CAPTURE_SECONDS)
                returncode = proc.returncode
                note = f"(command exited after {STREAM_CAPTURE_SECONDS}s)"
            except subprocess.TimeoutExpired:
                proc.terminate()
                out, _ = proc.communicate(timeout=10)
                returncode = -1
                note = (
                    f"(still streaming after {STREAM_CAPTURE_SECONDS}s — "
                    "stopped here; the command streams forever, so run it "
                    "in a terminal to follow it live)"
                )
        except OSError as e:
            return (False, False, f"[{label}] could not start: {e}")
        return (True, False,
                _truncate(f"[{label}] exit {returncode} {note} (cwd {cwd})\n"
                          f"--- output ---\n{out}"))
    try:
        done = subprocess.run(
            argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=COMMAND_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as e:
        partial = (e.stdout or "") + (e.stderr or "")
        return (False, False,
                _truncate(f"[{label}] TIMEOUT after "
                          f"{COMMAND_TIMEOUT_SECONDS}s (cwd {cwd}); the "
                          "command was killed. Partial output:\n" + partial))
    except OSError as e:
        return (False, False, f"[{label}] could not start: {e}")
    return (done.returncode == 0, False,
            _format_result(label, argv, cwd, done.returncode,
                           done.stdout, done.stderr))


def _collect_chain(label, seen=None, order=None):
    """Transitive dependsOn closure, dependencies first, deduplicated."""
    if seen is None:
        seen, order = set(), []
    if label in seen:
        return order
    task = _TASKS_BY_LABEL.get(label)
    if task is None:
        raise KeyError(f"unknown task label: {label!r}")
    seen.add(label)
    for dep in task.get("depends_on", []):
        _collect_chain(dep, seen, order)
    order.append(label)
    return order


# BEGIN DIAGNOSTICS GATE
# Server-side enforcement of the diagnostics check. Build, test, and run
# tools ask the Blackbox MCP server for error-severity diagnostics
# before running, and refuse to run when the editor reports errors.
# Rules, descriptions, server instructions, and even an explicit
# in-chat commitment never enforced this (tests 7-11 all skipped the
# check), so the check lives in the tool itself, where the model
# cannot skip it. The gate speaks MCP over stdio to the Blackbox
# launcher, exactly like Cline's own blackbox client does. When
# Blackbox is missing or unreachable the gate fails OPEN (the task
# runs, with a note) — the server must keep working on machines
# without Blackbox installed. Only a successful diagnostics answer
# reporting errors blocks the run.
DIAGNOSTICS_GATE_TIMEOUT_SECONDS = 30
DIAGNOSTICS_GATE_MAX_CHARS = 4000
DIAGNOSTICS_GATE_MAX_ISSUES = 50


def _blackbox_command():
    """Command to start the Blackbox MCP server (node + launcher)."""
    launcher = os.environ.get(
        "BLACKBOX_MCP_LAUNCHER",
        os.path.join(os.path.expanduser("~"), ".blackbox", "blackbox-mcp.js"),
    )
    node = shutil.which("node")
    if node is None or not os.path.isfile(launcher):
        return None
    return [node, launcher]


class _McpLineReader:
    """Newline-delimited JSON reader over a subprocess stdout fd."""

    def __init__(self, proc):
        self._fd = proc.stdout.fileno()
        self._buf = b""

    def read_line(self, deadline):
        """One decoded line before deadline, or None on timeout/EOF."""
        try:
            import select
        except ImportError:
            return None
        while b"\n" not in self._buf:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            ready, _, _ = select.select([self._fd], [], [], remaining)
            if not ready:
                return None
            chunk = os.read(self._fd, 4096)
            if not chunk:
                return None
            self._buf += chunk
        line, self._buf = self._buf.split(b"\n", 1)
        return line.decode("utf-8", "replace")


def _mcp_request(proc, reader, request_id, method, params, deadline, on_request=None):
    """Send one JSON-RPC request; return its result, or None on failure.

    `on_request` answers requests coming back from the server (a
    message with both "method" and "id"): it takes (method, params)
    and returns the result dict, or None when the method is not
    supported (answered with error -32601). The Blackbox server
    never asks, so its calls pass no handler; the Semgrep server
    asks for the workspace roots before scanning, and without an
    answer its scan waits forever.
    """
    payload = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        payload["params"] = params
    try:
        proc.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
        proc.stdin.flush()
    except (BrokenPipeError, OSError):
        return None
    while True:
        line = reader.read_line(deadline)
        if line is None:
            return None
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        if "method" in msg and "id" in msg:
            # A request from the server: answer it when the caller
            # supplied a handler, else report it unsupported.
            result = on_request(msg["method"], msg.get("params") or {}) if on_request else None
            if result is None:
                reply = {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": "method not supported"}}
            else:
                reply = {"jsonrpc": "2.0", "id": msg["id"], "result": result}
            try:
                proc.stdin.write((json.dumps(reply) + "\n").encode("utf-8"))
                proc.stdin.flush()
            except (BrokenPipeError, OSError):
                return None
            continue
        if msg.get("id") == request_id:
            if "error" in msg:
                return None
            return msg.get("result")
        # A notification: ignore it and keep waiting.


def _query_blackbox_diagnostics(command, timeout):
    """Ask Blackbox for error-severity diagnostics; None if unreachable.

    Runs the MCP handshake (initialize, initialized notification,
    tools/call workspace_get_diagnostics with severity "error") and
    returns the tool's text answer. Any failure returns None: the
    gate fails open when Blackbox cannot be reached.
    """
    deadline = time.monotonic() + timeout
    try:
        proc = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd=str(REPO_ROOT),
        )
    except OSError:
        return None
    try:
        reader = _McpLineReader(proc)
        result = _mcp_request(
            proc, reader, 1, "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "vscode-tasks-diagnostics-gate", "version": "1.0.0"},
            },
            deadline,
        )
        if result is None:
            return None
        try:
            proc.stdin.write(
                (json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n").encode("utf-8")
            )
            proc.stdin.flush()
        except (BrokenPipeError, OSError):
            return None
        result = _mcp_request(
            proc, reader, 2, "tools/call",
            {"name": "workspace_get_diagnostics", "arguments": {"severity": "error"}},
            deadline,
        )
        if not isinstance(result, dict):
            return None
        for item in result.get("content", []):
            if isinstance(item, dict) and item.get("type") == "text":
                return item.get("text", "")
        return None
    finally:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            pass


def _relative_path(path):
    """Workspace-relative path when inside the repo, else as given."""
    try:
        return str(Path(path).relative_to(REPO_ROOT))
    except (ValueError, TypeError):
        return path


def _parse_diagnostics(text):
    """Parse a workspace_get_diagnostics answer into (count, sections, files).

    The answer is the literal 'No diagnostics found' when clean, or a
    JSON list of {file, issues: [{line, severity, message, source}]}.
    Only error-severity issues count; warnings never block a run.
    `sections` is one formatted block per file with problems
    ("path (N errors):" followed by "- line L: message [source]"
    lines), `files` is how many files that is (None when the answer
    was not parseable). Unparseable non-empty output fails closed
    (counted as one issue showing the raw answer) so the refusal
    names what it saw.
    """
    if text is None:
        return 0, [], 0
    stripped = text.strip()
    if not stripped or stripped == "No diagnostics found":
        return 0, [], 0
    try:
        data = json.loads(stripped)
    except ValueError:
        return 1, [stripped[:DIAGNOSTICS_GATE_MAX_CHARS]], None
    if isinstance(data, list):
        flat = []
        for entry in data:
            if not isinstance(entry, dict):
                continue
            path = _relative_path(entry.get("file", "?"))
            for issue in entry.get("issues", []):
                if not isinstance(issue, dict):
                    continue
                if issue.get("severity", "error") != "error":
                    continue
                detail = f"line {issue.get('line', '?')}: {issue.get('message', '')}"
                if issue.get("source"):
                    detail += f" [{issue['source']}]"
                flat.append((path, detail))
        count = len(flat)
        shown = flat[:DIAGNOSTICS_GATE_MAX_ISSUES]
        grouped = {}
        order = []
        for path, detail in shown:
            if path not in grouped:
                grouped[path] = []
                order.append(path)
            grouped[path].append(detail)
        sections = [
            f"{path} ({len(grouped[path])} error{'s' if len(grouped[path]) != 1 else ''}):\n"
            + "\n".join(f"- {d}" for d in grouped[path])
            for path in order
        ]
        return count, sections, len({p for p, _ in flat})
    if isinstance(data, dict) and not data:
        return 0, [], 0
    return 1, [stripped[:DIAGNOSTICS_GATE_MAX_CHARS]], None


def _diagnostics_gate(command=None, task_label=None):
    """Enforce the diagnostics check before a build/test/run task.

    Returns (blocked, message): blocked True with a refusal naming the
    task, what was checked, and the errors grouped by file when the
    editor reports any; blocked False with None when the workspace is
    clean; blocked False with a one-line note when Blackbox could not
    be reached, so the task still runs (fail open).
    """
    if command is None:
        command = _blackbox_command()
    if command is None:
        return False, (
            "NOTE: diagnostics could not be checked "
            "(Blackbox MCP server not found); running the task without the check."
        )
    text = _query_blackbox_diagnostics(command, DIAGNOSTICS_GATE_TIMEOUT_SECONDS)
    if text is None:
        return False, (
            "NOTE: diagnostics could not be checked "
            "(Blackbox MCP server did not answer); running the task without the check."
        )
    count, sections, files = _parse_diagnostics(text)
    if count == 0:
        return False, None
    task = task_label or "the task"
    where = f" in {files} file(s)" if files else ""
    extra = (
        f"\n\n- ... and {count - DIAGNOSTICS_GATE_MAX_ISSUES} more error(s) not shown"
        if count > DIAGNOSTICS_GATE_MAX_ISSUES
        else ""
    )
    return True, (
        f"REFUSED: {task} did not run — the editor reports "
        f"{count} error(s){where}.\n"
        "Checked with workspace_get_diagnostics (errors only) on the blackbox "
        "MCP server before running; nothing was executed. Fix the errors, "
        "then run the task again.\n\n"
        + "\n\n".join(sections)
        + extra
    )


# END DIAGNOSTICS GATE


# BEGIN SEMGREP GATE
# Server-side enforcement of the Semgrep code-smell check. Build,
# test, and run tools scan the repo's code with semgrep_scan on the
# Semgrep MCP server before running, and refuse to run when it
# reports ERROR-severity findings. Same shape as the diagnostics
# gate: the check lives in the tool itself, where the model cannot
# skip it. Only ERROR findings block a run — WARNING findings never
# do (measured: the repo already carries WARNING findings in
# settled code, so a WARNING threshold would keep the gate red
# forever). The server speaks MCP over stdio, started with uvx from
# the official Semgrep binary, exactly like the semgrep entry in
# cline_mcp_settings.json. When the server is missing or
# unreachable the gate fails OPEN (the task runs, with a note) —
# the server must keep working on machines without Semgrep
# installed. Only a successful scan answer reporting ERROR
# findings, or an unparseable non-empty answer, blocks the run.
SEMGREP_GATE_TIMEOUT_SECONDS = 120
SEMGREP_GATE_MAX_CHARS = 4000
SEMGREP_GATE_MAX_ISSUES = 50
SEMGREP_SCAN_EXTENSIONS = {".go", ".cs", ".gd", ".py", ".js", ".ts", ".sh"}
SEMGREP_SCAN_EXCLUDE_DIRS = {".git", "node_modules", ".godot", "obj", "bin", "vendor"}


def _semgrep_command():
    """Command to start the Semgrep MCP server (uvx + official binary)."""
    uvx = shutil.which("uvx")
    if uvx is None:
        return None
    return [uvx, "--from", "semgrep", "semgrep", "mcp"]


def _semgrep_roots_request(method, params):
    """Answer server-initiated requests from the Semgrep MCP server.

    The server asks for the workspace roots before scanning (it
    rejects files outside the workspace); without an answer the
    scan waits forever. Only roots/list and ping are answered.
    """
    if method == "roots/list":
        return {"roots": [{"uri": REPO_ROOT.as_uri(), "name": REPO_ROOT.name}]}
    if method == "ping":
        return {}
    return None


def _semgrep_files():
    """Repo code files worth scanning, as repo-relative paths.

    Source extensions only, vendored and generated dirs left out
    (backend/vendor is not the repo's code; .godot, obj, and bin
    are build output). Sorted, so the scan order is stable.
    """
    found = []
    for root, dirs, files in os.walk(REPO_ROOT):
        dirs[:] = sorted(d for d in dirs if d not in SEMGREP_SCAN_EXCLUDE_DIRS)
        for name in sorted(files):
            path = Path(root) / name
            if path.suffix not in SEMGREP_SCAN_EXTENSIONS:
                continue
            if not path.is_file():
                continue
            found.append(str(path.relative_to(REPO_ROOT)))
    return sorted(found)


def _semgrep_scan_groups(files):
    """Group files so every semgrep_scan call has unique basenames.

    The server copies files into one temp dir and reports findings
    by basename, so two files sharing a basename would collapse
    into one (measured: client/sample-game/plug.gd and
    client/sample-game/addons/gd-plug/plug.gd scan as one). Files
    with a unique basename go in one call; each file past the
    first in a colliding group gets its own call.
    """
    by_base = {}
    order = []
    for rel in files:
        base = os.path.basename(rel)
        if base not in by_base:
            by_base[base] = []
            order.append(base)
        by_base[base].append(rel)
    groups = []
    main = []
    for base in order:
        main.append(by_base[base][0])
        for extra in by_base[base][1:]:
            groups.append([extra])
    groups.insert(0, main)
    return groups


def _query_semgrep_scan(command, files, timeout):
    """Scan the repo's code files with the Semgrep MCP server.

    One MCP session (initialize, then one semgrep_scan call per
    basename group). Returns a list of (text, path_map) per call —
    the tool's text answer plus basename-to-relative-path for the
    files in that call — or None when the server cannot be reached.
    A call whose answer carries no text at all also returns None
    (fail open); a call whose answer is not Semgrep JSON still
    returns its text, and the parser decides what it blocks on.
    """
    deadline = time.monotonic() + timeout
    try:
        proc = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd=str(REPO_ROOT),
        )
    except OSError:
        return None
    try:
        reader = _McpLineReader(proc)
        result = _mcp_request(
            proc, reader, 1, "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {"roots": {"listChanged": True}},
                "clientInfo": {"name": "vscode-tasks-semgrep-gate", "version": "1.0.0"},
            },
            deadline,
            on_request=_semgrep_roots_request,
        )
        if result is None:
            return None
        try:
            proc.stdin.write(
                (json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n").encode("utf-8")
            )
            proc.stdin.flush()
        except (BrokenPipeError, OSError):
            return None
        out = []
        for i, group in enumerate(_semgrep_scan_groups(files)):
            args = {"code_files": [{"path": str(REPO_ROOT / rel)} for rel in group]}
            result = _mcp_request(
                proc, reader, 2 + i, "tools/call",
                {"name": "semgrep_scan", "arguments": args},
                deadline,
                on_request=_semgrep_roots_request,
            )
            if not isinstance(result, dict):
                return None
            text = None
            for item in result.get("content", []):
                if isinstance(item, dict) and item.get("type") == "text":
                    text = item.get("text", "")
                    break
            if text is None:
                return None
            out.append((text, {os.path.basename(rel): rel for rel in group}))
        return out
    finally:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            pass


def _parse_semgrep(text, path_map):
    """Parse one semgrep_scan answer into (count, sections, files, scanned).

    The answer is Semgrep JSON: results carry check_id, path
    (basename), start.line, and extra.severity/message. Only
    ERROR-severity findings count; WARNING and INFO never block a
    run. `sections` is one formatted block per file with ERROR
    findings ("rel/path (N errors):" followed by
    "- line L: check_id: message" lines), `files` is how many
    files that is (None when the answer was not parseable),
    `scanned` is how many files the server reports scanned in
    this call. Unparseable non-empty output fails closed (counted
    as one issue showing the raw answer) so the refusal names
    what it saw.
    """
    if text is None:
        return 0, [], 0, 0
    stripped = text.strip()
    if not stripped:
        return 0, [], 0, 0
    try:
        data = json.loads(stripped)
    except ValueError:
        return 1, [stripped[:SEMGREP_GATE_MAX_CHARS]], None, 0
    if not isinstance(data, dict):
        return 1, [stripped[:SEMGREP_GATE_MAX_CHARS]], None, 0
    paths = data.get("paths")
    scanned = len(paths.get("scanned", [])) if isinstance(paths, dict) else 0
    flat = []
    for finding in data.get("results", []):
        if not isinstance(finding, dict):
            continue
        extra = finding.get("extra", {})
        if not isinstance(extra, dict):
            continue
        if str(extra.get("severity", "")).upper() != "ERROR":
            continue
        base = finding.get("path", "?")
        path = path_map.get(base, base)
        start = finding.get("start", {})
        line = start.get("line", "?") if isinstance(start, dict) else "?"
        detail = f"line {line}: {finding.get('check_id', '')}: {extra.get('message', '')}"
        flat.append((path, detail))
    count = len(flat)
    shown = flat[:SEMGREP_GATE_MAX_ISSUES]
    grouped = {}
    order = []
    for path, detail in shown:
        if path not in grouped:
            grouped[path] = []
            order.append(path)
        grouped[path].append(detail)
    sections = [
        f"{path} ({len(grouped[path])} error{'s' if len(grouped[path]) != 1 else ''}):\n"
        + "\n".join(f"- {d}" for d in grouped[path])
        for path in order
    ]
    return count, sections, len({p for p, _ in flat}), scanned


def _semgrep_gate(command=None, task_label=None):
    """Enforce the Semgrep check before a build/test/run task.

    Returns (blocked, message): blocked True with a refusal naming
    the task, what was checked, and the ERROR findings grouped by
    file when the scan reports any; blocked False with None when
    the scan is clean; blocked False with a one-line note when the
    server could not be reached or a file was not scanned, so the
    task still runs (fail open).
    """
    if command is None:
        command = _semgrep_command()
    if command is None:
        return False, (
            "NOTE: Semgrep could not be checked "
            "(uvx not found, so the semgrep MCP server cannot start); running the task without the check."
        )
    files = _semgrep_files()
    answers = _query_semgrep_scan(command, files, SEMGREP_GATE_TIMEOUT_SECONDS)
    if answers is None:
        return False, (
            "NOTE: Semgrep could not be checked "
            "(semgrep MCP server did not answer); running the task without the check."
        )
    count = 0
    sections = []
    n_files = 0
    scanned = 0
    all_parsed = True
    for text, path_map in answers:
        c, s, f, sc = _parse_semgrep(text, path_map)
        count += c
        sections.extend(s)
        scanned += sc
        if f is None:
            all_parsed = False
        else:
            n_files += f
    note = ""
    if all_parsed and len(files) > scanned:
        note = (
            f"NOTE: Semgrep scanned {scanned} of {len(files)} repo code file(s); "
            f"{len(files) - scanned} were not scanned by the server (it skips Go test files)."
        )
    if count == 0:
        return False, note or None
    task = task_label or "the task"
    where = f" in {n_files} file(s)" if n_files else ""
    extra = (
        f"\n\n- ... and {count - SEMGREP_GATE_MAX_ISSUES} more error(s) not shown"
        if count > SEMGREP_GATE_MAX_ISSUES
        else ""
    )
    refusal = (
        f"REFUSED: {task} did not run — Semgrep reports "
        f"{count} ERROR-severity finding(s){where}.\n"
        "Checked with semgrep_scan on the semgrep MCP server before running; nothing was executed. Fix the findings, "
        "then run the task again.\n\n"
        + "\n\n".join(sections)
        + extra
    )
    if note:
        refusal += f"\n\n{note}"
    return True, refusal


# END SEMGREP GATE


def _run_chain(label, inputs):
    """Run a task and its dependsOn chain, dependencies first.

    `inputs` maps input ids to values; None values mean "omitted" and
    fall back to the declared default. Returns the combined output.
    """
    inputs = {k: v for k, v in (inputs or {}).items() if v is not None}
    try:
        chain = _collect_chain(label)
    except KeyError as e:
        return f"ERROR: {e}"
    # Resolve inputs for the whole chain first, so a missing required
    # input fails fast before anything runs.
    resolved = {}
    notes = []
    for step in chain:
        task = _TASKS_BY_LABEL[step]
        values, step_notes, error = _resolve_inputs(task, inputs)
        if error is not None:
            return error
        resolved[step] = values
        notes.extend(step_notes)
    out = []
    if notes:
        out.append("\n".join(notes))
    for step in chain:
        task = _TASKS_BY_LABEL[step]
        ok, manual, text = _execute(task, resolved[step])
        out.append(text)
        if not ok:
            out.append(
                f"Stopped: task {step!r} failed, so the remaining steps "
                "did not run."
            )
            return "\n\n".join(out)
    return "\n\n".join(out)


def _run_chain_checked(label, inputs):
    """Run a build/test/run task, enforcing both gates first.

    The diagnostics gate runs first (cheap: the editor already
    computed it), then the Semgrep gate; a refusal from either
    stops the task, and the Semgrep scan is skipped when the
    diagnostics gate already refused. A NOTE from a gate that
    failed open travels with the task output.
    """
    blocked, message = _diagnostics_gate(task_label=label)
    if blocked:
        return message
    sem_blocked, sem_message = _semgrep_gate(task_label=label)
    if sem_blocked:
        return sem_message
    out = _run_chain(label, inputs)
    notes = [m for m in (message, sem_message) if m]
    if notes:
        return "\n\n".join(notes) + "\n\n" + out
    return out


# One MCP tool per VS Code task. Each tool is one task, named after its
# label; the tool's parameters are the task's inputs (plus the inputs of
# its dependsOn chain, which the server passes through). Tool names are
# snake_case from the labels (".NET" reads as "dotnet", "&" as "and").
# structured_output=False: mcp 2.x duplicates the result into
# structuredContent, doubling the tokens per call; plain text is enough.
@mcp.tool(structured_output=False)
def environment_run_all_first_time_recommended_tasks(
    godot_export_platform: Annotated[
        Optional[Literal["Windows Desktop", "Linux", "macOS", "All"]],
        Field(description="Select export platform (default: Windows Desktop)."),
    ] = None,
    plugin_name_input: Annotated[
        Optional[str],
        Field(description="Name of compiled plugin, without .so (default: backend)."),
    ] = None,
) -> str:
    """Run the whole first-time setup in order: agent skills, Atuin shell history, docs RAG, MCP servers, .NET tools and profiler, template files, Aseprite assets, Godot export templates and addons, Godot build and export, Nakama build and restart, and the environment doctor checks."""
    return _run_chain("Environment: Run all first time recommended tasks", {
        "godotExportPlatform": godot_export_platform,
        "pluginNameInput": plugin_name_input,
    })


@mcp.tool(structured_output=False)
def skills_and_mcp_servers_install() -> str:
    """Install the project agent skills (the gamedev skills in .agents/skills, locked in skills-lock.json) and set up the two code-search MCP servers: build the code-review-graph index and warm up the Semble search (first use downloads its embedding model). The MCP servers configuration is installed first (the "MCP: Install Servers" dependency)."""
    return _run_chain("Skills and MCP Servers: Install", {})


@mcp.tool(structured_output=False)
def atuin_install() -> str:
    """Install Atuin shell history: the binary, shell hooks, the daemon, and sync off, importing existing shell history when present. The atuin MCP server in cline_mcp_settings.json needs this binary to start."""
    return _run_chain("Atuin: Install", {})


@mcp.tool(structured_output=False)
def docs_build_rag() -> str:
    """Build the docs RAG index in Qdrant (Godot docs, Nakama docs, and the 20 pinned libraries)."""
    return _run_chain("Docs: Build RAG", {})


@mcp.tool(structured_output=False)
def mcp_install_servers() -> str:
    """Install the Cline MCP servers configuration (godot-mcp, docs-rag, vscode-tasks) into the Cline settings."""
    return _run_chain("MCP: Install Servers", {})


@mcp.tool(structured_output=False)
def environment_run_doctor() -> str:
    """Run the environment doctor checks and save the log in logs/."""
    return _run_chain("Environment: Run Doctor", {})


@mcp.tool(structured_output=False)
def dotnet_restore_tools() -> str:
    """Restore the .NET tools for the Godot C# project in client/sample-game."""
    return _run_chain(".NET: Restore Tools", {})


@mcp.tool(structured_output=False)
def dotnet_install_profiler() -> str:
    """Install dotnet-trace globally, the .NET profiler used for Godot profiling traces."""
    return _run_chain(".NET: Install Profiler", {})


@mcp.tool(structured_output=False)
def aseprite_start(
    aseprite_project_select: Annotated[
        Optional[Literal["client/sample-game/assets", "."]],
        Field(description="Select the working directory for Aseprite (default: client/sample-game/assets)."),
    ] = None,
) -> str:
    """Open Aseprite in the selected project directory (the Godot game art in client/sample-game/assets)."""
    return _run_chain("Aseprite: Start", {
        "asepriteProjectSelect": aseprite_project_select,
    })


@mcp.tool(structured_output=False)
def aseprite_install_languages() -> str:
    """Install the Aseprite language files from aseprite-languages.txt."""
    return _run_chain("Aseprite: Install Languages", {})


@mcp.tool(structured_output=False)
def aseprite_install_tools() -> str:
    """Install the Aseprite tools from aseprite-tools.txt."""
    return _run_chain("Aseprite: Install Tools", {})


@mcp.tool(structured_output=False)
def aseprite_fix_and_override_psd(
    psd_file_path: Annotated[
        Optional[str],
        Field(description="Path of PSD file to repair, e.g. assets/personaje.psd (default: assets/)."),
    ] = None,
) -> str:
    """Repair and re-save a PSD art file with GIMP (flattens the PSD in place)."""
    return _run_chain("Aseprite: Fix and Override PSD", {
        "psdFilePath": psd_file_path,
    })


@mcp.tool(structured_output=False)
def inochi_start() -> str:
    """Start Inochi Creator (the VTuber model editor)."""
    return _run_chain("Inochi: Start", {})


@mcp.tool(structured_output=False)
def inochi_start_software_rendering() -> str:
    """Start Inochi Creator with software rendering (llvmpipe)."""
    return _run_chain("Inochi: Start (Software Rendering)", {})


@mcp.tool(structured_output=False)
def docker_view_logs_nakama_db(
    service_log_select: Annotated[
        Optional[Literal["nakama", "postgres", ""]],
        Field(description="Select the service to view its real-time logs (default: nakama)."),
    ] = None,
    log_highlight: Annotated[
        Optional[str],
        Field(description="Text to highlight in blue color (default: go-project/main.go5)."),
    ] = None,
) -> str:
    """Show the live Docker logs of the Nakama game server or the PostgreSQL database."""
    return _run_chain("Docker: View Logs (Nakama / DB)", {
        "serviceLogSelect": service_log_select,
        "logHighlight": log_highlight,
    })


@mcp.tool(structured_output=False)
def git_simulate_clean() -> str:
    """Preview what Git clean would delete. Preview only — the files stay in place."""
    return _run_chain("Git: Simulate Clean", {})


@mcp.tool(structured_output=False)
def git_clean() -> str:
    """Delete untracked files from the repo with Git clean. Asks for confirmation in chat first; previews the clean before deleting anything."""
    return _run_chain("Git: Clean", {})


@mcp.tool(structured_output=False)
def godot_build() -> str:
    """This task checks the editor's diagnostics with workspace_get_diagnostics on the blackbox MCP server and the repo for ERROR-severity findings with semgrep_scan on the semgrep MCP server before running, and refuses to run if either check reports errors — the editor already knows the errors, so this task would run on code that is already known broken. Build the Godot C# game in client/sample-game."""
    return _run_chain_checked("Godot: Build", {})


@mcp.tool(structured_output=False)
def gdextension_initialize_submodules() -> str:
    """Initialize the GDExtension git submodules in client/gdextension."""
    return _run_chain("GDExtension: Initialize Submodules", {})


@mcp.tool(structured_output=False)
def gdextension_clean_and_build_with_scons() -> str:
    """This task checks the editor's diagnostics with workspace_get_diagnostics on the blackbox MCP server and the repo for ERROR-severity findings with semgrep_scan on the semgrep MCP server before running, and refuses to run if either check reports errors — the editor already knows the errors, so this task would run on code that is already known broken. Clean and rebuild the GDExtension native code in client/gdextension with SCons."""
    return _run_chain_checked("GDExtension: Clean and Build with SCons", {})


@mcp.tool(structured_output=False)
def dotnet_test() -> str:
    """This task checks the editor's diagnostics with workspace_get_diagnostics on the blackbox MCP server and the repo for ERROR-severity findings with semgrep_scan on the semgrep MCP server before running, and refuses to run if either check reports errors — the test run does not compile the whole codebase, so errors outside the tested packages would pass silently. Run the .NET tests for the Godot C# game (the sample-game.Tests project in client/)."""
    return _run_chain_checked(".NET: Test", {})


@mcp.tool(structured_output=False)
def godot_export_game(
    godot_export_platform: Annotated[
        Optional[Literal["Windows Desktop", "Linux", "macOS", "All"]],
        Field(description="Select export platform (default: Windows Desktop)."),
    ] = None,
) -> str:
    """This task checks the editor's diagnostics with workspace_get_diagnostics on the blackbox MCP server and the repo for ERROR-severity findings with semgrep_scan on the semgrep MCP server before running, and refuses to run if either check reports errors — the editor already knows the errors, so this task would run on code that is already known broken. Export the Godot game in client/sample-game for Windows, Linux, macOS, or all platforms."""
    return _run_chain_checked("Godot: Export Game", {
        "godotExportPlatform": godot_export_platform,
    })


@mcp.tool(structured_output=False)
def godot_fix_game_input() -> str:
    """Fix the Godot editor setting for game input (game_embed_mode in the Godot editor settings)."""
    return _run_chain("Godot: Fix game input", {})


@mcp.tool(structured_output=False)
def godot_install_addons() -> str:
    """Install the Godot addons for the sample game in client/sample-game (godot-mcp, Aseprite Wizard, GUT)."""
    return _run_chain("Godot: Install Addons", {})


@mcp.tool(structured_output=False)
def godot_install_export_templates() -> str:
    """Install the Godot export templates for the sample game in client/sample-game."""
    return _run_chain("Godot: Install Export Templates", {})


@mcp.tool(structured_output=False)
def godot_start(
    godot_project_select: Annotated[
        Optional[Literal["client/sample-game", ""]],
        Field(description="Select the Godot project to open (default: client/sample-game)."),
    ] = None,
) -> str:
    """Open the Godot editor for the sample game in client/sample-game."""
    return _run_chain("Godot: Start", {
        "godotProjectSelect": godot_project_select,
    })


@mcp.tool(structured_output=False)
def godot_start_wayland(
    godot_project_select: Annotated[
        Optional[Literal["client/sample-game", ""]],
        Field(description="Select the Godot project to open (default: client/sample-game)."),
    ] = None,
) -> str:
    """Open the Godot editor for the sample game in client/sample-game, on Wayland."""
    return _run_chain("Godot: Start (Wayland)", {
        "godotProjectSelect": godot_project_select,
    })


@mcp.tool(structured_output=False)
def godot_start_profiler_server() -> str:
    """This task checks the editor's diagnostics with workspace_get_diagnostics on the blackbox MCP server and the repo for ERROR-severity findings with semgrep_scan on the semgrep MCP server before running, and refuses to run if either check reports errors — the editor already knows the errors, so this task would run on code that is already known broken. Start the Godot profiler server for the sample game in client/sample-game. Builds the game first."""
    return _run_chain_checked("Godot: Start Profiler Server", {})


@mcp.tool(structured_output=False)
def godot_run_game_and_profile_direct() -> str:
    """This task checks the editor's diagnostics with workspace_get_diagnostics on the blackbox MCP server and the repo for ERROR-severity findings with semgrep_scan on the semgrep MCP server before running, and refuses to run if either check reports errors — the editor already knows the errors, so this task would run on code that is already known broken. Run the Godot game in client/sample-game with profiling enabled, in a visible window. Starts the profiler server first."""
    return _run_chain_checked("Godot: Run Game & Profile (direct)", {})


@mcp.tool(structured_output=False)
def godot_run_game_and_profile_direct_wayland() -> str:
    """This task checks the editor's diagnostics with workspace_get_diagnostics on the blackbox MCP server and the repo for ERROR-severity findings with semgrep_scan on the semgrep MCP server before running, and refuses to run if either check reports errors — the editor already knows the errors, so this task would run on code that is already known broken. Run the Godot game in client/sample-game with profiling enabled, on Wayland, in a visible window. Starts the profiler server first."""
    return _run_chain_checked("Godot: Run Game & Profile (direct / Wayland)", {})


@mcp.tool(structured_output=False)
def godot_stop_all_processes() -> str:
    """Stop all running Godot processes for the sample game in client/sample-game."""
    return _run_chain("Godot: Stop all processes", {})


@mcp.tool(structured_output=False)
def godot_stop_profiler_and_convert_trace(
    trace_format_select: Annotated[
        Optional[Literal["Chromium", "Speedscope", "NetTrace", "none"]],
        Field(description="Select trace conversion format (default: Chromium)."),
    ] = None,
) -> str:
    """Stop the Godot profiler and convert the .nettrace file to Speedscope, Chromium, or NetTrace format."""
    return _run_chain("Godot: Stop Profiler & Convert Trace", {
        "traceFormatSelect": trace_format_select,
    })


@mcp.tool(structured_output=False)
def nakama_go_vendor() -> str:
    """Vendor the Go dependencies of the Nakama server (the Go code in backend/)."""
    return _run_chain("Nakama: Go Vendor", {})


@mcp.tool(structured_output=False)
def nakama_test() -> str:
    """This task checks the editor's diagnostics with workspace_get_diagnostics on the blackbox MCP server and the repo for ERROR-severity findings with semgrep_scan on the semgrep MCP server before running, and refuses to run if either check reports errors — the test run does not compile the whole codebase, so errors outside the tested packages would pass silently. Run the tests of the Nakama server. The Go code in backend/ IS the Nakama server: the healthcheck RPC, every RPC, match handlers, modules, and all backend Go code."""
    return _run_chain_checked("Nakama: Test", {})


@mcp.tool(structured_output=False)
def nakama_build_plugin(
    plugin_name_input: Annotated[
        Optional[str],
        Field(description="Name of compiled plugin, without .so (default: backend)."),
    ] = None,
) -> str:
    """This task checks the editor's diagnostics with workspace_get_diagnostics on the blackbox MCP server and the repo for ERROR-severity findings with semgrep_scan on the semgrep MCP server before running, and refuses to run if either check reports errors — the editor already knows the errors, so this task would run on code that is already known broken. Build the Nakama server plugin from the Go code in backend/."""
    return _run_chain_checked("Nakama: Build Plugin", {
        "pluginNameInput": plugin_name_input,
    })


@mcp.tool(structured_output=False)
def nakama_build_and_restart(
    plugin_name_input: Annotated[
        Optional[str],
        Field(description="Name of compiled plugin, without .so (default: backend)."),
    ] = None,
) -> str:
    """This task checks the editor's diagnostics with workspace_get_diagnostics on the blackbox MCP server and the repo for ERROR-severity findings with semgrep_scan on the semgrep MCP server before running, and refuses to run if either check reports errors — the editor already knows the errors, so this task would run on code that is already known broken. Rebuild the Nakama server plugin from the Go code in backend/ and restart the Nakama server. Vendors the Go modules and builds the plugin first."""
    return _run_chain_checked("Nakama: Build & Restart", {
        "pluginNameInput": plugin_name_input,
    })


@mcp.tool(structured_output=False)
def nakama_restart_server() -> str:
    """This task checks the editor's diagnostics with workspace_get_diagnostics on the blackbox MCP server and the repo for ERROR-severity findings with semgrep_scan on the semgrep MCP server before running, and refuses to run if either check reports errors — the editor already knows the errors, so this task would run on code that is already known broken. Restart the Nakama server (the Docker container running the backend Go code)."""
    return _run_chain_checked("Nakama: Restart Server", {})


@mcp.tool(structured_output=False)
def nakama_open_panel() -> str:
    """Open the Nakama web panel. Returns the URL for the user to open in the browser."""
    return _run_chain("Nakama: Open Panel", {})


@mcp.tool(structured_output=False)
def templates_instantiate() -> str:
    """Create every missing template file in the repo (each .template file gets its real copy)."""
    return _run_chain("Templates: Instantiate", {})


if __name__ == "__main__":
    mcp.run()
