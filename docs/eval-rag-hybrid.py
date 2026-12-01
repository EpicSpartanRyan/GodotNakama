#!/usr/bin/env python3
"""Measure Recall@10 and MRR of the docs RAG: dense-only vs hybrid BM25+RRF.

20 queries: 10 exact-name (symbols/APIs — the ones dense search misses)
and 10 semantic (concepts). Each query has an expected (source,
file-substring): a hit counts when its source matches and the substring
appears in its file path. Expectations are best-effort — edit QUERIES
below if one is wrong; per-query results make a wrong expectation
visible instead of silently dragging the score.

Run after merging, against the LIVE Qdrant in the devcontainer. The
eval measures the baseline itself: --mode dense runs the old path, so
one `--mode both` run gives the before/after on identical queries,
same embedder, same process:

    $HOME/.godotnakama-rag/venv/bin/python docs/eval-rag-hybrid.py --mode both

Revert criterion: if Recall@10 on the 10 exact-name queries does not
rise, revert the hybrid and keep dense-only (see the PR body).

Needs Ollama (nomic-embed-text) and a warm Qdrant on localhost:6333.
Hybrid mode needs the BM25 text index — run
`docs/ensure-bm25-index.py` first if it reports it missing.
"""

import argparse
import json
import os
import sys

# qdrant-client (httpx) breaks on bracketed IPv6 entries in NO_PROXY
# (PoC gotcha: `Invalid port: ':1]'`). Keep proxy bypass minimal.
os.environ["NO_PROXY"] = "localhost,127.0.0.1"
os.environ["no_proxy"] = "localhost,127.0.0.1"

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qdrant_client import QdrantClient

from rag_embed import get_embedder
from rag_search import BM25IndexMissing, bm25_index_status, search_dense, search_hybrid

TOP = 10

# Each entry: the question, the source slug it must come from, and a
# substring of the file path that must appear in the hit. "exact" queries
# name a symbol/API; "semantic" queries ask a concept.
QUERIES = [
    # --- exact-name (dense search misses these) ---
    {"kind": "exact", "q": "CharacterBody2D move_and_slide", "source": "godot-docs", "file_contains": "class_characterbody2d"},
    {"kind": "exact", "q": "Node2D position rotation scale", "source": "godot-docs", "file_contains": "class_node2d"},
    {"kind": "exact", "q": "Area2D body_entered signal", "source": "godot-docs", "file_contains": "class_area2d"},
    {"kind": "exact", "q": "RigidBody2D gravity scale", "source": "godot-docs", "file_contains": "class_rigidbody2d"},
    {"kind": "exact", "q": "AnimationPlayer play animation", "source": "godot-docs", "file_contains": "class_animationplayer"},
    {"kind": "exact", "q": "GPUParticles2D emitting amount", "source": "godot-docs", "file_contains": "class_gpuparticles2d"},
    {"kind": "exact", "q": "TileMap set_cell tile", "source": "godot-docs", "file_contains": "class_tilemap"},
    {"kind": "exact", "q": "HTTPRequest request timeout", "source": "godot-docs", "file_contains": "class_httprequest"},
    {"kind": "exact", "q": "Nakama matchmaking", "source": "nakama-docs", "file_contains": "matchmaking"},
    {"kind": "exact", "q": "Nakama RPC function", "source": "nakama-docs", "file_contains": "rpc"},
    # --- semantic (concepts; dense search should already do well) ---
    {"kind": "semantic", "q": "how to create a CharacterBody2D player", "source": "godot-docs", "file_contains": "characterbody2d"},
    {"kind": "semantic", "q": "Nakama realtime multiplayer match", "source": "nakama-docs", "file_contains": "match"},
    {"kind": "semantic", "q": "ark serde JSON serialization ECS", "source": "ark-serde", "file_contains": "serde"},
    {"kind": "semantic", "q": "Godot scene tree add_child node", "source": "godot-docs", "file_contains": "scenetree"},
    {"kind": "semantic", "q": "Godot input action pressed", "source": "godot-docs", "file_contains": "input"},
    {"kind": "semantic", "q": "Nakama storage write read objects", "source": "nakama-docs", "file_contains": "storage"},
    {"kind": "semantic", "q": "testcontainers Go start container", "source": "testcontainers-go", "file_contains": "container"},
    {"kind": "semantic", "q": "GUT Godot unit testing framework", "source": "gut", "file_contains": "test"},
    {"kind": "semantic", "q": "Discord RPC rich presence", "source": "discordrpc", "file_contains": "rpc"},
    {"kind": "semantic", "q": "Backtrace error reporting crash", "source": "backtrace", "file_contains": "backtrace"},
]


def first_expected_rank(hits, source: str, file_contains: str):
    """1-based rank of the first hit matching (source, file substring)."""
    for i, h in enumerate(hits, 1):
        payload = h.payload or {}
        if payload.get("source") == source and file_contains in (payload.get("file") or ""):
            return i
    return None


def recall_at_k(ranks, k: int) -> float:
    """Fraction of queries with an expected hit at rank <= k."""
    if not ranks:
        return 0.0
    return sum(1 for r in ranks if r is not None and r <= k) / len(ranks)


def mrr(ranks) -> float:
    """Mean reciprocal rank (0 for a miss)."""
    if not ranks:
        return 0.0
    return sum((1.0 / r) if r is not None else 0.0 for r in ranks) / len(ranks)


