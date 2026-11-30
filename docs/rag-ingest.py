#!/usr/bin/env python3
"""Ingest one staged source directory into the Qdrant docs RAG.

Staging rules (same as docs/build-rag.sh): only .md/.rst/.txt files,
nested directories included. Each file is chunked deterministically
(see chunk_text), embedded, and upserted with payload
{source, file, chunk_index, text}. Point IDs are deterministic UUIDv5s
of (collection, source, file, chunk_index), so re-ingesting a source
replaces its chunks instead of duplicating them.

Embeddings come from rag_embed: Ollama (default, production) or local
ONNX MiniLM (RAG_EMBEDDER=onnx / --embedder onnx, testing only).
The collection is created with the embedder's vector size if missing.
"""
import argparse
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path

# qdrant-client (httpx) breaks on bracketed IPv6 entries in NO_PROXY
# (PoC gotcha: `Invalid port: ':1]'`). Keep proxy bypass minimal.
os.environ["NO_PROXY"] = "localhost,127.0.0.1"
os.environ["no_proxy"] = "localhost,127.0.0.1"

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qdrant_client import QdrantClient
from qdrant_client.models import (
    Distance,
    PointStruct,
    ScalarQuantization,
    ScalarQuantizationConfig,
    ScalarType,
    VectorParams,
)

from rag_embed import dims_for, get_embedder

MAX_CHARS = 2000  # ~500 tokens
SOURCE_EXTS = {".md", ".rst", ".txt"}
UPSERT_BATCH = 100

# Scalar int8 quantization: 4x less RAM than float32 with Recall@10
# ~1.00 once the query path rescores (docs/rag_search.py SEARCH_PARAMS).
# Original vectors stay stored — rescore needs them. quantile 0.99 is
# Qdrant's default; always_ram keeps the ~17 MB of quantized vectors
# for 22,738 points in RAM. Existing collections get it from
# build-rag.sh reset_collection or an update_collection call — see the
# PR body for the live commands.
QUANTIZATION_CONFIG = ScalarQuantization(
    scalar=ScalarQuantizationConfig(
        type=ScalarType.INT8, quantile=0.99, always_ram=True
    )
)

HEADER_RE = re.compile(r"^(#{1,6}\s+.*)$", re.MULTILINE)


def split_sections(text: str) -> list[str]:
    """Split on ATX headers, keeping each header with its section."""
    parts = HEADER_RE.split(text)
    # split() with a group returns [pre, header, body, header, body, ...]
    sections: list[str] = []
    pre = parts[0].strip()
    if pre:
        sections.append(pre)
    for i in range(1, len(parts), 2):
        header = parts[i].strip()
        body = parts[i + 1].strip() if i + 1 < len(parts) else ""
        sections.append((header + "\n" + body).strip())
    return [s for s in sections if s]


