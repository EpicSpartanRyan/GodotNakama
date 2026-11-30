#!/usr/bin/env python3
"""Create the BM25 full-text index on the docs RAG collection (one shot).

The index builds from the payload already stored in Qdrant — no
re-ingest, no re-embedding. Run once on the live collection after
merging the hybrid-search change, then reload the docs-rag MCP server
so `query_docs` uses it:

    $HOME/.godotnakama-rag/venv/bin/python docs/ensure-bm25-index.py

A fresh `bash docs/build-rag.sh` creates the index as part of the
collection reset, so this script is only needed for a collection that
already exists. Idempotent: exits 0 and reports "already present" when
the index is there.
"""

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qdrant_client import QdrantClient

from rag_search import ensure_bm25_index


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--qdrant-url", default="http://localhost:6333")
    ap.add_argument("--collection", default="godotnakama-docs")
    args = ap.parse_args()
    client = QdrantClient(url=args.qdrant_url)
    try:
        print(ensure_bm25_index(client, args.collection))
    except Exception as e:  # noqa: BLE001 - CLI: report and exit non-zero
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
