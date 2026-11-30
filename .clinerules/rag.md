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
