#!/usr/bin/env python3
"""docs/terminal-mcp.py — MCP server that IS the terminal.

One tool, `shell`: every shell command goes through it. The
built-in terminal is disabled, so this server is the only shell Cline
has — there is no other way to run a command.

Before running anything, the server checks the command against a
hardcoded table of 72 patterns (hand-written from
`intercept-list.md` — the server never reads that file or any config
at runtime, so what Cline gets is exactly what this file says). A
match means the command belongs to a deterministic MCP tool instead:
the server does NOT run it and returns a REDIRECT naming the exact
tool and arguments to call. A command that matches nothing runs
through bash as-is, and its output comes back — that passthrough is
the whole point of the server.

Splitting: a command is split on top-level `&&`, `||`, `;`, `|` and
`&` (quotes respected), leading `cd <dir> &&` prefixes are stripped,
and a leading `command ` or `env VAR=...` prefix is stripped from
each segment before matching. Every segment is checked; the first
match wins.

Runs over stdio under the RAG venv python (same as docs-rag and
vscode-tasks):

    /home/ubuntu/.godotnakama-rag/venv/bin/python docs/terminal-mcp.py
"""

import os
import re
import signal
import subprocess
from pathlib import Path
from typing import Annotated, Optional

from pydantic import Field

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as MCPServer

REPO_ROOT = Path(__file__).resolve().parent.parent
# Default timeout for a passthrough command; the caller can raise it
# up to MAX_TIMEOUT_SECONDS.
DEFAULT_TIMEOUT_SECONDS = 300
MAX_TIMEOUT_SECONDS = 1800
# Cap on the text returned per call, so one verbose command cannot
# flood the model's context.
OUTPUT_MAX_CHARS = 20000

mcp = MCPServer("terminal")

# A value flag (`-n 20`, `-c 100`, `--lines=20`) is consumed as one
# unit, so a bare `head -n 20` — stdin, no file — does not look like
# it names a file. _FILE_ARG matches the first non-flag token after
# the command and its flags. The token must contain a letter, dot,
# slash or tilde, so a bare number (`-n 20`, `+10`) never poses as a
# file: a file named only with digits fails open and runs instead.
_VALUE_FLAG = r"(?:-[A-Za-z]+\s+\d+|-\d+|-[A-Za-z]+|--[\w-]+(?:=\S+|\s+\d+)?)"
_FILE_ARG = r"(?:\s+" + _VALUE_FLAG + r")*\s+(?!-)(?=\S*[A-Za-z_./~])\S"