def run_mode(client, embedder, collection: str, mode: str, queries, top: int) -> dict:
    """Run every query in one mode; returns per-query ranks + aggregates."""
    ranks = []
    per_query = []
    for entry in queries:
        if mode == "hybrid":
            hits = search_hybrid(client, embedder, collection, entry["q"], top)
        else:
            hits = search_dense(client, embedder, collection, entry["q"], top)
        rank = first_expected_rank(hits, entry["source"], entry["file_contains"])
        ranks.append(rank)
        per_query.append({**entry, "rank": rank})
    by_kind = {}
    for kind in ("exact", "semantic"):
        kind_ranks = [r for r, e in zip(ranks, queries) if e["kind"] == kind]
        by_kind[kind] = {
            "recall@10": round(recall_at_k(kind_ranks, top), 3),
            "mrr": round(mrr(kind_ranks), 3),
            "n": len(kind_ranks),
        }
    return {
        "mode": mode,
        "recall@10": round(recall_at_k(ranks, top), 3),
        "mrr": round(mrr(ranks), 3),
        "by_kind": by_kind,
        "per_query": per_query,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Recall@10/MRR: dense vs hybrid.")
    ap.add_argument("--qdrant-url", default="http://localhost:6333")
    ap.add_argument("--collection", default="godotnakama-docs")
    ap.add_argument("--ollama-url", default=os.environ.get("OLLAMA_URL", ""))
    ap.add_argument("--ollama-model", default="nomic-embed-text")
    ap.add_argument("--embedder", default=os.environ.get("RAG_EMBEDDER", "ollama"))
    ap.add_argument("--mode", choices=["dense", "hybrid", "both"], default="both")
    ap.add_argument("--top", type=int, default=TOP)
    ap.add_argument("--queries-file", default=None,
                    help="JSON list of {kind, q, source, file_contains} to use instead of QUERIES")
    args = ap.parse_args()

    queries = QUERIES
    if args.queries_file:
        with open(args.queries_file, encoding="utf-8") as f:
            queries = json.load(f)

    top = args.top

    embedder = get_embedder(
        args.embedder,
        ollama_url=args.ollama_url or None,
        ollama_model=args.ollama_model,
    )
    client = QdrantClient(url=args.qdrant_url)
    try:
        client.get_collection(collection_name=args.collection)
    except Exception as e:  # noqa: BLE001 - CLI: report and exit non-zero
        print(f"ERROR: cannot reach collection {args.collection!r} at {args.qdrant_url}: {e}",
              file=sys.stderr)
        return 1

    # Report the collection's quantization so the numbers are read
    # against the right configuration (int8 + rescore vs float32).
    try:
        info = client.get_collection(collection_name=args.collection)
        quant = info.config.quantization_config
        print(f"collection {args.collection!r}: quantization={quant if quant is not None else 'none (float32 vectors)'}")
    except Exception:  # noqa: BLE001 - CLI: status is informational only
        print(f"collection {args.collection!r}: quantization status unknown")

    modes = ["dense", "hybrid"] if args.mode == "both" else [args.mode]
    results = {}
    for mode in modes:
        if mode == "hybrid":
            available, detail = bm25_index_status(client, args.collection)
            if not available:
                print(f"ERROR: hybrid mode needs the BM25 index ({detail}); run "
                      "`python docs/ensure-bm25-index.py` first.", file=sys.stderr)
                if args.mode == "both":
                    print("dense results below; hybrid SKIPPED.", file=sys.stderr)
                    results["hybrid"] = {"mode": "hybrid", "skipped": detail}
                    continue
                return 1
        try:
            results[mode] = run_mode(client, embedder, args.collection, mode, queries, top)
        except BM25IndexMissing as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 1
        except Exception as e:  # noqa: BLE001 - CLI: report and exit non-zero
            print(f"ERROR: {mode} run failed: {e}", file=sys.stderr)
            return 1

    for mode, res in results.items():
        if res.get("skipped"):
            print(f"\n== {mode}: SKIPPED ({res['skipped']}) ==")
            continue
        print(f"\n== {mode}: Recall@10 {res['recall@10']:.3f}  MRR {res['mrr']:.3f} "
              f"(exact {res['by_kind']['exact']['recall@10']:.3f} / "
              f"semantic {res['by_kind']['semantic']['recall@10']:.3f}) ==")
        for i, pq in enumerate(res["per_query"], 1):
            rank = f"#{pq['rank']}" if pq["rank"] is not None else "miss"
            print(f"  {pq['kind']:<8} {i:>2} {rank:<5} {pq['q']}")
    if "dense" in results and "hybrid" in results and not results["hybrid"].get("skipped"):
        d, h = results["dense"], results["hybrid"]
        print(f"\n== delta (hybrid - dense): Recall@10 {h['recall@10'] - d['recall@10']:+.3f} "
              f"(exact {h['by_kind']['exact']['recall@10'] - d['by_kind']['exact']['recall@10']:+.3f}) "
              f"MRR {h['mrr'] - d['mrr']:+.3f} ==")
        if h["by_kind"]["exact"]["recall@10"] <= d["by_kind"]["exact"]["recall@10"]:
            print("NOTE: exact-name Recall@10 did not rise — per the PR, "
                  "revert the hybrid and keep dense-only.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
