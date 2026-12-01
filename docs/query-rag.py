#!/usr/bin/env python3
"""Query the Qdrant docs RAG: embed the question, search, print top hits.

Reports the first query (fresh process: model load + embed + round trip)
and, with --repeat N, N warm repeat queries in the same process (model
already loaded, server already warm), with the median of the warm runs.
Embeddings come from rag_embed: Ollama (default) or local ONNX MiniLM
(RAG_EMBEDDER=onnx / --embedder onnx, testing only).
"""
import argparse
import json
import os
import statistics
import sys
import time

# qdrant-client (httpx) breaks on bracketed IPv6 entries in NO_PROXY
# (PoC gotcha: `Invalid port: ':1]'`). Keep proxy bypass minimal.
os.environ["NO_PROXY"] = "localhost,127.0.0.1"
os.environ["no_proxy"] = "localhost,127.0.0.1"

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qdrant_client import QdrantClient

from rag_embed import get_embedder
from rag_search import SEARCH_PARAMS


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("query")
    ap.add_argument("--qdrant-url", default="http://localhost:6333")
    ap.add_argument("--collection", default="godotnakama-docs")
    ap.add_argument("--top", type=int, default=3)
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--embedder", default=os.environ.get("RAG_EMBEDDER", "ollama"))
    ap.add_argument("--ollama-url", default=os.environ.get("OLLAMA_URL", ""))
    ap.add_argument("--ollama-model", default="nomic-embed-text")
    ap.add_argument("--onnx-model-dir", default=None)
    args = ap.parse_args()

    t0 = time.monotonic()
    embedder = get_embedder(
        args.embedder,
        ollama_url=args.ollama_url,
        ollama_model=args.ollama_model,
        onnx_model_dir=args.onnx_model_dir,
    )
    t_model = time.monotonic()
    client = QdrantClient(url=args.qdrant_url)

    latencies: list[float] = []
    last_hits = None
    for _ in range(max(args.repeat, 1)):
        q0 = time.monotonic()
        (qvec,) = embedder.embed([args.query])
        hits = client.query_points(
            collection_name=args.collection,
            query=list(map(float, qvec)),
            search_params=SEARCH_PARAMS,
            limit=args.top,
        ).points
        latencies.append(time.monotonic() - q0)
        last_hits = hits

    result = {
        "query": args.query,
        "collection": args.collection,
        "model": args.ollama_model if args.embedder == "ollama" else "all-MiniLM-L6-v2 (onnx)",
        "model_load_s": round(t_model - t0, 3),
        "first_query_s": round(latencies[0], 3),
        "warm_queries_s": [round(x, 3) for x in latencies],
        "warm_p50_s": round(statistics.median(latencies), 3),
        "top_hits": [
            {
                "score": round(h.score, 4),
                "source": h.payload.get("source"),
                "file": h.payload.get("file"),
                "chunk_index": h.payload.get("chunk_index"),
                "text": h.payload.get("text", "")[:300],
            }
            for h in last_hits
        ],
    }
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
