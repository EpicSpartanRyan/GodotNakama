# Docs RAG

Answer Godot, Nakama, and 20-library questions from the docs RAG in Qdrant.
Query it first, before writing code with those libraries, and ground every
answer in the returned hits.

- Call `query_docs` on the `docs-rag` MCP server (read-only) first.
- Call `get_doc` (source + file from a hit) for the document behind a hit — each call returns ~12000 characters, pass `offset` to keep reading.
- Or run: `$HOME/.godotnakama-rag/venv/bin/python docs/query-rag.py "<question>"`
- The collection is `godotnakama-docs` (22,738 points). A query with zero
  hits means an empty answer: report the empty result.
- Answer Godot/Nakama/library questions from RAG hits. Keep memory and
  the code-search tools for the project's own code: search content with
  `search` on the `semble` MCP server, and ask the code graph with
  `get_minimal_context_tool` or `query_graph_tool` on the
  `code-review-graph` MCP server. The terminal redirects shell greps and
  file listings to those tools — follow the REDIRECT.
- Web search comes second: for Godot, Nakama, and indexed-source questions,
  check the RAG first — empty RAG means web time. For questions outside the
  indexed docs, go straight to the web.

## Scope boundary — what the RAG holds

- The RAG holds framework and library documentation, and that alone: the
  Godot engine docs, the Nakama docs, and the 20 pinned libraries.
- The project's own code, files, RPCs, and identifiers live outside the
  collection. Query the RAG with framework concepts only. A query about
  the project's own code (e.g. "godotnakama go-project backend healthcheck
  rpc") matches zero documents — the project's own code sits outside the
  collection.
- Read the project's own code from the repo files directly, or find it
  with Semble (`search`) and the code graph (`get_minimal_context_tool`,
  `query_graph_tool`). Learn a framework concept (e.g. how Nakama registers an RPC) by
  querying the RAG with the framework concept, using the framework's own
  names for it.
- Errors in the code are the exception to repo grep: they go to
  `workspace_get_diagnostics` on the `blackbox` MCP server (see
  `.clinerules/diagnostics.md`). Diagnostics reports the editor's errors; a
  repo grep only finds the word "error".
- A `query_docs` call with zero useful hits gets one reformulation,
  toward the framework/library concept. After that, read the repo code.