# Redirect table: (pattern, message), hardcoded, in specificity order
# — the most specific pattern first, so `git clean -n` reaches the
# simulate tool instead of the clean tool, and `godot --export-release`
# reaches the export tool instead of the visible-run tool. The first
# match wins. Every message starts with REDIRECT: and names the exact
# MCP tool (and server, when it is not vscode-tasks) plus the
# arguments to call. An entry may carry a third element, True, meaning
# first-segment-only: it matches only the first segment of the command,
# so `cmd | rg pattern` (filtering a pipe) passes through while a bare
# `rg pattern` (searching the tree) redirects.
REDIRECTS = [
    # Git — dry-run clean first, then the real clean.
    (
        re.compile(r"^git\s+clean\b.*-[a-z]*n"),
        "REDIRECT: call the vscode-tasks MCP tool `git_simulate_clean` "
        "with no arguments. It previews what Git clean would delete, "
        "without deleting anything.",
    ),
    (
        re.compile(r"^git\s+clean\b"),
        "REDIRECT: call the vscode-tasks MCP tool `git_clean` with no "
        "arguments. The task asks for confirmation first — it refuses "
        "to run unattended, so ask the user in chat whether to proceed.",
    ),
    (
        re.compile(r"^git\s+stash\b"),
        "REDIRECT: call the vscode-tasks MCP tool `nakama_test` with no "
        "arguments. Verification runs through the backend test suite — "
        "the working tree stays as it is.",
    ),
    (
        re.compile(r"^git\s+(checkout\s+--\s|restore\b|reset\s+--hard\b)"),
        "REDIRECT: ask the user in chat (`ask_question`) whether to "
        "discard the uncommitted changes first, then act on the answer. "
        "Destructive git commands wait for the user's word.",
    ),
    (
        re.compile(r"^git\s+submodule\s+update\b"),
        "REDIRECT: call the vscode-tasks MCP tool "
        "`gdextension_initialize_submodules` with no arguments. It "
        "initializes the GDExtension git submodules.",
    ),
    # Go — Nakama backend.
    (
        re.compile(r"^go\s+test\b"),
        "REDIRECT: call the vscode-tasks MCP tool `nakama_test` with no "
        "arguments. It runs the exact deterministic test command "
        "(`go test -v -count=1 --mod=vendor ./...` from backend/) and "
        "returns the results.",
    ),
    (
        re.compile(r"^go\s+vet\b"),
        "REDIRECT: call the vscode-tasks MCP tool `nakama_test` with no "
        "arguments. Test verification runs through the test task, which "
        "runs the full backend suite from backend/.",
    ),
    (
        re.compile(r"^go\s+build\b"),
        "REDIRECT: call the vscode-tasks MCP tool `nakama_build_plugin` "
        "(parameter `plugin_name_input`, default `backend`). It builds "
        "the Nakama plugin through the repo's build script.",
    ),
    (
        re.compile(r"^go\s+run\b"),
        "REDIRECT: call the vscode-tasks MCP tool "
        "`nakama_build_and_restart` (parameter `plugin_name_input`, "
        "default `backend`). Running the backend by hand goes through "
        "the task instead: it vendors the Go modules, builds the "
        "plugin, and restarts the Nakama server.",
    ),
    (
        re.compile(r"^go\s+mod\s+vendor\b"),
        "REDIRECT: call the vscode-tasks MCP tool `nakama_go_vendor` "
        "with no arguments. It runs `go mod vendor` from backend/.",
    ),
    (
        re.compile(r"^go\s+mod\s+tidy\b"),
        "REDIRECT: call the vscode-tasks MCP tool `nakama_go_vendor` "
        "with no arguments. Dependency vendoring runs through the "
        "vendor task.",
    ),
    (
        re.compile(r"^go\s+get\b"),
        "REDIRECT: Renovate manages the Go dependencies. Leave go.mod "
        "and go.sum alone and review the Renovate PR for the upgrade "
        "instead.",
    ),
    (
        re.compile(r"^(go\s+fmt|gofmt)\b"),
        "REDIRECT: format the file with the editor tool instead of the "
        "shell formatter.",
    ),
    # .NET — profiler install first (it is a `dotnet tool` command),
    # then the other dotnet commands.
    (
        re.compile(r"^dotnet\s+tool\s+install\b.*dotnet-trace"),
        "REDIRECT: call the vscode-tasks MCP tool "
        "`dotnet_install_profiler` with no arguments. It installs "
        "dotnet-trace globally when it is missing.",
    ),
    (
        re.compile(r"^dotnet\s+tool\s+restore\b"),
        "REDIRECT: call the vscode-tasks MCP tool `dotnet_restore_tools` "
        "with no arguments. It restores the .NET tools.",
    ),
    (
        re.compile(r"^dotnet\s+test\b"),
        "REDIRECT: call the vscode-tasks MCP tool `dotnet_test` with no "
        "arguments. It runs the .NET test project.",
    ),
    (
        re.compile(r"^dotnet\s+build\b"),
        "REDIRECT: call the vscode-tasks MCP tool `godot_build` with no "
        "arguments. It builds Sample-Game.csproj from client/sample-game/.",
    ),
    (
        re.compile(r"^dotnet\s+restore\b"),
        "REDIRECT: call the vscode-tasks MCP tool `godot_build` with no "
        "arguments. The build restores the NuGet packages itself.",
    ),
    (
        re.compile(r"^dotnet\s+publish\b"),
        "REDIRECT: call the vscode-tasks MCP tool `godot_export_game` "
        "(parameter `godot_export_platform`, default `Windows Desktop`). "
        "Publishing the game goes through the export task, which "
        "exports it for the selected platform.",
    ),
    (
        re.compile(r"^dotnet-trace\b"),
        "REDIRECT: call the vscode-tasks MCP tool "
        "`godot_stop_profiler_and_convert_trace` (parameter "
        "`trace_format_select`, default `Chromium`). It stops the "
        "profiler and converts the trace.",
    ),
    # Godot — plug.gd installs first, then export and check-only
    # (both run headless), then the Wayland editor, the editor, the
    # Wayland run, and any other headless run.
    (
        re.compile(r"^godot\b.*-s\s+plug\.gd\b"),
        "REDIRECT: call the vscode-tasks MCP tool `godot_install_addons` "
        "with no arguments. Addon installs go through the task, which "
        "runs plug.gd install for the project.",
    ),
    (
        re.compile(r"^godot\b.*--export-release\b"),
        "REDIRECT: call the vscode-tasks MCP tool `godot_export_game` "
        "(parameter `godot_export_platform`, default `Windows Desktop`). "
        "Exporting the game by hand goes through the task, which "
        "exports it for the selected platform.",
    ),
    (
        re.compile(r"^godot\b.*--check-only\b"),
        "REDIRECT: call the godot-mcp tool `editor_get_errors` to read "
        "the editor diagnostics for the file. It reports the syntax "
        "errors with their locations.",
    ),
    (
        re.compile(
            r"^godot\b.*--display-driver\s+wayland\b.*-e\b"
            r"|^godot\b.*-e\b.*--display-driver\s+wayland\b"
        ),
        "REDIRECT: call the vscode-tasks MCP tool `godot_start_wayland` "
        "(parameter `godot_project_select`, default "
        "`client/sample-game`). It opens the Godot editor on Wayland.",
    ),
    (
        re.compile(r"^godot\b.*-e\b"),
        "REDIRECT: call the vscode-tasks MCP tool `godot_start` "
        "(parameter `godot_project_select`, default "
        "`client/sample-game`). It opens the Godot editor for the "
        "selected project.",
    ),
    (
        re.compile(
            r"^godot\b.*--editor\b.*--display-driver\s+wayland\b"
            r"|^godot\b.*--display-driver\s+wayland\b.*--editor\b"
        ),
        "REDIRECT: call the vscode-tasks MCP tool `godot_start_wayland` "
        "(parameter `godot_project_select`, default "
        "`client/sample-game`). It opens the Godot editor on Wayland "
        "(`--editor` is the long form of `-e`).",
    ),
    (
        re.compile(r"^godot\b.*--editor\b"),
        "REDIRECT: call the vscode-tasks MCP tool `godot_start` "
        "(parameter `godot_project_select`, default "
        "`client/sample-game`). It opens the Godot editor for the "
        "selected project (`--editor` is the long form of `-e`).",
    ),
    (
        re.compile(r"^godot\b.*--display-driver\s+wayland\b"),
        "REDIRECT: call the vscode-tasks MCP tool "
        "`godot_run_game_and_profile_direct_wayland` with no arguments. "
        "It runs the game in a visible window with profiling, on "
        "Wayland.",
    ),
    (
        re.compile(r"^godot\b.*--headless\b"),
        "REDIRECT: call the vscode-tasks MCP tool "
        "`godot_run_game_and_profile_direct` with no arguments. It runs "
        "the game in a visible window with profiling, starting the "
        "profiler server first. A headless run shows nothing, so "
        "verification runs visible.",
    ),
    (
        re.compile(r"^godot\b.*--quit-after\b"),
        "REDIRECT: call the vscode-tasks MCP tool "
        "`godot_run_game_and_profile_direct` with no arguments. It runs "
        "the game in a visible window with profiling, starting the "
        "profiler server first, and quits after the given time.",
    ),
    (
        re.compile(r"^(timeout\b.*\bgodot\b|xvfb-run\b.*\bgodot\b)"),
        "REDIRECT: call the vscode-tasks MCP tool "
        "`godot_run_game_and_profile_direct` with no arguments. It runs "
        "the game in a visible window with profiling. Run the game "
        "through the task, without a timeout or virtual-display wrapper.",
    ),
    (
        re.compile(r"^godot\s*(--path\s+\S+\s*)?$"),
        "REDIRECT: call the vscode-tasks MCP tool "
        "`godot_run_game_and_profile_direct` with no arguments. It runs "
        "the game in a visible window with profiling, starting the "
        "profiler server first. A bare `godot` launch runs the game — "
        "run it through the task.",
    ),
    (
        re.compile(r"^(pkill|killall)\b.*\bgodot\b"),
        "REDIRECT: call the vscode-tasks MCP tool "
        "`godot_stop_all_processes` with no arguments. It stops every "
        "running Godot process.",
    ),
    (
        re.compile(r"^npx\b.*@yanhuifair/godot-mcp\b"),
        "REDIRECT: use the godot-mcp tools directly (start with "
        "`get_status` to check the connection, then `search_tools` to "
        "find the right tool). The server already runs under Cline.",
    ),
    (
        re.compile(r"^npx\s+skills\s+(install|add)\b"),
        "REDIRECT: call the vscode-tasks MCP tool "
        "`skills_and_mcp_servers_install` with no arguments. It installs "
        "the project's agent skills from the locked versions and sets up "
        "the two code-search MCP servers (the code-review-graph index "
        "and the Semble search warm-up).",
    ),
    # GDExtension, Aseprite, addons.
    (
        re.compile(r"^scons\b"),
        "REDIRECT: call the vscode-tasks MCP tool "
        "`gdextension_clean_and_build_with_scons` with no arguments. It "
        "cleans and rebuilds the GDExtension with SCons from "
        "client/gdextension/.",
    ),
    (
        re.compile(r"^aseprite\b"),
        "REDIRECT: call the vscode-tasks MCP tool `aseprite_start` "
        "(parameter `aseprite_project_select`, default "
        "`client/sample-game/assets`). It opens Aseprite in the selected "
        "project directory.",
    ),
    (
        re.compile(r"^curl\b.*github\.com/[^ \t]*/releases/download"),
        "REDIRECT: call the vscode-tasks MCP tool `godot_install_addons` "
        "with no arguments. It installs the Godot addons through the "
        "repo's installer.",
    ),
    # curl against the live services.
    (
        re.compile(r"^curl\b.*localhost:7351"),
        "REDIRECT: call the vscode-tasks MCP tool `nakama_open_panel` "
        "with no arguments. It returns the panel URL "
        "(http://localhost:7351/#/) — tell the user to open it.",
    ),
    (
        re.compile(r"^curl\b.*localhost:7350"),
        "REDIRECT: call the vscode-tasks MCP tool `nakama_test` with no "
        "arguments. RPC behavior is verified by the backend test suite, "
        "which calls the RPCs directly.",
    ),
    (
        re.compile(r"^curl\b.*localhost:6333"),
        "REDIRECT: call the docs-rag MCP tool `query_docs` with the "
        "question as the `query` parameter. It searches the Qdrant docs "
        "index and returns the matching hits.",
    ),
    (
        re.compile(r"^xdg-open\b.*localhost:7351"),
        "REDIRECT: call the vscode-tasks MCP tool `nakama_open_panel` "
        "with no arguments. It returns the panel URL "
        "(http://localhost:7351/#/) — tell the user to open it in the "
        "browser. Open the panel through the task instead of the desktop "
        "opener.",
    ),
    # Docker — up/down first (they are `docker compose` commands),
    # then restart, logs, and exec.
    (
        re.compile(r"^docker\s+compose\s+up\b|^docker-compose\s+up\b"),
        "REDIRECT: call the vscode-tasks MCP tool "
        "`nakama_build_and_restart` (parameter `plugin_name_input`, "
        "default `backend`). Starting the stack by hand goes through "
        "the task instead: it vendors the Go modules, builds the "
        "plugin, and restarts the Nakama server.",
    ),
    (
        re.compile(r"^docker\s+compose\s+down\b|^docker-compose\s+down\b"),
        "REDIRECT: call the vscode-tasks MCP tool `nakama_restart_server` "
        "with no arguments. Restart the server through the task — the "
        "stack stays up.",
    ),
    (
        re.compile(
            r"^docker\s+restart\b.*\bnakama\b"
            r"|^docker\s+compose\s+restart\b"
            r"|^docker-compose\s+restart\b"
        ),
        "REDIRECT: call the vscode-tasks MCP tool `nakama_restart_server` "
        "with no arguments. It restarts the Nakama container.",
    ),
    (
        re.compile(
            r"^docker\s+logs\b"
            r"|^docker\s+compose\s+logs\b"
            r"|^docker-compose\s+logs\b"
        ),
        "REDIRECT: call the vscode-tasks MCP tool "
        "`docker_view_logs_nakama_db` (parameters `service_log_select`, "
        "default `nakama`, and `log_highlight`, default "
        "`go-project/main.go5`). It streams the live logs of the Nakama "
        "server or the database.",
    ),
    (
        re.compile(r"^docker\s+exec\b.*\bpsql\b"),
        "REDIRECT: read the database state through the Nakama web panel "
        "(`nakama_open_panel` on the vscode-tasks MCP server — it "
        "returns the URL to open) or the database logs "
        "(`docker_view_logs_nakama_db` with `service_log_select` set to "
        "`postgres`). The database stays untouched by direct SQL.",
    ),
    (
        re.compile(r"^psql\b"),
        "REDIRECT: read the database state through the Nakama web panel "
        "(`nakama_open_panel` on the vscode-tasks MCP server — it "
        "returns the URL to open) or the database logs "
        "(`docker_view_logs_nakama_db` with `service_log_select` set to "
        "`postgres`). A bare `psql` invocation stays out — the database "
        "stays untouched by direct SQL.",
    ),
    (
        re.compile(r"^docker\s+exec\b.*\bnakama\b.*\b(sh|bash)\b"),
        "REDIRECT: call the vscode-tasks MCP tool "
        "`docker_view_logs_nakama_db` (parameter `service_log_select`, "
        "default `nakama`). Read the server state from its logs — the "
        "container shell stays untouched.",
    ),
    # RAG, skills, environment — substring matches, since these run
    # from several directories and with several wrappers.
    (
        re.compile(r"build-rag\.sh"),
        "REDIRECT: call the vscode-tasks MCP tool `docs_build_rag` with "
        "no arguments. It rebuilds the docs RAG index in Qdrant through "
        "the reproducible script.",
    ),
    (
        re.compile(r"^python3?\b.*docs/(query-rag|rag-ingest)\.py"),
        "REDIRECT: call the docs-rag MCP tool `query_docs` with the "
        "question as the `query` parameter, then `get_doc` with `offset` "
        "paging for the full document. It reads the same staged sources "
        "the scripts read.",
    ),
    (
        re.compile(r"^(pip3?|uv\s+pip)\s+install\b"),
        "REDIRECT: call the vscode-tasks MCP tool `docs_build_rag` with "
        "no arguments. The build provisions the RAG venv itself, "
        "including its Python dependencies.",
    ),
    (
        re.compile(r"doctor\.sh"),
        "REDIRECT: call the vscode-tasks MCP tool `environment_run_doctor` "
        "with no arguments. It runs the environment doctor checks and "
        "saves a log under logs/.",
    ),
    (
        re.compile(r"^cp\b.*cline_mcp_settings\.json"),
        "REDIRECT: call the vscode-tasks MCP tool `mcp_install_servers` "
        "with no arguments. It installs the Cline MCP servers "
        "configuration into the user settings.",
    ),
    (
        re.compile(r"^cp\b.*\btemplates\b"),
        "REDIRECT: call the vscode-tasks MCP tool `templates_instantiate` "
        "with no arguments. It creates the template files that do not "
        "exist yet.",
    ),
    (
        re.compile(r"^ollama\b"),
        "REDIRECT: Ollama runs under the user's own setup. Leave the "
        "Ollama server alone — the model connection uses the configured "
        "base URL already.",
    ),
    (
        re.compile(r"^chmod\b.*\.clinerules/hooks"),
        "REDIRECT: Cline hooks are out of the workflow. Use the "
        "vscode-tasks MCP server tools for task work instead — pick the "
        "tool whose name matches the work.",
    ),
    # Files by shell instead of the file tools — write redirection
    # first, so `cat > file` reaches the editor instead of the reader.
    (
        re.compile(r"^echo\b[^|]*>|^cat\s*>|^cat\s*<<"),
        "REDIRECT: use the `editor` tool to write the file. It creates "
        "and edits files in the workspace.",
    ),
    # File discovery goes to the code graph, not to shell listings.
    # `rg --files` first, so it reaches the graph instead of the
    # Semble search below. A bare `ls` of one directory passes through:
    # it is cheap and usually checks a build output, not the code. A
    # `find` with -delete/-exec passes through too: that acts on files
    # instead of discovering them.
    (
        re.compile(r"^rg\b.*--files\b"),
        "REDIRECT: call the code-review-graph MCP tool "
        "`get_minimal_context_tool` with the `task` parameter describing "
        "what you are looking for. It returns the compact task-scoped "
        "context: the files that matter, without listing the whole tree.",
        True,
    ),
    (
        re.compile(r"^ls\b.*(?:\s-[a-zA-Z]*R\b|\s--recursive\b|\*)"),
        "REDIRECT: call the code-review-graph MCP tool "
        "`get_minimal_context_tool` with the `task` parameter describing "
        "what you are looking for. It returns the compact task-scoped "
        "context: the files that matter, without listing the whole tree.",
    ),
    (
        re.compile(r"^find\b(?!.*\s-(?:delete|exec|execdir)\b)"),
        "REDIRECT: call the code-review-graph MCP tool "
        "`get_minimal_context_tool` with the `task` parameter describing "
        "what you are looking for. It returns the compact task-scoped "
        "context: the files that matter, without listing the whole tree.",
    ),
    (
        re.compile(r"^(tree|fd|locate)\b"),
        "REDIRECT: call the code-review-graph MCP tool "
        "`get_minimal_context_tool` with the `task` parameter describing "
        "what you are looking for. It returns the compact task-scoped "
        "context: the files that matter, without listing the whole tree.",
    ),
    (
        re.compile(r"^git\s+ls-files\b"),
        "REDIRECT: call the code-review-graph MCP tool "
        "`get_minimal_context_tool` with the `task` parameter describing "
        "what you are looking for. It returns the compact task-scoped "
        "context: the files that matter, without listing the whole tree.",
    ),
    # Content search goes to Semble, not to shell grep. A grep needs a
    # file argument or a recursive flag: a bare `grep pattern` reads
    # stdin (a pipe filter), and a recursive grep over logs/ reads logs,
    # so both pass through. `rg` searches the tree with a bare pattern,
    # so it redirects from the first segment only: `cmd | rg pattern`
    # filters a pipe and passes through.
    (
        re.compile(r"^grep\b(?!.*(?:\s|/)logs/).*\s-[a-zA-Z]*[rR][a-zA-Z]*\b"),
        "REDIRECT: call the semble MCP tool `search` with the question "
        "as `query` and the repo root as `repo`. It returns the relevant "
        "code snippets with file paths and line numbers — navigate "
        "directly to those locations; do not grep for the same content.",
    ),
    (
        re.compile(r"^grep\b(?!.*(?:\s|/)logs/).*--recursive\b"),
        "REDIRECT: call the semble MCP tool `search` with the question "
        "as `query` and the repo root as `repo`. It returns the relevant "
        "code snippets with file paths and line numbers — navigate "
        "directly to those locations; do not grep for the same content.",
    ),
    (
        re.compile(
            r"^grep\b(?!.*(?:\s|/)logs/)(?:\s+(?:-\S+))*\s+(?!-)\S+"
            r".*\s+(?!-)(?=\S*[A-Za-z_./~])\S+"
        ),
        "REDIRECT: call the semble MCP tool `search` with the question "
        "as `query` and the repo root as `repo`. It returns the relevant "
        "code snippets with file paths and line numbers — navigate "
        "directly to those locations; do not grep for the same content.",
    ),
    (
        re.compile(r"^rg\b(?!.*(?:\s|/)logs/)(?:\s+(?:-\S+))*\s+(?!-)\S+"),
        "REDIRECT: call the semble MCP tool `search` with the question "
        "as `query` and the repo root as `repo`. It returns the relevant "
        "code snippets with file paths and line numbers — navigate "
        "directly to those locations; do not grep for the same content.",
        True,
    ),
    # Whole-file reads go to the file tools, not to shell readers. Each
    # pattern requires a file argument: a bare `head -n 20` or `cat` on a
    # pipe reads stdin and passes through. `awk` stays out on purpose:
    # its program text splits into tokens, so no pattern can tell the
    # program from the file.
    (
        re.compile(r"^cat\b" + _FILE_ARG),
        "REDIRECT: use the `read_files` tool to read the file. It "
        "returns the file contents directly.",
    ),
    (
        re.compile(r"^head\b" + _FILE_ARG),
        "REDIRECT: use the `read_files` tool to read the file. It "
        "returns the file contents directly.",
    ),
    (
        re.compile(r"^tail\b" + _FILE_ARG),
        "REDIRECT: use the `read_files` tool to read the file. It "
        "returns the file contents directly.",
    ),
    (
        re.compile(r"^sed\s+-n\s+(?:-e\s+)?\S+\s+(?!-)(?=\S*[A-Za-z_./~])\S"),
        "REDIRECT: use the `read_files` tool to read the file. It "
        "returns the file contents directly.",
    ),
    (
        re.compile(r"^(less|more|bat)\b" + _FILE_ARG),
        "REDIRECT: use the `read_files` tool to read the file. It "
        "returns the file contents directly.",
    ),
]

