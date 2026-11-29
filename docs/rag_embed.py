"""Embedders for the GodotNakama docs RAG (Qdrant).

Two backends, one interface (``embed(texts) -> list[list[float]]``):

- ollama (default, production): POST /api/embed to the Ollama server
  (nomic-embed-text, 768-dim, GPU on Bryan's machine). If the batch
  endpoint is unavailable (older Ollama), falls back to per-text
  /api/embeddings. Uses only the standard library (urllib).
- onnx (testing only): local all-MiniLM-L6-v2 ONNX (Xenova), 384-dim,
  CPU. Exists so the ingest pipeline can be smoke-tested on a machine
  without Ollama. Not the production path; it needs the model files in
  ~/.cache/huggingface (same layout the old setup pre-seeded) and the
  onnxruntime + tokenizers + numpy packages.
"""

import json
import os
import urllib.error
import urllib.request

OLLAMA_MODEL_DEFAULT = "nomic-embed-text"
OLLAMA_DIMS = 768
ONNX_DIMS = 384


def dims_for(embedder: str) -> int:
    """Vector size for the embedder kind ('ollama' -> 768, 'onnx' -> 384)."""
    return ONNX_DIMS if embedder == "onnx" else OLLAMA_DIMS


def _post_json(url: str, payload: dict, timeout: int = 300) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


class OllamaEmbedder:
    def __init__(self, base_url: str, model: str = OLLAMA_MODEL_DEFAULT):
        if not base_url:
            raise ValueError("Ollama base URL is required for the ollama embedder")
        self.base_url = base_url.rstrip("/")
        self.model = model
        self._use_batch = True  # /api/embed; set False on first 404
        self._probed_batch = False

    def _embed_batch(self, texts: list[str]) -> list[list[float]]:
        if not self._probed_batch:
            self._probed_batch = True
            try:
                resp = _post_json(
                    self.base_url + "/api/embed",
                    {"model": self.model, "input": texts},
                    timeout=300,
                )
                return [list(map(float, v)) for v in resp["embeddings"]]
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    raise
                self._use_batch = False  # older Ollama: legacy endpoint
        if self._use_batch:
            resp = _post_json(
                self.base_url + "/api/embed",
                {"model": self.model, "input": texts},
                timeout=300,
            )
            return [list(map(float, v)) for v in resp["embeddings"]]
        out: list[list[float]] = []
        for text in texts:
            resp = _post_json(
                self.base_url + "/api/embeddings",
                {"model": self.model, "prompt": text},
                timeout=300,
            )
            out.append(list(map(float, resp["embedding"])))
        return out

    def embed(self, texts: list[str], progress=None) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), 32):
            out.extend(self._embed_batch(texts[i : i + 32]))
            if progress is not None:
                progress(len(out), len(texts))
        return out


class OnnxEmbedder:
    """all-MiniLM-L6-v2 ONNX (Xenova) via onnxruntime. Testing only."""

    MAX_LEN = 256  # sentence-transformers canonical max_seq_length
    BATCH = 32

    def __init__(self, model_dir: str | None = None):
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self._np = np
        if model_dir is None:
            model_dir = (
                os.path.expanduser("~")
                + "/.cache/huggingface/hub/models--Xenova--all-MiniLM-L6-v2/resolve/main"
            )
        model_path = os.path.join(model_dir, "onnx", "model.onnx")
        tokenizer_path = os.path.join(model_dir, "tokenizer.json")
        if not os.path.exists(model_path):
            raise FileNotFoundError(f"ONNX model not found: {model_path}")
        if not os.path.exists(tokenizer_path):
            raise FileNotFoundError(f"tokenizer not found: {tokenizer_path}")
        self.tokenizer = Tokenizer.from_file(tokenizer_path)
        self.tokenizer.enable_padding(pad_id=0, pad_token="[PAD]")
        self.tokenizer.enable_truncation(max_length=self.MAX_LEN)
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = os.cpu_count() or 1
        opts.inter_op_num_threads = 1
        self.session = ort.InferenceSession(
            model_path, opts, providers=["CPUExecutionProvider"]
        )

    def embed(self, texts: list[str], progress=None) -> list[list[float]]:
        np = self._np
        out: list[list[float]] = []
        for i in range(0, len(texts), self.BATCH):
            batch = texts[i : i + self.BATCH]
            enc = self.tokenizer.encode_batch(batch)
            input_ids = np.array([e.ids for e in enc], dtype=np.int64)
            attn = np.array([e.attention_mask for e in enc], dtype=np.int64)
            token_type = np.zeros_like(input_ids)
            hidden = self.session.run(
                None,
                {
                    "input_ids": input_ids,
                    "attention_mask": attn,
                    "token_type_ids": token_type,
                },
            )[0]
            mask = attn[..., None].astype(np.float32)
            summed = (hidden * mask).sum(axis=1)
            counts = mask.sum(axis=1)
            mean = summed / np.maximum(counts, 1.0)
            norms = np.linalg.norm(mean, axis=1, keepdims=True)
            out.extend((mean / np.maximum(norms, 1e-12)).astype(np.float32).tolist())
            if progress is not None:
                progress(len(out), len(texts))
        return out


def get_embedder(
    kind: str,
    ollama_url: str | None = None,
    ollama_model: str = OLLAMA_MODEL_DEFAULT,
    onnx_model_dir: str | None = None,
):
    """Factory: 'ollama' -> OllamaEmbedder, 'onnx' -> OnnxEmbedder."""
    if kind == "onnx":
        return OnnxEmbedder(onnx_model_dir)
    if kind != "ollama":
        raise ValueError(f"unknown embedder: {kind!r} (want 'ollama' or 'onnx')")
    return OllamaEmbedder(ollama_url or "", ollama_model)
