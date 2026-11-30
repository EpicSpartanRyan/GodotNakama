#!/usr/bin/env python3
"""docs/query-rag-mcp.py — MCP server exposing the GodotNakama docs RAG.

Two read-only tools, `query_docs` and `get_doc`: `query_docs` embeds the
question with Ollama (nomic-embed-text, 768-dim) and searches the
`godotnakama-docs` Qdrant collection, returning the top hits with score,
source file and text. `get_doc` returns one source document in
~12000-character pages (pass `offset` to keep reading). Runs over stdio
under the RAG venv python:

    $HOME/.godotnakama-rag/venv/bin/python docs/query-rag-mcp.py

Reuses docs/rag_embed.py (same embedder as query-rag.py) and the same
collection, so results match the CLI query exactly. The server is
long-lived (Cline keeps it running); the embedder and Qdrant client
are created lazily on the first tool call, so `tools/list` works even
when Qdrant or Ollama are down — the error surfaces on the query.

Search is hybrid (docs/rag_search.py): a dense-vector prefetch plus a
BM25 `text` prefetch on the chunk `text` payload, fused with RRF —
exact class and API names now match instead of only near neighbours.
The BM25 index is created once by `docs/ensure-bm25-index.py` (or by
`docs/build-rag.sh` on a fresh build); until it exists, `query_docs`
falls back to dense-only and says so in its reply.
"""

import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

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
from rag_search import BM25IndexMissing, search_dense, search_hybrid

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
# The build stages the indexed doc files under $RAG_DIR/staging/<slug>/
# (build-rag.sh: STAGE_DIR). A query_docs hit's payload "file" is the path
# relative to that dir, so get_doc can hand the full document back.
RAG_DIR = Path(os.environ.get("RAG_DIR", os.path.expanduser("~/.godotnakama-rag")))
STAGE_DIR = RAG_DIR / "staging"
# Source slug -> staging subdir, when it differs from the slug itself.
STAGE_DIR_OVERRIDES = {"nakama-docs-gamesparks": "nakama-docs-gamesparks-split"}
GET_DOC_MAX_CHARS = 12000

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


def _query_docs_impl(query: str, top: int) -> str:
    """The query_docs body, kept plain so tests can call it directly."""
    if not query or not query.strip():
        return "ERROR: empty query — ask about something in the Godot/Nakama docs."
    top = max(1, min(int(top), 10))
    mode_note = None
    try:
        embedder, client = _backends()
        try:
            hits = search_hybrid(client, embedder, COLLECTION, query, top)
        except BM25IndexMissing as e:
            # BM25 index not present yet: dense-only, and say so.
            hits = search_dense(client, embedder, COLLECTION, query, top)
            mode_note = f"Note: hybrid search is off — {e}"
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
        "repo — do not grep for them; use get_doc with a hit's source and "
        "file for the document behind a hit."
    )
    if mode_note:
        lines.append(mode_note)
    return "\n".join(lines)


# structured_output=False: mcp 2.x duplicates the result into
# structuredContent, doubling the tokens per call; plain text is enough.
@mcp.tool(structured_output=False)
def query_docs(query: str, top: int = 3) -> str:
    """Search the GodotNakama documentation RAG for an answer to the user's question.

    The RAG holds the Godot engine docs, the Nakama docs, and the 20 pinned
    libraries of this project, embedded and stored in Qdrant — framework and
    library documentation ONLY. It does NOT contain this repository's own
    code, files, RPCs, or identifiers: NEVER use this tool to look up
    anything specific to this project (its files, functions, RPCs, or names);
    for the project's own code, read the repo files directly. Use this tool
    only when the user asks how something works in Godot, Nakama, or any of
    the libraries, or before writing code with them — for those questions,
    use it instead of guessing from memory or grepping the repo. Returns the
    most relevant documentation chunks, each with a relevance score and its
    source file. If it returns no hits, say so instead of guessing.
    The source documents are indexed in Qdrant only — they are not files
    in this repo, so do not grep the repo for them; if you need the full
    document behind a hit, use get_doc with the hit's source and file.
    If the hits are not useful, do NOT repeat the same query — reformulate
    once toward the framework/library concept; if still nothing useful,
    stop querying and read the repo code.
    Search is hybrid: dense vectors plus BM25 on the chunk text, fused
    with RRF — exact class and API names (e.g. CharacterBody2D,
    HTTPRequest) now match, not just near neighbours.
    """
    return _query_docs_impl(query, top)


@mcp.tool(structured_output=False)
def get_doc(source: str, file: str, offset: int = 0) -> str:
    """Return part of one source document from the docs RAG.

    Use this after `query_docs` when you need the document behind a hit,
    instead of grepping the repo for it. The staged documents are
    framework/library docs only — they never contain this project's own
    code, so never use this tool to look up project-specific files,
    functions, RPCs, or names. `source` and `file` are the exact
    values from a `query_docs` hit (e.g. source "nakama-docs", file
    "docs/nakama/tutorials/unity/pirate-panic/matchmaking.md"). The file is
    read from the build's staging directory — the documents are not in this
    repo. Returns up to ~12000 characters starting at `offset` (default 0,
    the start of the document); the reply states the character range
    returned and the document's total length. Re-calling with the same
    offset returns the same text, so pass a larger offset to keep reading;
    if you only need one section, prefer a more specific `query_docs` call
    instead of paging through the whole document.
    """
    if not source or not source.strip() or not file or not file.strip():
        return "ERROR: get_doc needs a source and a file from a query_docs hit."
    try:
        offset = int(offset)
    except (TypeError, ValueError):
        return f"ERROR: offset must be an integer (got {offset!r})."
    if offset < 0:
        return f"ERROR: offset must be 0 or greater (got {offset})."
    if "/" in source or "\\" in source or source.strip() in (".", ".."):
        return f"ERROR: invalid source: {source!r}"
    stage_subdir = STAGE_DIR_OVERRIDES.get(source, source)
    base = (STAGE_DIR / stage_subdir).resolve()
    try:
        target = (base / file).resolve()
    except (OSError, ValueError) as e:
        return f"ERROR: invalid file path {file!r}: {e}"
    if target != base and base not in target.parents:
        return f"ERROR: file {file!r} is outside the staged docs for {source!r}."
    if not target.is_file():
        return (
            f"ERROR: no staged document {file!r} under source {source!r}. "
            "Use the exact source and file from a query_docs hit."
        )
    try:
        text = target.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return f"ERROR: could not read {file!r}: {e}"
    total = len(text)
    if offset >= total:
        return (
            f"Document {file!r} ({source}) is {total} characters; offset "
            f"{offset} is past the end — nothing more to read."
        )
    end = min(offset + GET_DOC_MAX_CHARS, total)
    if end < total:
        note = (
            f"[chars {offset}–{end} of {total}; more remains — call get_doc "
            f"again with offset={end} to continue.]"
        )
    else:
        note = f"[chars {offset}–{end} of {total}; end of document.]"
    return f"{note}\n\n{text[offset:end]}"


if __name__ == "__main__":
    mcp.run()