def chunk_text(text: str) -> list[str]:
    chunks: list[str] = []
    for section in split_sections(text):
        paragraphs = [p.strip() for p in section.split("\n\n") if p.strip()]
        current = ""
        for para in paragraphs:
            # hard-split an over-long single paragraph at the limit
            while len(para) > MAX_CHARS:
                if current:
                    chunks.append(current)
                    current = ""
                chunks.append(para[:MAX_CHARS])
                para = para[MAX_CHARS:]
            candidate = (current + "\n\n" + para).strip() if current else para
            if len(candidate) > MAX_CHARS and current:
                chunks.append(current)
                current = para
            else:
                current = candidate
        if current:
            chunks.append(current)
    return chunks


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source-dir", required=True)
    ap.add_argument("--source-slug", required=True)
    ap.add_argument("--qdrant-url", default="http://localhost:6333")
    ap.add_argument("--collection", default="godotnakama-docs")
    ap.add_argument("--embedder", default=os.environ.get("RAG_EMBEDDER", "ollama"))
    ap.add_argument("--ollama-url", default=os.environ.get("OLLAMA_URL", ""))
    ap.add_argument("--ollama-model", default="nomic-embed-text")
    ap.add_argument("--onnx-model-dir", default=None)
    ap.add_argument("--recreate", action="store_true")
    args = ap.parse_args()

    t0 = time.monotonic()
    src = Path(args.source_dir)
    files = sorted(
        p for p in src.rglob("*")
        if p.is_file() and p.suffix.lower() in SOURCE_EXTS
    )
    all_chunks: list[dict] = []
    skipped_files: list[str] = []
    for f in files:
        try:
            text = f.read_text(encoding="utf-8")
        except Exception as e:
            # One bad file must not abort the whole source: skip it loudly.
            print(f"WARN: skipping unreadable file {f}: {e}", file=sys.stderr)
            skipped_files.append(str(f.relative_to(src)))
            continue
        rel = str(f.relative_to(src))
        for idx, chunk in enumerate(chunk_text(text)):
            all_chunks.append(
                {"source": args.source_slug, "file": rel, "chunk_index": idx, "text": chunk}
            )
    t_chunked = time.monotonic()

    embedder = get_embedder(
        args.embedder,
        ollama_url=args.ollama_url,
        ollama_model=args.ollama_model,
        onnx_model_dir=args.onnx_model_dir,
    )
    dims = dims_for(args.embedder)
    t_model = time.monotonic()
    model_name = args.ollama_model if args.embedder == "ollama" else "all-MiniLM-L6-v2 (onnx)"
    print(
        f"[{args.source_slug}] embedding {len(all_chunks)} chunks from {len(files)} files "
        f"with {model_name} — this may take a while...",
        flush=True,
    )
    last_progress = [0.0]  # seconds since t0 of the last progress line

    def on_progress(done: int, total: int) -> None:
        now = time.monotonic() - t0
        if done < total and now - last_progress[0] < 5.0:
            return  # throttle: at most one line every 5s (plus the final one)
        last_progress[0] = now
        pct = (100.0 * done / total) if total else 100.0
        print(
            f"[{args.source_slug}] embedding: {done}/{total} chunks ({pct:.0f}%) — {now:.0f}s elapsed",
            flush=True,
        )

    texts = [c["text"] for c in all_chunks]
    vectors = embedder.embed(texts, progress=on_progress) if texts else []
    t_embedded = time.monotonic()
    print(
        f"[{args.source_slug}] embedded {len(all_chunks)} chunks in {t_embedded - t_model:.1f}s — upserting...",
        flush=True,
    )

    client = QdrantClient(url=args.qdrant_url)
    if args.recreate:
        client.recreate_collection(
            collection_name=args.collection,
            vectors_config=VectorParams(size=dims, distance=Distance.COSINE),
            quantization_config=QUANTIZATION_CONFIG,
        )
    else:
        try:
            client.get_collection(collection_name=args.collection)
        except Exception:
            client.create_collection(
                collection_name=args.collection,
                vectors_config=VectorParams(size=dims, distance=Distance.COSINE),
                quantization_config=QUANTIZATION_CONFIG,
            )
    points = [
        PointStruct(
            id=str(
                uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"{args.collection}:{args.source_slug}:{all_chunks[i]['file']}:{all_chunks[i]['chunk_index']}",
                )
            ),
            vector=list(map(float, vectors[i])),
            payload=all_chunks[i],
        )
        for i in range(len(all_chunks))
    ]
    for i in range(0, len(points), UPSERT_BATCH):
        client.upsert(collection_name=args.collection, points=points[i : i + UPSERT_BATCH])
    t_upserted = time.monotonic()

    summary = {
        "source": args.source_slug,
        "collection": args.collection,
        "files": [str(f.relative_to(src)) for f in files],
        "file_count": len(files),
        "chunk_count": len(all_chunks),
        "vector_count": len(points),
        "skipped_files": skipped_files,
        "model": model_name,
        "dims": dims,
        "timings_s": {
            "read_and_chunk": round(t_chunked - t0, 3),
            "model_load": round(t_model - t_chunked, 3),
            "embed": round(t_embedded - t_model, 3),
            "upsert": round(t_upserted - t_embedded, 3),
            "total": round(t_upserted - t0, 3),
        },
    }
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
