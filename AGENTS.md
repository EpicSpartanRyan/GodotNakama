# AGENTS.md — GodotNakama

How the local AI-assisted workflow in this repo is set up, so any agent
(or a fresh clone) can reproduce it. The goal: imagination → game with the
least friction possible.

## The environment

- VS Code runs in the devcontainer. **Cline** (`saoudrizwan.claude-dev`) is
  the coding agent; **Godot Tools** (`geequlim.godot-tools`) provides
  GDScript/C# debugging.
- Cline talks to a local model via Ollama:
  - Provider: Ollama — base URL `http://host.docker.internal:11434`
    (NOT `localhost` — inside the container, localhost is the container
    itself and gives ECONNREFUSED; requires "Expose Ollama to the network"
    on in the Ollama app).
  - Plan model: `mimo-v2.6:9b-q4_K_M` (MiMo-V2.6-Distill-Qwen-9B); Act model: `mellum-cline` (Mellum 2.1 12B, Q4_K_M); context window 131072 for both.
  - Cline's config lives in `~/.cline`, mounted as a named volume — it
    survives devcontainer rebuilds.
- Node 22 is installed in the devcontainer.

## Agent skills (gamedev)

- 46 skills from `gamedev-skills/awesome-gamedev-agent-skills` are installed
  in `./.agents/skills/` (project scope; pruned from 80 on 2026-11-29 —
  the other-engine skills were removed), plus `qdrant-clients-sdk` and
  `qdrant-deployment-options` from `qdrant/skills` (48 in
  `skills-lock.json` total; the mnem skill was removed the same day).
  Let the skills router pick the
  2–3 relevant skills per task instead of guessing APIs.
- Only `skills-lock.json` is committed; `.agents/` is gitignored. On a fresh
  clone, restore the exact locked versions with:

  ```sh
  npx skills install
  ```

## Godot MCP (Cline ↔ Godot editor)

- The `godot-mcp` editor plugin (v1.12.18) is installed via
  `client/sample-game/plug.gd`
  (`plug("yanhuifair/godot-mcp", {"tag": "v1.12.18", "dev": true})`) with the
  "Godot: Install Addons" task, and enabled in Godot
  (Project → Project Settings → Plugins → Godot MCP). It is a dev-only
  editor plugin (AGPL-3.0) and does not affect the game's license.
- Godot (v4.7.2 mono) runs inside the devcontainer with its GUI via WSLg.
  The plugin listens on `127.0.0.1:9876` (loopback only) — the editor and
  the MCP server must run in the same container, or the live tools can't
  connect.
- Cline connects to it through its own `cline_mcp_settings.json`
  (Cline panel → MCP Servers → Installed → Configure MCP Servers):

  ```json
  {
    "mcpServers": {
      "godot-mcp": {
        "command": "npx",
        "args": ["-y", "@yanhuifair/godot-mcp", "-p", "/workspaces/GodotNakama/client/sample-game"],
        "disabled": false,
        "autoApprove": ["get_status", "search_tools", "list_scenes"]
      }
    }
  }
  ```

  `-p` must point at the folder containing `project.godot`
  (`client/sample-game`), not the repo root.
- The settings file is versioned at `.vscode/cline_mcp_settings.json`
  and installed by the "MCP: Install Servers" task, which runs as a
  dependency of "Skills and MCP Servers: Install" (first in the
  first-time setup sequence). It only
  copies when `~/.cline/data/settings/cline_mcp_settings.json` does
  not exist yet, so servers added later are never overwritten.
- **Cline does NOT read `.vscode/mcp.json`** — that file is for VS Code /
  GitHub Copilot only (it carries the same `godot-mcp` server entry).
- 386 tools. Use `search_tools` to find the right one and `get_status` to
  check the connection (it reports the project path and whether the editor
  is reachable). 220+ file tools (scenes, scripts, resources) work without
  Godot open; the live editor/runtime tools need the editor running.

## Docs (RAG)

- Answer Godot, Nakama, and 20-library questions from the docs RAG in
  Qdrant. Query it first, before writing code with those libraries, and
  ground every answer in the returned hits.
- Web search comes second: for Godot, Nakama, and indexed-source
  questions, check the RAG first (`query_docs`, then `get_doc` with
  `offset` paging) — empty RAG means web time. For questions outside
  the indexed docs, go straight to the web.