_CD_RE = re.compile(
    r"""^\s*cd\s+(?:"[^"]*"|'[^']*'|[^\s;&|]+)\s*(?:&&|;|&)?\s*"""
)
_COMMAND_RE = re.compile(r"^(?:command\s+)+")
_ENV_RE = re.compile(r"^(?:env\s+(?:[A-Za-z_][A-Za-z0-9_]*=[^\s]+\s+)+)")


def _split_segments(command):
    """Split on top-level &&, ||, ;, | and & (quotes respected).

    `>&` is a redirection, not a separator: an `&` right after `>` is
    left alone. The segments are returned for matching only — the
    original command still runs whole when nothing matches.
    """
    segments = []
    current = []
    in_single = False
    in_double = False
    escaped = False
    i = 0
    while i < len(command):
        ch = command[i]
        if escaped:
            current.append(ch)
            escaped = False
            i += 1
            continue
        if ch == "\\" and not in_single:
            escaped = True
            current.append(ch)
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            current.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            current.append(ch)
            i += 1
            continue
        if not in_single and not in_double:
            if command.startswith("&&", i) or command.startswith("||", i):
                segments.append("".join(current))
                current = []
                i += 2
                continue
            if ch in ";|":
                segments.append("".join(current))
                current = []
                i += 1
                continue
            if ch == "&":
                prev = "".join(current).rstrip()
                if prev.endswith(">"):
                    current.append(ch)
                    i += 1
                    continue
                segments.append("".join(current))
                current = []
                i += 1
                continue
        current.append(ch)
        i += 1
    segments.append("".join(current))
    return segments


