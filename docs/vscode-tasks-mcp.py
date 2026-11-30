#!/usr/bin/env python3
"""docs/vscode-tasks-mcp.py — MCP server exposing the repo's VS Code tasks.

Two tools, `list_tasks` and `run_task`: `list_tasks` returns every task
(label, type, command, working directory, inputs, dependsOn); `run_task`
runs one task by its exact label and returns the output.

The task registry below is HARDCODED, hand-written from
`.vscode/tasks.json` — the server never reads tasks.json at runtime, so
what Cline gets is exactly what this file says. If tasks.json changes,
update the registry here to match (the registry is the single source of
truth for this server; there is no runtime sync or generator).

The model NEVER sees a task command as text to retype: it passes a label
(and input values) to `run_task`, and this server executes the baked
command. Only commands from this registry ever run — the model cannot
pass an arbitrary command. Input values are shell-quoted (shell tasks)
or passed as argv (process tasks), so a value cannot break out of the
command. An omitted input falls back to its declared default, baked
into the registry; only an input with no default errors out, telling
Cline to ask the user in chat first.

Runs over stdio under the RAG venv python (same as docs-rag):

    /home/ubuntu/.godotnakama-rag/venv/bin/python docs/vscode-tasks-mcp.py
"""

import os
import re
import shlex
import subprocess
from pathlib import Path
from typing import Optional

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

mcp = MCPServer("godotnakama-vscode-tasks")

# Input definitions, hand-written from the "inputs" section of
# .vscode/tasks.json. "default" is the value run_task uses when the
# caller omits the input; an input with no default is required.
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
            "Skills: Install",
            "Docs: Build RAG",
            "MCP: Install Servers",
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
        "label": "Skills: Install",
        "type": "shell",
        "command": r"""npx skills install""",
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
    in chat (ask_question) first and call run_task again.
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
                        "one in chat (ask_question) and call run_task again."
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
                "then call run_task again with inputs={...}."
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
                "through run_task. Ask the user in chat whether to proceed; "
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

# structured_output=False: mcp 2.x duplicates the result into
# structuredContent, doubling the tokens per call; plain text is enough.
@mcp.tool(structured_output=False)
def list_tasks() -> str:
    """List every VS Code task this server can run, by exact label.

    Use this to find the label to pass to `run_task`, and to see each
    task's inputs (with defaults and options) and its dependsOn chain.
    The list comes from the hardcoded registry in this file — it never
    changes unless the file does.
    """
    lines = [f"VS Code tasks ({len(TASKS)}) — run one with run_task by "
             "exact label:"]
    for task in TASKS:
        cwd = task.get("cwd") or "(repo root)"
        parts = [f"- {task['label']} [{task['type']}] (cwd: {cwd})"]
        if task.get("depends_on"):
            parts.append("dependsOn: " + ", ".join(task["depends_on"]))
        for input_id in task.get("inputs", []):
            spec = INPUTS[input_id]
            if spec["type"] == "command":
                parts.append(f"input {input_id}: VS Code command "
                             f"{spec['command']} {spec['args'][0]}")
                continue
            detail = (f"input {input_id} ({spec['type']}, "
                      f"default {spec.get('default')!r})")
            if spec.get("options"):
                detail += " options: " + ", ".join(
                    o["value"] for o in spec["options"])
            parts.append(detail)
        mode = task.get("mode", "run")
        if mode != "run":
            parts.append(f"mode: {mode}")
        lines.append(" | ".join(parts))
    lines.append(
        "To run one, call run_task with the exact label. The server "
        "executes the baked command — never retype it."
    )
    return "\n".join(lines)


@mcp.tool(structured_output=False)
def run_task(label: str, inputs: Optional[dict] = None) -> str:
    """Run a VS Code task by its exact label.

    Pass the task's exact label from `list_tasks` and, when the task
    needs them, its input values as inputs={id: value}. The server looks
    the label up in its hardcoded registry and executes the baked
    command itself — the model NEVER sees the command as text to retype,
    so it cannot paraphrase it. Only commands from the registry ever
    run; there is no way to pass an arbitrary command. dependsOn tasks
    run first, in order, each with its own exact command; if one fails,
    the chain stops. An omitted input falls back to its declared
    default; an input with no default returns an error telling Cline to
    ask the user in chat (ask_question) first. Returns the output and
    exit code of every step run.
    """
    if not label or not label.strip():
        return "ERROR: run_task needs a task label — call list_tasks first."
    label = label.strip()
    if label not in _TASKS_BY_LABEL:
        return (f"ERROR: no task labelled {label!r}. Call list_tasks for "
                "the exact labels.")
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


if __name__ == "__main__":
    mcp.run()