- Scope boundary: the RAG holds framework and library documentation,
  and that alone (Godot docs, Nakama docs, the 20 pinned libraries).
  The project's own code, files, RPCs, and identifiers live outside
  the collection. Query the RAG with framework concepts only. For the
  project's own code, read the repo files directly, or find it with
  Semble (`search`) and the code graph (`get_minimal_context_tool`,
  `query_graph_tool`). Errors in the code are the exception: they go to
  `workspace_get_diagnostics` (see `.clinerules/diagnostics.md`) —
  diagnostics reports the editor's errors; a repo grep only finds the
  word "error".
  To learn how a framework concept works, query the RAG with the
  framework concept, using the framework's own names for it.
- A `query_docs` call with zero useful hits gets one reformulation,
  toward the framework/library concept. After that, read the repo
  code.
- Build it with the reproducible script:
  `bash docs/build-rag.sh` (or the "Docs: Build RAG" task, which
  runs right after "Skills and MCP Servers: Install" in the first-time setup
  sequence).
- `query_docs` searches hybrid: dense vectors + BM25 on the `text`
  payload, fused with RRF — exact class/API names now match. Measure
  it with `python docs/eval-rag-hybrid.py --mode both` (20 queries:
  10 exact-name, 10 semantic; Recall@10/MRR dense vs hybrid).
- Vectors are stored int8-quantized (Scalar, quantile 0.99,
  always_ram) with rescore in the query path (oversampling 2.0,
  hnsw_ef 128) — Recall@10 stays ~1.00 while RAM drops 4x. Re-run
  `python docs/eval-rag-hybrid.py --mode both` after enabling it on
  the live collection to confirm the recall holds.
- The script downloads a pinned Qdrant 1.20.2 binary
  (sha256-verified), starts it as a warm server on
  http://localhost:6333, downloads the Godot + Nakama docs plus the
  20 libraries at pinned commits, stages only .md/.rst/.txt files,
  chunks them, embeds them with Ollama (`nomic-embed-text`,
  768-dim, GPU) and upserts them into the `godotnakama-docs`
  collection, one source at a time.
- Data lives at `$HOME/.godotnakama-rag/qdrant-data` (outside
  version control; never committed). A plain run recreates the
  collection first (fresh deterministic build, no partial state);
  pass `--resume` to keep the existing collection and skip sources
  already done, or `--only <slug>` to re-ingest a single source.
- Ingest prints live progress to the terminal and the log
  (chunks embedded / total + elapsed, at most one line every 5s) —
  embedding a big source like godot-docs takes a while; that is
  normal, not a hang.
- Python deps (`qdrant-client`, `mcp`) live in a uv-managed venv at
  `$HOME/.godotnakama-rag/venv`. uv comes from the devcontainer
  feature (`ghcr.io/jsburckhardt/devcontainer-features/uv:1`, pinned
  0.13.10); the script requires it and does not install it — if uv
  is missing, rebuild the devcontainer and re-run the build.
- Qdrant stays running after the build — queries hit the warm
  server (~0.1s). Stop it with
  `kill $(cat $HOME/.godotnakama-rag/qdrant.pid)` (only if the
  script started it; if a Qdrant was already listening on 6333
  the script leaves it alone).
- Do not assume the collection exists — it is only built after
  running the script; if a query finds nothing, say so instead
  of guessing APIs. Query it with
  `$HOME/.godotnakama-rag/venv/bin/python docs/query-rag.py "<question>"` (Ollama embeddings)
  or with the `query_docs` tool of the `docs-rag` MCP server
  (`docs/query-rag-mcp.py`, stdio, read-only). The server is
  installed by the "MCP: Install Servers" task, next to `godot-mcp`.
  The same server's `get_doc` tool returns one source document (source +
  file from a `query_docs` hit), read from the build's staging directory,
  in ~12000-character pages — pass `offset` to keep reading past the
  first page.
- It ends with three verification searches (Godot CharacterBody2D,
  Nakama realtime match, ark serde JSON serialization).

## Testing

- Unit/input tests use GUT. Simulate input with `Input.action_press()` /
  `Input.parse_input_event()` in test scenes. GUT tests are not visual,
  so they run headless as usual.
- Verifying a change in the game is different: run it the visible way —
  see "Visible by default" below. A headless run (`godot --headless`)
  checks for errors only. Verify a visible change with a visible window.
- Profiling: convert `.nettrace` files first —
  `dotnet-trace convert *.nettrace --format speedscope` — then read the
  JSON.