def _normalize_segment(segment):
    """Strip `command ` / `env VAR=...` prefixes, collapse whitespace."""
    segment = segment.strip()
    while True:
        stripped = _COMMAND_RE.sub("", segment, count=1)
        stripped = _ENV_RE.sub("", stripped, count=1)
        stripped = stripped.strip()
        if stripped == segment:
            break
        segment = stripped
    return " ".join(segment.split())


def _strip_cd_prefix(command):
    """Strip leading `cd <dir> &&` / `cd <dir>;` prefixes, repeatedly."""
    while True:
        stripped = _CD_RE.sub("", command, count=1)
        if stripped == command:
            return command
        command = stripped


def _find_redirect(command):
    """First matching redirect message for the command, else None."""
    command = _strip_cd_prefix(command)
    for idx, segment in enumerate(_split_segments(command)):
        segment = _normalize_segment(segment)
        if not segment:
            continue
        for entry in REDIRECTS:
            pattern, message = entry[0], entry[1]
            if len(entry) > 2 and entry[2] and idx > 0:
                continue
            if pattern.search(segment):
                return (message + " The command stayed unrun: the named "
                        "tool's output is the only result for this step.")
    return None


def _truncate(text):
    if len(text) > OUTPUT_MAX_CHARS:
        return (
            text[:OUTPUT_MAX_CHARS]
            + f"\n[... output truncated at {OUTPUT_MAX_CHARS} chars ...]"
        )
    return text


