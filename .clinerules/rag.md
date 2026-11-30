# Docs RAG

When answering questions about Godot, Nakama, or any of the 20 libraries
— or before writing code with them — query the docs RAG in Qdrant first,
and ground the answer in the returned hits.

- Prefer the `query_docs` tool of the `docs-rag` MCP server (read-only).
- Use `get_doc` (source + file from a hit) for the document behind a hit — it returns ~12000 characters per call, pass `offset` to continue reading.
- Or run: `$HOME/.godotnakama-rag/venv/bin/python docs/query-rag.py "<question>"`
- The collection is `godotnakama-docs` (22,738 points). If a query finds
  nothing, say so instead of guessing APIs.
- Never answer Godot/Nakama/library questions from memory or by grepping
  the repo when the RAG is available.
- Web search comes second, and only when it applies: for Godot, Nakama,
  or indexed-source questions, check the RAG first — if it has no answer,
  use the web. For questions outside the indexed docs, go to the web
  directly without touching the RAG.

## Scope boundary — what the RAG does NOT hold

- The RAG holds framework and library documentation ONLY: the Godot
  engine docs, the Nakama docs, and the 20 pinned libraries.
- It does NOT contain this repository's own code, files, RPCs, or
  identifiers. NEVER search the RAG for anything specific to this
  project — a query about the project's own code (e.g. "godotnakama
  go-project backend healthcheck rpc") can never match, because the
  project's own code is not in the collection.
- For the project's own code, read the repo files directly (or grep
  the repo). To learn how a framework concept works (e.g. how Nakama
  registers an RPC), query the RAG with the framework concept, not
  the project's names for it.
- If `query_docs` returns nothing useful, do NOT repeat the same
  query. Reformulate once toward the framework/library concept; if
  it still returns nothing useful, stop querying and read the repo
  code.