- Run VS Code tasks with their own tool on the `vscode-tasks` MCP server — see `.clinerules/vscode-tasks.md`. Pick the tool by name (one tool per task), pass inputs as its parameters, and reach for it before retyping the command with `run_commands`; ask the user for missing inputs in chat first. Match the work to the area: Go code in `backend/` IS the Nakama server — test it with `nakama_test`, rebuild the plugin and restart it with `nakama_build_and_restart`; C# and Godot work in `client/sample-game` goes through the Godot tools. Before a build, test, or run task, call `workspace_get_diagnostics` first and fix what it reports (see `.clinerules/diagnostics.md`).
- The terminal MCP server is the only shell: run every shell command through its `terminal__shell` tool — see `.clinerules/terminal.md`. When `terminal__shell` returns a REDIRECT, the command stayed unrun: call the MCP tool it names and report only what that tool returns. Before a build, test, or run command, call `workspace_get_diagnostics` first and fix what it reports (see `.clinerules/diagnostics.md`).

### Visible by default

- Run, test, or check the sample game in a visible window, every time the
  user asks: launch the game (`timeout 30 godot --quit-after 20` from
  `client/sample-game`) or open the editor (`godot -e`). Show the game
  before the user asks for a window.
- Reserve headless runs (`godot --headless`) for error checks: run one
  next to a visible run, or run one when the user asks for headless.
- A running game instance means one already open: tell the user to close
  it first, then launch.
- After the visible run, capture a screenshot of the running game with the
  godot-mcp runtime screenshot tool (`runtime_screenshot`) and show it in
  the reply, so the user sees the change in chat, right there.

### Testing seams (pre-agreed)

A seam is a public interface where a test observes behavior — never
internals. These seams are pre-agreed: use them, do NOT ask the user to
confirm seams before writing a test. If a needed seam is not listed,
pick the closest public interface, use it, and note it in the test or
PR — never block on a question.

Client (C# / Godot):
- `NewScript._Ready()` / `_Process(double)` — scene startup behavior:
  Discord presence is set, no crash on load; test by running the scene.
  Headless is fine here — it is an error-only check, nothing visible to
  verify.
- `DependencyContainer.BuildContainer()` + `Provider.GetRequiredService<T>()`
  — DI registration: `BacktraceClient` and `DiscordRpcClient` singletons
  resolve.
- Assembly-level type checks (existing `GameAssemblyTests` pattern) — a
  script stays attached to the right node type (e.g. `NewScript` is a
  `Node2D`).

Server (Go / Nakama):
- `InitModule` (`backend/main.go`) — module wiring: the `healthcheck`
  RPC is registered.
- `healthcheck.RpcHealthcheck` — RPC behavior: returns
  `{"success":true}` JSON for any payload.
- Pinned-library public APIs (existing `backend/tests/` pattern:
  `ttlcache` Set/Get, `do` Invoke, `ark/ecs` world/filter, S3
  round-trip) — library upgrades keep working; test the library's
  public API, never its internals.

New public entry points (new RPCs, match handlers, client services)
become seams automatically — test at the new public function, never
at internals.

## Diagnostics and debugging

- **Diagnostics (Blackbox):** the `blackbox` extension (`akash-cx.blackbox-debug`) exposes the editor's language servers over MCP. Its `workspace_get_diagnostics` tool reports errors and warnings per file, with line and message — the editor's own view, so it sees Go, C#, and GDScript errors alike. See `.clinerules/diagnostics.md`: call it whenever errors are in question, or before running code, running tests, or building, and again after editing.
- **Debugging (DebugMCP):** the `debugmcp` extension (`ozzafar.debugmcpextension`, maintained by two Microsoft engineers) drives the VS Code debugger through DAP. Its tools cover sessions (`start_debugging`, `stop_debugging`, `restart_debugging`, `get_debug_status`), breakpoints (`add_breakpoint`, `add_logpoint`, `remove_breakpoint`, `clear_all_breakpoints`, `list_breakpoints`), stepping (`step_over`, `step_into`, `step_out`, `continue_execution`, `pause_execution`), and inspection (`list_variable_names`, `get_variables_values`, `evaluate_expression`, `get_debug_output`). See `.clinerules/debugging.md`: debug logic errors under the debugger instead of guessing from logs.
- The split is deliberate: Blackbox answers "what is broken in the code", DebugMCP answers "why it behaves that way". Blackbox also ships debug tools, but this repo debugs with DebugMCP.
- Both servers live in the versioned `.vscode/cline_mcp_settings.json`: `blackbox` runs stdio via `node /home/ubuntu/.blackbox/blackbox-mcp.js` (auto-approves `workspace_get_diagnostics`, timeout 300); `debugmcp` runs streamable HTTP at `http://localhost:3001/mcp` (auto-approves nothing, timeout 300).