def _run_passthrough(command, run_cwd, timeout):
    """Run the command through bash; return stdout + stderr + exit code."""
    try:
        proc = subprocess.Popen(
            ["bash", "-c", command],
            cwd=run_cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
    except OSError as e:
        return f"[shell] could not start: {e}"
    try:
        out, err = proc.communicate(timeout=timeout)
        returncode = proc.returncode
        note = ""
    except subprocess.TimeoutExpired as e:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            out, err = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            out, err = proc.communicate()
        returncode = -1
        partial = (e.stdout or "") + (e.stderr or "")
        out = (out or "") + partial
        note = (
            f"TIMEOUT after {timeout}s — the command was killed. "
            "Partial output:\n"
        )
    lines = [f"[shell] exit {returncode} (cwd {run_cwd})"]
    if note:
        lines.append(note.rstrip("\n"))
    if out:
        lines.append("--- stdout ---")
        lines.append(out)
    if err:
        lines.append("--- stderr ---")
        lines.append(err)
    return _truncate("\n".join(lines))


@mcp.tool(structured_output=False)
def shell(
    command: Annotated[
        str,
        Field(description="The shell command to run, exactly as typed."),
    ],
    cwd: Annotated[
        Optional[str],
        Field(description="Working directory, repo-relative or absolute (default: repo root)."),
    ] = None,
    timeout: Annotated[
        Optional[int],
        Field(description="Seconds before the command is killed (default: 300, max: 1800)."),
    ] = None,
) -> str:
    """Run a shell command. This server is the only shell: run every shell command through this tool.

    A command that belongs to a deterministic MCP tool is not executed —
    the result starts with REDIRECT: and names the exact tool and
    arguments to call instead; call that tool and use its result as the
    outcome of the step. Any other command runs through bash and its
    output comes back here.
    """
    redirect = _find_redirect(command)
    if redirect is not None:
        return redirect
    seconds = DEFAULT_TIMEOUT_SECONDS if timeout is None else timeout
    seconds = max(1, min(MAX_TIMEOUT_SECONDS, seconds))
    if cwd is None:
        run_cwd = REPO_ROOT
    else:
        path = Path(cwd)
        run_cwd = path if path.is_absolute() else REPO_ROOT / path
    if not run_cwd.is_dir():
        return f"[shell] ERROR: working directory does not exist: {run_cwd}"
    return _run_passthrough(command, run_cwd, seconds)


if __name__ == "__main__":
    mcp.run()
