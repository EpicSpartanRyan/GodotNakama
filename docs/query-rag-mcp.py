#!/usr/bin/env python3
"""docs/query-rag-mcp.py — MCP server exposing the GodotNakama docs RAG.

One read-only tool, `query_docs`: embed the question with Ollama
(nomic-embed-text, 768-dim) and search the `godotnakama-docs` Qdrant
collection, returning the top hits with score, source file and text.
Runs over stdio under the RAG venv python:

    $HOME/.godotnakama-rag/venv/bin/python docs/query-rag-mcp.py

Reuses docs/rag_embed.py (same embedder as query-rag.py) and the same
collection, so results match the CLI query exactly. The server is
long-lived (Cline keeps it running); the embedder and Qdrant client
are created lazily on the first tool call, so `tools/list` works even
when Qdrant or Ollama are down — the error surfaces on the query.
"""

import os
import sys
import urllib.error
import urllib.request

# qdrant-client (httpx) breaks on bracketed IPv6 entries in NO_PROXY
# (PoC gotcha: `Invalid port: ':1]'`). Keep proxy bypass minimal.
os.environ["NO_PROXY"] = "localhost,127.0.0.1"
os.environ["no_proxy"] = "localhost,127.0.0.1"

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qdrant_client import QdrantClient

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as MCPServer

from rag_embed import get_embedder

QDRANT_URL = os.environ.get("QDRANT_URL", "http://localhost:6333")
COLLECTION = os.environ.get("RAG_COLLECTION", "godotnakama-docs")
EMBEDDER_KIND = os.environ.get("RAG_EMBEDDER", "ollama")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "nomic-embed-text")
# Same candidates as docs/build-rag.sh (OLLAMA_URLS): env override first,
# then the host Ollama as seen from the devcontainer, then localhost.
OLLAMA_URL_CANDIDATES = [
    os.environ.get("OLLAMA_URL", ""),
    "http://host.docker.internal:11434",
    "http://localhost:11434",
]

mcp = MCPServer("godotnakama-docs")

_embedder = None
_client = None
_ollama_url = None


def _resolve_ollama_url() -> str:
    """First reachable Ollama server, same order as build-rag.sh."""
    global _ollama_url
    if _ollama_url:
        return _ollama_url
    for url in OLLAMA_URL_CANDIDATES:
        if not url:
            continue
        try:
            req = urllib.request.Request(url + "/api/tags", method="GET")
            with urllib.request.urlopen(req, timeout=3) as resp:
                if resp.status == 200:
                    _ollama_url = url
                    return url
        except (urllib.error.URLError, OSError, TimeoutError):
            continue
    raise RuntimeError(
        "no Ollama server reachable (tried: host.docker.internal:11434, "
        "localhost:11434). Ollama must be running on the host. Override "
        "with OLLAMA_URL=http://host:11434"
    )


def _backends():
    """Lazily build (embedder, client); created once per server lifetime."""
    global _embedder, _client
    if _embedder is None:
        _embedder = get_embedder(
            EMBEDDER_KIND,
            ollama_url=_resolve_ollama_url() if EMBEDDER_KIND == "ollama" else None,
            ollama_model=OLLAMA_MODEL,
        )
    if _client is None:
        _client = QdrantClient(url=QDRANT_URL)
    return _embedder, _client


# structured_output=False: mcp 2.x duplicates the result into
# structuredContent, doubling the tokens per call; plain text is enough.
@mcp.tool(structured_output=False)
def query_docs(query: str, top: int = 3) -> str:
    """Search the GodotNakama documentation RAG for an answer to the user's question.

    The RAG holds the Godot engine docs, the Nakama docs, and the 20 pinned
    libraries of this project, embedded and stored in Qdrant. Use this tool
    whenever the user asks how something works in Godot, Nakama, or any of
    the libraries, or before writing code with them — instead of guessing
    from memory or grepping the repo. Returns the most relevant
    documentation chunks, each with a relevance score and its source file.
    If it returns no hits, say so instead of guessing.
    The source documents are indexed in Qdrant only — they are not files
    in this repo, so do not grep the repo for them; if you need more
    detail, call this tool again with a more specific question.
    """
    if not query or not query.strip():
        return "ERROR: empty query — ask about something in the Godot/Nakama docs."
    top = max(1, min(int(top), 10))
    try:
        embedder, client = _backends()
        (qvec,) = embedder.embed([query])
        hits = client.query_points(
            collection_name=COLLECTION,
            query=list(map(float, qvec)),
            limit=top,
        ).points
    except Exception as e:  # noqa: BLE001 - surface as text, keep the server alive
        return f"ERROR: docs RAG query failed: {e}"
    if not hits:
        return (
            f"No hits in the docs RAG (collection {COLLECTION}) for "
            f"{query!r}. The collection may not be built yet — run "
            "bash docs/build-rag.sh — or the question may be outside the "
            "indexed docs. Say so instead of guessing."
        )
    lines = [f"Top {len(hits)} hit(s) for {query!r} (collection {COLLECTION}):"]
    for i, h in enumerate(hits, 1):
        text = (h.payload.get("text", "") or "").strip().replace("\n", " ")
        lines.append(
            f"{i}. score {h.score:.4f} — {h.payload.get('source')} — "
            f"{h.payload.get('file')}\n   {text[:1000]}"
        )
    lines.append(
        "Note: source docs are indexed in Qdrant only, not files in this "
        "repo — do not grep for them; call query_docs again with a more "
        "specific question if you need more."
    )
    return "\n".join(lines)


if __name__ == "__main__":
    mcp.run()
