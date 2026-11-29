#!/usr/bin/env bash
# docs/build-rag.sh — Deterministic, reproducible build of the GodotNakama
# documentation RAG in Qdrant.
#
# What it does:
#   1. Installs a pinned Qdrant 1.20.2 binary (sha256-verified) and starts
#      it as a warm server on http://localhost:6333 (or reuses one that
#      is already listening). Qdrant stays running after the build —
#      queries hit the warm server (~0.1s) instead of loading a store
#      per call.
#   2. Downloads every documentation source — the Godot + Nakama docs
#      plus the 20 libraries Bryan listed — pins each repo to a fixed
#      commit, stages only .md/.rst/.txt doc files, chunks them, embeds
#      them with Ollama (nomic-embed-text, 768-dim, GPU on Bryan's
#      machine) and upserts them into the `godotnakama-docs` collection,
#      one source at a time.
#   3. Verifies retrieval with three test searches.
#
# NOTE: this script does NOT install any agent skill. The qdrant skills
# come from skills-lock.json via the "Skills: Install" task, which runs
# before this script in "run all first time recommended tasks".
#
# Where the data lives (override with RAG_DIR):
#   $HOME/.godotnakama-rag/qdrant-data   (Qdrant storage)
#   $HOME/.godotnakama-rag/bin/qdrant    (pinned Qdrant binary)
#   $HOME/.godotnakama-rag/venv          (uv-managed Python deps: qdrant-client)
#   $HOME/.godotnakama-rag/sources|staging|state|logs
#   Nothing is written under the repo tree, so no .gitignore change is
#   needed, and the data is never committed.
#
# FRESH BUILD BY DEFAULT (wipe-before-generate):
#   A plain run recreates the `godotnakama-docs` collection first, so
#   there is no partial state from an interrupted earlier run, and
#   re-ingests every source. Pass --resume to keep the existing
#   collection and skip sources already done (recorded in
#   $RAG_DIR/state/done-<slug>). Pass --only <slug> to re-ingest a
#   single source into the existing collection (no wipe; chunks are
#   upserted by deterministic IDs, so re-running a source replaces its
#   chunks — a file that shrank may leave orphan chunks behind; run a
#   full build for a fully clean state).
#
# HOW LONG IT TAKES (honest):
#   Unmeasured for the full corpus. The bulk is Ollama embedding of
#   ~2,000 files; on Bryan's machine (GPU) that should be far faster
#   than the hours the previous build took, but run it in the background
#   anyway:
#       nohup bash docs/build-rag.sh > /tmp/build-rag.out 2>&1 &
#
# Requirements: git, curl, tar, sha256sum, python3.
# uv is installed by the script itself if missing (pinned 0.13.10
# standalone binary); the devcontainers also provide it via a feature.
# Runs inside the GodotNakama devcontainer. Do NOT run it without
# network access: the first run downloads Qdrant (~35 MB), all
# documentation sources, and (if missing) the Ollama embedding model
# (~274 MB, pulled from the Ollama server).
#
# This script exists so the ingest does NOT run on the maintainer's VM:
# it is written for the devcontainer on Bryan's machine, not for any
# VM-local paths. See also AGENTS.md ("Docs (RAG)").
#
# TESTING OVERRIDE (not the production path): RAG_EMBEDDER=onnx uses a
# local all-MiniLM-L6-v2 ONNX model (384-dim, CPU) instead of Ollama, so
# the Qdrant + chunking + staging path can be smoke-tested on a machine
# without Ollama. It needs the Xenova model files in
# ~/.cache/huggingface (same layout the old setup pre-seeded) and installs
# onnxruntime + tokenizers + numpy into the uv-managed venv.
set -uo pipefail

# ---------------------------------------------------------------- config ---
QDRANT_VERSION="1.20.2"
QDRANT_TARBALL_URL="https://github.com/qdrant/qdrant/releases/download/v1.20.2/qdrant-x86_64-unknown-linux-musl.tar.gz"
QDRANT_TARBALL_SHA256="7c3e956b97830a9faa6391540330380c2fa4aa2f92df99bd8d1880a703b922af"
# musl static build: no glibc requirement (the GNU build needs glibc 2.43;
# the PoC verified the musl build runs on this VM). Tarball contains a
# single top-level `qdrant` binary. Qdrant publishes no .sha256 file for
# this asset; the hash above is the sha256 of the v1.20.2 release download
# measured 2026-11-29 (the extracted binary matches the PoC binary
# byte-for-byte). Re-runs verify the download against it.
UV_VERSION="0.13.10"
UV_TARBALL_URL="https://github.com/astral-sh/uv/releases/download/0.13.10/uv-x86_64-unknown-linux-musl.tar.gz"
UV_TARBALL_SHA256="5597970380083a340b7983af05a84824b4db1c62b7059c796935b7fd6dc95fd2"
# musl static build: no glibc requirement. The tarball contains `uv` and
# `uvx` at the top level. Hash from the official 0.13.10 release
# (published 2026-11-24).
QDRANT_URL="${QDRANT_URL:-http://localhost:6333}"
COLLECTION="godotnakama-docs"

OLLAMA_MODEL="nomic-embed-text"   # 768-dim, GPU-accelerated via Ollama
# Ollama runs on the Windows host; from inside the devcontainer it is
# reachable at host.docker.internal, with localhost as fallback.
OLLAMA_URLS=("${OLLAMA_URL:-}" "http://host.docker.internal:11434" "http://localhost:11434")
OLLAMA_URL=""

EMBEDDER="${RAG_EMBEDDER:-ollama}"  # ollama (production) | onnx (testing only)
if [ "$EMBEDDER" = "onnx" ]; then EMBED_DIMS=384; else EMBED_DIMS=768; fi

# Pinned commits (HEAD as of 2026-11-29, verified with `git ls-remote`).
# godot-docs / nakama-docs are the commits ingested in step 5 of the setup.
GODOT_DOCS_SHA="0bf029483dff38c9643e414d8f826c752e08c53c"
NAKAMA_DOCS_SHA="4b8ba2cd5e64737b755efcc03e739fe6d1d14ed7"
NAKAMA_DOTNET_SHA="2d74d00490592a406cb1778dead556116e970c69"
BACKTRACE_SHA="806bb26bc0b847ee7837c2af977c94fef557e686"
DISCORDRPC_SHA="933f22ff9b2417be04a7c71eca2de66ebd6d4ef7"
TESTCONTAINERS_NET_SHA="37e516e02301a8fd8ad9206f76e3a62ea1f72722"
TESTFX_SHA="0ddfcf6687abb04efa343d47ac922113c4a05658"
XUNIT_SHA="f7bd8abc18a125dbbf9c075f83ad334bead0bcf2"
XUNIT_RUNNER_VS_SHA="07970b33e6a91cc7646983b1be515a3de48e6031"
GDPLUG_SHA="209276d1f00d14b49b74403d9839f29598e9a8eb"
GUT_SHA="cf45f668709d988346e766afee916d4169a9283b"
ASEPRITE_WIZARD_SHA="eede800f161bbadc10d01a736421c9efbfee9757"
NAKAMA_COMMON_SHA="172dadae8b98dbc3973cf9d4514ba87b519018fe"
DO_SHA="9bae325c6606c6e68b6494f2c31ef906028d1331"
TTLCACHE_SHA="7c10a492842720c471ce5ca550feae3865dca513"
ARK_SHA="723f2ac3186a79f12830c1d9fee773a8151dec89"
ARK_SERDE_SHA="6bbcbed2d91f09c46f3e85e4a7404765f2f4eab2"
ARK_TOOLS_SHA="eb649c01969becec45aed5c03a244f07a3b3a8fb"
TESTIFY_TAG="v1.12.1"          # tag SHA 959dbdacf1533e155162811ea90c90117a420463
TESTCONTAINERS_GO_TAG="v0.44.0" # tag SHA 007bd6b1407fe3f2ab9487479e8bd841e16a1c97
AWS_SDK_GO_V2_SHA="314124203762b91e652035352c59b22dc6edfd8d"

RAG_DIR="${RAG_DIR:-$HOME/.godotnakama-rag}"
QDRANT_DATA="$RAG_DIR/qdrant-data"
QDRANT_BIN_DIR="$RAG_DIR/bin"
QDRANT_BIN="$QDRANT_BIN_DIR/qdrant"
VENV="$RAG_DIR/venv"
UV_BIN_DIR="$RAG_DIR/bin"
UV_BIN="$UV_BIN_DIR/uv"
UV=""
SOURCES_DIR="$RAG_DIR/sources"
STAGE_DIR="$RAG_DIR/staging"
STATE_DIR="$RAG_DIR/state"
LOG_DIR="$RAG_DIR/logs"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export PATH="$HOME/.local/bin:$PATH"
# qdrant-client (httpx) breaks on bracketed IPv6 entries in NO_PROXY
# (PoC gotcha: `Invalid port: ':1]'`). Keep proxy bypass minimal.
export NO_PROXY=localhost,127.0.0.1
export no_proxy=localhost,127.0.0.1

RESUME=0
ONLY=""
FORCE=0
FAILED_COUNT=0
RAN_ANYTHING=0
PY="python3"

SOURCES_LIST="godot-docs nakama-docs nakamaclient di testcontainers-net backtrace discordrpc testsdk xunit-runner-vs xunit gd-plug gut aseprite-wizard nakama-runtime do ttlcache ark ark-serde ark-tools testify testcontainers-go s3"

mkdir -p "$STATE_DIR" "$LOG_DIR"
LOG_FILE="$LOG_DIR/build-rag-$(date -u +%Y%m%d-%H%M%S).log"
: > "$LOG_FILE"

# -------------------------------------------------------------- helpers ---
log() {
  local msg="[$(date -u +%Y-%m-%dT%H:%M:%SZ)] $*"
  echo "$msg" | tee -a "$LOG_FILE"
}

need() {
  if ! command -v "$1" >/dev/null 2>&1; then
    log "ERROR: required tool missing: $1"
    exit 1
  fi
}

done_ok() { [ -f "$STATE_DIR/done-$1" ]; }

run_source() {
  # run_source <slug> <function...>: skip if done, else run, mark done on success.
  local slug="$1"; shift
  if done_ok "$slug" && [ "$FORCE" -eq 0 ]; then
    log "[$slug] already done (skip; use --resume to redo, or a plain run for a fresh build)"
    return 0
  fi
  log "=== [$slug] start ==="
  RAN_ANYTHING=1
  if "$@"; then
    touch "$STATE_DIR/done-$slug"
    log "=== [$slug] done ==="
    return 0
  fi
  log "=== [$slug] FAILED (see $LOG_FILE) ==="
  echo "$slug" >> "$STATE_DIR/failed.log"
  FAILED_COUNT=$((FAILED_COUNT + 1))
  return 1
}

# --- Qdrant install: pinned v1.20.2 musl static binary, sha256-verified.
install_qdrant() {
  if [ -x "$QDRANT_BIN" ] && [ "$("$QDRANT_BIN" --version 2>/dev/null | awk '{print $2}')" = "$QDRANT_VERSION" ]; then
    log "qdrant $QDRANT_VERSION already installed at $QDRANT_BIN"
    return 0
  fi
  log "installing qdrant $QDRANT_VERSION ..."
  local tmp
  tmp=$(mktemp -d)
  curl -fsSL --retry 2 --max-time 300 -o "$tmp/qdrant.tar.gz" "$QDRANT_TARBALL_URL" || {
    log "ERROR: download failed: $QDRANT_TARBALL_URL"; rm -rf "$tmp"; return 1; }
  ( cd "$tmp" && echo "$QDRANT_TARBALL_SHA256  qdrant.tar.gz" | sha256sum -c - ) >>"$LOG_FILE" 2>&1 || {
    log "ERROR: sha256 mismatch for qdrant $QDRANT_VERSION"; rm -rf "$tmp"; return 1; }
  tar xzf "$tmp/qdrant.tar.gz" -C "$tmp" || { log "ERROR: extract failed"; rm -rf "$tmp"; return 1; }
  mkdir -p "$QDRANT_BIN_DIR"
  cp "$tmp/qdrant" "$QDRANT_BIN"
  chmod +x "$QDRANT_BIN"
  rm -rf "$tmp"
  [ "$("$QDRANT_BIN" --version 2>/dev/null | awk '{print $2}')" = "$QDRANT_VERSION" ] || {
    log "ERROR: installed qdrant does not report $QDRANT_VERSION"; return 1; }
  log "qdrant $QDRANT_VERSION installed"
  return 0
}

qdrant_ready() {
  curl -fsS --max-time 3 "$QDRANT_URL/readyz" >/dev/null 2>&1 || \
    curl -fsS --max-time 3 "$QDRANT_URL/" >/dev/null 2>&1
}

# --- Qdrant server: reuse one already listening on 6333, else start our
# own in the background (data under $QDRANT_DATA). It is left running at
# the end on purpose — queries hit the warm server. PID is recorded in
# $RAG_DIR/qdrant.pid when this script started it.
ensure_qdrant() {
  if qdrant_ready; then
    log "qdrant already listening at $QDRANT_URL (reusing it; leaving it running)"
    return 0
  fi
  log "starting qdrant $QDRANT_VERSION (data: $QDRANT_DATA) ..."
  mkdir -p "$QDRANT_DATA"
  QDRANT__STORAGE__STORAGE_PATH="$QDRANT_DATA" nohup "$QDRANT_BIN" > "$LOG_DIR/qdrant.log" 2>&1 &
  echo $! > "$RAG_DIR/qdrant.pid"
  local i
  for i in $(seq 1 60); do
    if qdrant_ready; then
      log "qdrant up at $QDRANT_URL (pid $(cat "$RAG_DIR/qdrant.pid"))"
      return 0
    fi
    sleep 1
  done
  log "ERROR: qdrant did not become ready in 60s (see $LOG_DIR/qdrant.log)"
  return 1
}

# --- uv: use the devcontainer's uv if present, else install the pinned
# standalone binary under $RAG_DIR/bin (sha256-verified, same download
# pattern as the Qdrant install). The devcontainers provide uv via the
# jsburckhardt devcontainer feature, but the script must also work on a
# container built before that feature was added — and on a machine with
# no pip at all (this devcontainer ships python3 without pip).
ensure_uv() {
  if command -v uv >/dev/null 2>&1; then
    UV="uv"
    log "uv found: $(uv --version 2>/dev/null | head -n 1)"
    return 0
  fi
  if [ -x "$UV_BIN" ]; then
    UV="$UV_BIN"
    log "uv found at $UV_BIN"
    return 0
  fi
  log "installing uv $UV_VERSION ..."
  local tmp
  tmp=$(mktemp -d)
  curl -fsSL --retry 2 --max-time 300 -o "$tmp/uv.tar.gz" "$UV_TARBALL_URL" || {
    log "ERROR: download failed: $UV_TARBALL_URL"; rm -rf "$tmp"; return 1; }
  ( cd "$tmp" && echo "$UV_TARBALL_SHA256  uv.tar.gz" | sha256sum -c - ) >>"$LOG_FILE" 2>&1 || {
    log "ERROR: sha256 mismatch for uv $UV_VERSION"; rm -rf "$tmp"; return 1; }
  tar xzf "$tmp/uv.tar.gz" -C "$tmp" || { log "ERROR: extract failed"; rm -rf "$tmp"; return 1; }
  local uv_src="$tmp/uv"
  if [ ! -x "$uv_src" ]; then
    uv_src=$(find "$tmp" -name uv -type f -perm -u+x 2>/dev/null | head -n 1)
  fi
  [ -n "$uv_src" ] && [ -x "$uv_src" ] || {
    log "ERROR: uv binary not found in tarball"; rm -rf "$tmp"; return 1; }
  mkdir -p "$UV_BIN_DIR"
  cp "$uv_src" "$UV_BIN"
  chmod +x "$UV_BIN"
  rm -rf "$tmp"
  [ "$("$UV_BIN" --version 2>/dev/null | awk '{print $2}')" = "$UV_VERSION" ] || {
    log "ERROR: installed uv does not report $UV_VERSION"; return 1; }
  UV="$UV_BIN"
  log "uv $UV_VERSION installed at $UV_BIN"
  return 0
}

# --- Python deps: a uv-managed venv under $RAG_DIR (qdrant-client for
# the ingest / query helpers; plus onnxruntime + tokenizers + numpy only
# for the RAG_EMBEDDER=onnx test path). Dep-install failures print the
# tool output instead of hiding it in the log — the old pip failure was
# silent (this devcontainer has no pip at all).
ensure_python_deps() {
  local reqs="qdrant-client"
  [ "$EMBEDDER" = "onnx" ] && reqs="$reqs onnxruntime tokenizers numpy"
  if [ -x "$VENV/bin/python" ]; then
    PY="$VENV/bin/python"
  elif "$UV" venv "$VENV" >"$LOG_DIR/.uv-venv.out" 2>&1; then
    PY="$VENV/bin/python"
  else
    log "ERROR: uv venv failed — output:"
    tee -a "$LOG_FILE" < "$LOG_DIR/.uv-venv.out"
    return 1
  fi
  log "installing python deps ($reqs) ..."
  # shellcheck disable=SC2086
  if ! "$UV" pip install --python "$PY" $reqs >"$LOG_DIR/.uv-pip.out" 2>&1; then
    log "ERROR: uv pip install failed ($reqs) — output:"
    tee -a "$LOG_FILE" < "$LOG_DIR/.uv-pip.out"
    return 1
  fi
  return 0
}

# --- Ollama: find a reachable server, ensure the embedding model is
# present (pull it if missing). Skipped for RAG_EMBEDDER=onnx.
ensure_ollama() {
  local u
  for u in "${OLLAMA_URLS[@]}"; do
    [ -n "$u" ] || continue
    if curl -fsS --max-time 5 "$u/api/tags" >/dev/null 2>&1; then
      OLLAMA_URL="$u"
      break
    fi
  done
  if [ -z "$OLLAMA_URL" ]; then
    log "ERROR: no Ollama server reachable (tried: host.docker.internal:11434, localhost:11434)."
    log "ERROR: Ollama must be running on the host. Override with OLLAMA_URL=http://host:11434"
    return 1
  fi
  log "ollama reachable at $OLLAMA_URL"
  if curl -fsS --max-time 10 "$OLLAMA_URL/api/tags" 2>>"$LOG_FILE" | grep -q "$OLLAMA_MODEL"; then
    log "ollama model $OLLAMA_MODEL already present"
    return 0
  fi
  log "pulling ollama model $OLLAMA_MODEL (~274 MB) ..."
  if ! curl -fsSL --max-time 900 -X POST "$OLLAMA_URL/api/pull" \
      -H 'Content-Type: application/json' \
      -d "{\"model\":\"$OLLAMA_MODEL\",\"stream\":false}" 2>>"$LOG_FILE" | grep -q '"status":"success"'; then
    log "ERROR: ollama pull failed for $OLLAMA_MODEL"
    return 1
  fi
  log "ollama model $OLLAMA_MODEL ready"
  return 0
}

# --- Collection: recreate it (wipe-before-generate). Called at start
# unless --resume or --only.
reset_collection() {
  log "recreating collection $COLLECTION (fresh build; $EMBED_DIMS-dim $EMBEDDER embeddings) ..."
  curl -fsS --max-time 30 -X DELETE "$QDRANT_URL/collections/$COLLECTION" >>"$LOG_FILE" 2>&1 || true
  local code
  code=$(curl -sS --max-time 30 -o "$LOG_DIR/.curl-out" -w "%{http_code}" -X PUT \
    "$QDRANT_URL/collections/$COLLECTION" -H 'Content-Type: application/json' \
    -d "{\"vectors\":{\"size\":$EMBED_DIMS,\"distance\":\"Cosine\"}}") || {
    log "ERROR: collection create request failed"; return 1; }
  [ "$code" = "200" ] || { log "ERROR: collection create returned HTTP $code"; return 1; }
  # Qdrant silently ignores unknown fields (e.g. `vectors_config` instead
  # of `vectors`) and creates a vector-less collection that still returns
  # 200 — verify the vectors config actually landed.
  if ! curl -fsS --max-time 30 "$QDRANT_URL/collections/$COLLECTION" 2>>"$LOG_FILE" | \
      python3 -c "import json,sys; v=json.load(sys.stdin)['result']['config']['params']['vectors']; exit(0 if v else 1)"; then
    log "ERROR: collection $COLLECTION has no vectors config after create"
    return 1
  fi
  log "collection $COLLECTION ready"
  return 0
}

# --- ingest one staging dir into Qdrant via docs/rag-ingest.py.
ingest_stage() {
  local slug="$1" dir="$2"
  log "ingest stage $slug: $dir"
  "$PY" "$SCRIPT_DIR/rag-ingest.py" --source-dir "$dir" --source-slug "$slug" \
    --collection "$COLLECTION" --qdrant-url "$QDRANT_URL" \
    --embedder "$EMBEDDER" --ollama-url "$OLLAMA_URL" --ollama-model "$OLLAMA_MODEL" \
    >>"$LOG_FILE" 2>&1 || { log "ERROR: ingest failed for $slug"; return 1; }
  log "ingest stage $slug OK"
  return 0
}

# --- HTML -> text: python3 stdlib if present (strips script/style, keeps
# headings/paragraph breaks), plain sed fallback otherwise. No extra
# dependency: the devcontainer has python3, but the script must not depend
# on it.
html_to_text() {
  if command -v python3 >/dev/null 2>&1; then
    python3 -c '
import sys, html
from html.parser import HTMLParser
class T(HTMLParser):
    def __init__(self):
        super().__init__()
        self.out = []
        self.skip = False
    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self.skip = True
        elif tag in ("p", "div", "section", "article", "h1", "h2", "h3",
                     "h4", "h5", "h6", "li", "tr", "pre", "br"):
            self.out.append("\n")
    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript"):
            self.skip = False
        elif tag in ("p", "div", "section", "article", "h1", "h2", "h3",
                     "h4", "h5", "h6", "li", "tr", "pre"):
            self.out.append("\n")
    def handle_data(self, d):
        if not self.skip:
            self.out.append(d)
p = T()
p.feed(sys.stdin.read())
txt = html.unescape("".join(p.out))
lines = [" ".join(l.split()) for l in txt.splitlines()]
print("\n".join(l for l in lines if l))
'
  else
    sed -e 's/<[^>]*>/ /g' -e 's/&nbsp;/ /g' -e 's/&amp;/\&/g' \
        -e 's/&lt;/</g' -e 's/&gt;/>/g' -e 's/&quot;/"/g' \
        -e "s/&#39;/'/g" -e 's/  */ /g' | grep -v '^[[:space:]]*$'
  fi
}

# --- fetch a docs web page (pkg.go.dev, learn.microsoft.com, xunit.net,
# golang.testcontainers.org) as plain text into <out>. Full page text is
# ingested; the ingest step chunks it. Returns 1 (warn, not fatal) on fetch failure.
fetch_text() {
  local url="$1" out="$2"
  local tmp="${out}.html"
  log "fetch $url"
  if ! curl -fsSL --retry 2 --max-time 120 -o "$tmp" "$url" 2>>"$LOG_FILE"; then
    log "WARN: fetch failed: $url (skipping)"
    rm -f "$tmp"
    return 1
  fi
  html_to_text < "$tmp" > "$out"
  rm -f "$tmp"
  local bytes
  bytes=$(wc -c < "$out")
  if [ "$bytes" -lt 1024 ]; then
    log "WARN: fetched page suspiciously small ($bytes bytes): $url (skipping)"
    rm -f "$out"
    return 1
  fi
  log "fetched $out ($bytes bytes)"
  return 0
}

# --- clone a repo at a pinned ref (full SHA or tag) with a partial clone
# (blob:none, no checkout, then checkout the ref). Idempotent: a clone
# already at the ref is skipped; a clone at another ref is re-cloned.
# NOTE: short SHAs do NOT work as refs (GitHub: "couldn't find remote ref")
# — always use full SHAs.
clone_at() {
  local url="$1" dir="$2" ref="$3"
  if [ -d "$dir/.git" ]; then
    local head ref_commit
    head=$(git -C "$dir" rev-parse HEAD 2>/dev/null || true)
    ref_commit=$(git -C "$dir" rev-parse --quiet --verify "$ref^{commit}" 2>/dev/null || true)
    if [ -n "$head" ] && { [ "$head" = "$ref" ] || { [ -n "$ref_commit" ] && [ "$head" = "$ref_commit" ]; }; }; then
      log "clone $dir already at $ref (skipping)"
      return 0
    fi
    log "clone $dir at $head, want $ref — re-cloning"
    rm -rf "$dir"
  fi
  log "clone $url @ $ref -> $dir"
  git clone --filter=blob:none --no-checkout --quiet "$url" "$dir" 2>>"$LOG_FILE" || {
    log "ERROR: clone failed: $url"; return 1; }
  git -C "$dir" checkout --quiet "$ref" 2>>"$LOG_FILE" || {
    log "ERROR: checkout $ref failed in $dir"; return 1; }
  return 0
}

# --- stage doc files only (.md/.rst/.txt), never whole repo checkouts:
# only doc files are embedded (package.json-style files are not docs).
stage_rst_as_txt() {
  # stage_rst_as_txt <repo-dir> <stage-dir>: .rst as byte-identical .txt
  # copies (the ingest step only reads .md/.txt, not .rst) plus every .md
  # file as-is.
  local src="$1" stage="$2"
  mkdir -p "$stage"
  ( cd "$src" && find . -path ./.git -prune -o -type f -name '*.rst' -print | sort ) | \
  while IFS= read -r rel; do
    rel=${rel#./}
    mkdir -p "$stage/$(dirname "$rel")"
    cp "$src/$rel" "$stage/${rel%.rst}.txt"
  done
  ( cd "$src" && find . -path ./.git -prune -o -type f -name '*.md' -print | sort ) | \
  while IFS= read -r rel; do
    rel=${rel#./}
    mkdir -p "$stage/$(dirname "$rel")"
    cp "$src/$rel" "$stage/$rel"
  done
  log "staged $stage: $(find "$stage" -type f | wc -l) files"
}

stage_md_except() {
  # stage_md_except <repo-dir> <stage-dir> <exclude-relative-path>
  local src="$1" stage="$2" exclude="$3"
  mkdir -p "$stage"
  ( cd "$src" && find . -path ./.git -prune -o -type f -name '*.md' -print | sort ) | \
  while IFS= read -r rel; do
    rel=${rel#./}
    [ "$rel" = "$exclude" ] && continue
    mkdir -p "$stage/$(dirname "$rel")"
    cp "$src/$rel" "$stage/$rel"
  done
  log "staged $stage: $(find "$stage" -type f | wc -l) files"
}

split_h2() {
  # split_h2 <file> <outdir>: one file per '## ' heading (used for
  # gamesparks-migration.md, which panics the 0.1.3 entity extractor as a
  # single file — extract.rs:199:36). Preamble goes to 00-preamble.md.
  local file="$1" outdir="$2"
  mkdir -p "$outdir"
  awk -v outdir="$outdir" '
    BEGIN { n = 0; fname = outdir "/00-preamble.md" }
    /^## / {
      n++
      heading = $0
      sub(/^## +/, "", heading)
      gsub(/[^A-Za-z0-9]+/, "-", heading)
      gsub(/^-+|-+$/, "", heading)
      if (heading == "") heading = "section"
      fname = sprintf("%s/%02d-%s.md", outdir, n, heading)
    }
    { print > fname }
  ' "$file"
  log "split $file into $(find "$outdir" -type f | wc -l) sections"
}


# ------------------------------------------------------------- sources ----
# Each src_* function stages then ingests one source and returns 0/1.
# run_source() wraps them with resume markers.

src_godot_docs() {
  local clone="$SOURCES_DIR/godot-docs" stage="$STAGE_DIR/godot-docs"
  clone_at "https://github.com/godotengine/godot-docs.git" "$clone" "$GODOT_DOCS_SHA" || return 1
  stage_rst_as_txt "$clone" "$stage"
  # One ingest call for the whole staged tree (Qdrant upserts handle
  # thousands of points; the per-section/per-chunk splitting of the old
  # build is no longer needed).
  ingest_stage "godot-docs" "$stage" || return 1
  return 0
}

src_nakama_docs() {
  local clone="$SOURCES_DIR/nakama-docs" stage="$STAGE_DIR/nakama-docs"
  clone_at "https://github.com/heroiclabs/nakama-docs.git" "$clone" "$NAKAMA_DOCS_SHA" || return 1
  stage_md_except "$clone" "$stage" "docs/nakama/guides/gamesparks-migration.md"
  ingest_stage "nakama-docs" "$stage" || return 1
  # gamesparks-migration.md is split on '## ' headings first (13 sections
  # + preamble; kept from the previous build: small files, stable chunk
  # boundaries).
  local split="$STAGE_DIR/nakama-docs-gamesparks-split"
  rm -rf "$split"
  split_h2 "$clone/docs/nakama/guides/gamesparks-migration.md" "$split"
  ingest_stage "nakama-docs-gamesparks" "$split" || return 1
  return 0
}

src_nakamaclient() {
  local clone="$SOURCES_DIR/nakama-dotnet" stage="$STAGE_DIR/nakamaclient"
  clone_at "https://github.com/heroiclabs/nakama-dotnet.git" "$clone" "$NAKAMA_DOTNET_SHA" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$stage/" || return 1
  ingest_stage "nakamaclient" "$stage" || return 1
  return 0
}

src_di() {
  local stage="$STAGE_DIR/di"
  mkdir -p "$stage"
  fetch_text "https://learn.microsoft.com/en-us/dotnet/core/extensions/dependency-injection" "$stage/dependency-injection-overview.txt" || return 1
  fetch_text "https://learn.microsoft.com/en-us/dotnet/core/extensions/dependency-injection-guidelines" "$stage/dependency-injection-guidelines.txt" || return 1
  ingest_stage "di" "$stage" || return 1
  return 0
}

src_testcontainers_net() {
  local clone="$SOURCES_DIR/testcontainers-dotnet" stage="$STAGE_DIR/testcontainers-net"
  clone_at "https://github.com/testcontainers/testcontainers-dotnet.git" "$clone" "$TESTCONTAINERS_NET_SHA" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$stage/" || return 1
  ( cd "$clone/docs" && find . -type f -name '*.md' | sort ) | while IFS= read -r rel; do
    rel=${rel#./}
    mkdir -p "$stage/docs/$(dirname "$rel")"
    cp "$clone/docs/$rel" "$stage/docs/$rel"
  done
  ingest_stage "testcontainers-net" "$stage" || return 1
  return 0
}

src_backtrace() {
  local clone="$SOURCES_DIR/backtrace-csharp" stage="$STAGE_DIR/backtrace"
  clone_at "https://github.com/backtrace-labs/backtrace-csharp.git" "$clone" "$BACKTRACE_SHA" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$stage/" || return 1
  ingest_stage "backtrace" "$stage" || return 1
  return 0
}

src_discordrpc() {
  local clone="$SOURCES_DIR/discord-rpc-csharp" stage="$STAGE_DIR/discordrpc"
  clone_at "https://github.com/Lachee/discord-rpc-csharp.git" "$clone" "$DISCORDRPC_SHA" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$stage/" || return 1
  ( cd "$clone/Docfx/articles" && find . -type f -name '*.md' | sort ) | while IFS= read -r rel; do
    rel=${rel#./}
    mkdir -p "$stage/articles/$(dirname "$rel")"
    cp "$clone/Docfx/articles/$rel" "$stage/articles/$rel"
  done
  ingest_stage "discordrpc" "$stage" || return 1
  return 0
}

src_testsdk() {
  local clone="$SOURCES_DIR/testfx" stage="$STAGE_DIR/testsdk"
  clone_at "https://github.com/microsoft/testfx.git" "$clone" "$TESTFX_SHA" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$stage/testfx-readme.md" || return 1
  cp "$clone/docs/README.md" "$stage/testfx-docs-readme.md" || return 1
  cp "$clone/docs/architecture/mtp.md" "$stage/mtp-architecture.md" || return 1
  fetch_text "https://learn.microsoft.com/en-us/dotnet/core/testing/unit-testing-microsoft-testing-platform-intro" "$stage/mtp-intro.txt" || return 1
  fetch_text "https://learn.microsoft.com/en-us/dotnet/core/testing/unit-testing-microsoft-testing-platform-run-and-debug" "$stage/mtp-run-and-debug.txt" || return 1
  ingest_stage "testsdk" "$stage" || return 1
  return 0
}

src_xunit_runner_vs() {
  local clone="$SOURCES_DIR/visualstudio.xunit" stage="$STAGE_DIR/xunit-runner-vs"
  clone_at "https://github.com/xunit/visualstudio.xunit.git" "$clone" "$XUNIT_RUNNER_VS_SHA" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$stage/" || return 1
  ingest_stage "xunit-runner-vs" "$stage" || return 1
  return 0
}

src_xunit() {
  local clone="$SOURCES_DIR/xunit" stage="$STAGE_DIR/xunit"
  clone_at "https://github.com/xunit/xunit.git" "$clone" "$XUNIT_SHA" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$stage/xunit-readme.md" || return 1
  fetch_text "https://xunit.net/docs/getting-started/v3/getting-started" "$stage/xunit-v3-getting-started.txt" || return 1
  fetch_text "https://xunit.net/docs/getting-started/v3/microsoft-testing-platform" "$stage/xunit-v3-mtp.txt" || return 1
  ingest_stage "xunit" "$stage" || return 1
  return 0
}

src_gdplug() {
  local clone="$SOURCES_DIR/gd-plug" stage="$STAGE_DIR/gd-plug"
  clone_at "https://github.com/imjp94/gd-plug.git" "$clone" "$GDPLUG_SHA" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$clone/CHANGELOG.md" "$stage/" || return 1
  ingest_stage "gd-plug" "$stage" || return 1
  return 0
}

src_gut() {
  local clone="$SOURCES_DIR/Gut" stage="$STAGE_DIR/gut"
  clone_at "https://github.com/bitwes/Gut.git" "$clone" "$GUT_SHA" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$clone/GODOT_4_README.md" "$clone/CHANGES.md" "$stage/" || return 1
  ( cd "$clone/documentation/docs" && find . -type f \( -name '*.md' -o -name '*.rst' \) | sort ) | while IFS= read -r rel; do
    rel=${rel#./}
    mkdir -p "$stage/docs/$(dirname "$rel")"
    if [ "${rel##*.}" = "rst" ]; then
      cp "$clone/documentation/docs/$rel" "$stage/docs/${rel%.rst}.txt"
    else
      cp "$clone/documentation/docs/$rel" "$stage/docs/$rel"
    fi
  done
  ingest_stage "gut" "$stage" || return 1
  return 0
}

src_aseprite_wizard() {
  local clone="$SOURCES_DIR/godot-aseprite-wizard" stage="$STAGE_DIR/aseprite-wizard"
  clone_at "https://github.com/viniciusgerevini/godot-aseprite-wizard.git" "$clone" "$ASEPRITE_WIZARD_SHA" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$clone/CHANGELOG.md" "$stage/" || return 1
  ( cd "$clone/docs/en" && find . -type f -name '*.md' | sort ) | while IFS= read -r rel; do
    rel=${rel#./}
    mkdir -p "$stage/docs-en/$(dirname "$rel")"
    cp "$clone/docs/en/$rel" "$stage/docs-en/$rel"
  done
  ingest_stage "aseprite-wizard" "$stage" || return 1
  return 0
}

src_nakama_runtime() {
  local clone="$SOURCES_DIR/nakama-common" stage="$STAGE_DIR/nakama-runtime"
  clone_at "https://github.com/heroiclabs/nakama-common.git" "$clone" "$NAKAMA_COMMON_SHA" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$stage/nakama-common-readme.md" || return 1
  fetch_text "https://pkg.go.dev/github.com/heroiclabs/nakama-common/runtime" "$stage/pkg-go-dev-nakama-common-runtime.txt" || return 1
  ingest_stage "nakama-runtime" "$stage" || return 1
  return 0
}

src_do() {
  local clone="$SOURCES_DIR/do" stage="$STAGE_DIR/do"
  clone_at "https://github.com/samber/do.git" "$clone" "$DO_SHA" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$stage/" || return 1
  fetch_text "https://pkg.go.dev/github.com/samber/do/v2" "$stage/pkg-go-dev-samber-do-v2.txt" || return 1
  ingest_stage "do" "$stage" || return 1
  return 0
}

src_ttlcache() {
  local clone="$SOURCES_DIR/ttlcache" stage="$STAGE_DIR/ttlcache"
  clone_at "https://github.com/jellydator/ttlcache.git" "$clone" "$TTLCACHE_SHA" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$stage/" || return 1
  fetch_text "https://pkg.go.dev/github.com/jellydator/ttlcache/v3" "$stage/pkg-go-dev-ttlcache-v3.txt" || return 1
  ingest_stage "ttlcache" "$stage" || return 1
  return 0
}

src_ark() {
  local clone="$SOURCES_DIR/ark" stage="$STAGE_DIR/ark"
  clone_at "https://github.com/mlange-42/ark.git" "$clone" "$ARK_SHA" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$stage/" || return 1
  fetch_text "https://pkg.go.dev/github.com/mlange-42/ark/ecs" "$stage/pkg-go-dev-ark-ecs.txt" || return 1
  ingest_stage "ark" "$stage" || return 1
  return 0
}

src_ark_serde() {
  local clone="$SOURCES_DIR/ark-serde" stage="$STAGE_DIR/ark-serde"
  clone_at "https://github.com/mlange-42/ark-serde.git" "$clone" "$ARK_SERDE_SHA" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$stage/" || return 1
  fetch_text "https://pkg.go.dev/github.com/mlange-42/ark-serde" "$stage/pkg-go-dev-ark-serde.txt" || return 1
  ingest_stage "ark-serde" "$stage" || return 1
  return 0
}

src_ark_tools() {
  local clone="$SOURCES_DIR/ark-tools" stage="$STAGE_DIR/ark-tools"
  clone_at "https://github.com/mlange-42/ark-tools.git" "$clone" "$ARK_TOOLS_SHA" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$stage/" || return 1
  local sub
  fetch_text "https://pkg.go.dev/github.com/mlange-42/ark-tools" "$stage/pkg-go-dev-ark-tools.txt" || return 1
  for sub in app system observer reporter resource; do
    fetch_text "https://pkg.go.dev/github.com/mlange-42/ark-tools/$sub" "$stage/pkg-go-dev-ark-tools-$sub.txt" || return 1
  done
  ingest_stage "ark-tools" "$stage" || return 1
  return 0
}

src_testify() {
  local clone="$SOURCES_DIR/testify" stage="$STAGE_DIR/testify"
  clone_at "https://github.com/stretchr/testify.git" "$clone" "$TESTIFY_TAG" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$stage/" || return 1
  fetch_text "https://pkg.go.dev/github.com/stretchr/testify@v1.12.1" "$stage/pkg-go-dev-testify.txt" || return 1
  local sub
  for sub in assert mock suite; do
    fetch_text "https://pkg.go.dev/github.com/stretchr/testify/$sub@v1.12.1" "$stage/pkg-go-dev-testify-$sub.txt" || return 1
  done
  ingest_stage "testify" "$stage" || return 1
  return 0
}

src_testcontainers_go() {
  local clone="$SOURCES_DIR/testcontainers-go" stage="$STAGE_DIR/testcontainers-go"
  clone_at "https://github.com/testcontainers/testcontainers-go.git" "$clone" "$TESTCONTAINERS_GO_TAG" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$clone/docs/quickstart.md" "$stage/" || return 1
  fetch_text "https://pkg.go.dev/github.com/testcontainers/testcontainers-go@v0.44.0" "$stage/pkg-go-dev-testcontainers-go.txt" || return 1
  fetch_text "https://golang.testcontainers.org/quickstart/" "$stage/testcontainers-go-quickstart.txt" || return 1
  ingest_stage "testcontainers-go" "$stage" || return 1
  return 0
}

src_s3() {
  local stage="$STAGE_DIR/s3"
  mkdir -p "$stage"
  fetch_text "https://pkg.go.dev/github.com/aws/aws-sdk-go-v2/service/s3@v1.114.0" "$stage/pkg-go-dev-aws-sdk-go-v2-s3.txt" || return 1
  curl -fsSL --retry 2 --max-time 60 -o "$stage/aws-sdk-go-v2-readme.md" \
    "https://raw.githubusercontent.com/aws/aws-sdk-go-v2/main/README.md" 2>>"$LOG_FILE" || {
    log "WARN: aws-sdk-go-v2 README fetch failed (continuing with pkg.go.dev page only)"; }
  ingest_stage "s3" "$stage" || return 1
  return 0
}


# --------------------------------------------------------- verification ---
verify_retrieval() {
  # verify_retrieval <query>: PASS if the top hit scores >= 0.3 (PoC top
  # hits were 0.50-0.60; 0.3 is a lenient floor for "something relevant").
  local query="$1"
  log "verify search: $query"
  local out
  out=$("$PY" "$SCRIPT_DIR/query-rag.py" "$query" --collection "$COLLECTION" \
    --qdrant-url "$QDRANT_URL" --embedder "$EMBEDDER" \
    --ollama-url "$OLLAMA_URL" --ollama-model "$OLLAMA_MODEL" \
    --top 3 --repeat 1 2>&1) || { log "FAIL: search error for: $query"; return 1; }
  echo "$out" | tee -a "$LOG_FILE" | head -40
  local top
  top=$(echo "$out" | python3 -c "import json,sys; d=json.load(sys.stdin); print(d['top_hits'][0]['score'] if d.get('top_hits') else 0)" 2>/dev/null || echo 0)
  if python3 -c "exit(0 if float('$top') >= 0.3 else 1)" 2>/dev/null; then
    log "verify OK: top score $top"
    return 0
  fi
  log "FAIL: top score $top < 0.3 for: $query"
  return 1
}

collection_stats() {
  log "collection stats:"
  curl -fsS --max-time 30 "$QDRANT_URL/collections/$COLLECTION" 2>>"$LOG_FILE" | \
    python3 -c "import json,sys; d=json.load(sys.stdin)['result']; print('points:', d.get('points_count'), '| vectors:', d.get('vectors_count'), '| status:', d.get('status'))" | tee -a "$LOG_FILE"
}

# ----------------------------------------------------------------- main ---
usage() {
  cat <<'EOF'
Usage: bash docs/build-rag.sh [--resume] [--only <slug>] [--force] [--help]

Builds the GodotNakama documentation RAG in Qdrant at
$HOME/.godotnakama-rag/qdrant-data (override with RAG_DIR),
collection `godotnakama-docs`, server on http://localhost:6333.

  --resume      Keep the existing collection and skip sources already
                done (default is a fresh build: recreate the collection
                and re-ingest everything).
  --only <slug> Re-ingest a single source into the existing collection
                (no wipe). Slug must be one of: godot-docs nakama-docs
                nakamaclient di testcontainers-net backtrace discordrpc
                testsdk xunit-runner-vs xunit gd-plug gut aseprite-wizard
                nakama-runtime do ttlcache ark ark-serde ark-tools testify
                testcontainers-go s3.
  --force       Accepted for compatibility; a plain run already rebuilds
                everything. Use --resume to keep state instead.
  --help        Show this help.

Expected duration: unmeasured for the full corpus; embeddings run on
Ollama (GPU). Run in the background:
  nohup bash docs/build-rag.sh > /tmp/build-rag.out 2>&1 &
EOF
}

main() {
  while [ $# -gt 0 ]; do
    case "$1" in
      --resume) RESUME=1; shift ;;
      --only)
        ONLY="$2"
        case " $SOURCES_LIST " in *" $ONLY "*) ;; *) log "ERROR: unknown source slug: $ONLY"; usage; exit 1;; esac
        shift 2 ;;
      --force) FORCE=1; log "NOTE: --force is now the default (plain runs rebuild everything); use --resume to keep state"; shift ;;
      --help|-h) usage; exit 0 ;;
      *) log "ERROR: unknown argument: $1"; usage; exit 1 ;;
    esac
  done

  log "build-rag start (qdrant $QDRANT_VERSION, embedder=$EMBEDDER ${EMBED_DIMS}-dim, RAG_DIR=$RAG_DIR, resume=$RESUME, only=${ONLY:-all})"
  need git; need curl; need tar; need sha256sum; need python3

  install_qdrant || { log "FATAL: qdrant install failed"; exit 1; }
  ensure_qdrant || { log "FATAL: qdrant start failed"; exit 1; }
  ensure_uv || { log "FATAL: uv setup failed"; exit 1; }
  ensure_python_deps || { log "FATAL: python deps failed"; exit 1; }
  if [ "$EMBEDDER" = "ollama" ]; then
    ensure_ollama || { log "FATAL: ollama setup failed"; exit 1; }
  else
    log "ONNX test embedder (384-dim, CPU) — testing only, not the production path"
  fi

  # Fresh build: wipe the collection and the done markers. --resume keeps
  # both; --only clears just that source's marker.
  if [ "$RESUME" -eq 0 ] && [ -z "$ONLY" ]; then
    reset_collection || { log "FATAL: collection reset failed"; exit 1; }
    rm -f "$STATE_DIR"/done-*
  elif [ -n "$ONLY" ]; then
    rm -f "$STATE_DIR/done-$ONLY"
  fi

  mkdir -p "$SOURCES_DIR" "$STAGE_DIR"

  if [ -n "$ONLY" ]; then
    local fn="src_${ONLY//-/_}"
    [ "$ONLY" = "gd-plug" ] && fn="src_gdplug"
    run_source "$ONLY" "$fn" || true
  else
    # Base docs.
    run_source "godot-docs"    src_godot_docs    || true
    run_source "nakama-docs"   src_nakama_docs   || true
    # C# libraries.
    run_source "nakamaclient"       src_nakamaclient       || true
    run_source "di"                 src_di                 || true
    run_source "testcontainers-net" src_testcontainers_net || true
    run_source "backtrace"          src_backtrace          || true
    run_source "discordrpc"         src_discordrpc         || true
    run_source "testsdk"            src_testsdk            || true
    run_source "xunit-runner-vs"    src_xunit_runner_vs    || true
    run_source "xunit"              src_xunit              || true
    # Godot addons.
    run_source "gd-plug"         src_gdplug          || true
    run_source "gut"             src_gut             || true
    run_source "aseprite-wizard" src_aseprite_wizard || true
    # Go packages.
    run_source "nakama-runtime"    src_nakama_runtime    || true
    run_source "do"                src_do                || true
    run_source "ttlcache"          src_ttlcache          || true
    run_source "ark"               src_ark               || true
    run_source "ark-serde"         src_ark_serde         || true
    run_source "ark-tools"         src_ark_tools         || true
    run_source "testify"           src_testify           || true
    run_source "testcontainers-go" src_testcontainers_go || true
    run_source "s3"                src_s3                || true
  fi

  collection_stats

  # Verification: three searches. With --only, only the probe for that
  # source runs (other probes would fail on a partial collection).
  log "verification searches ..."
  local probes=(
    "how to create a CharacterBody2D player|godot-docs"
    "Nakama realtime multiplayer match|nakama-docs"
    "ark serde JSON serialization ECS|ark-serde"
  )
  local entry q slug
  for entry in "${probes[@]}"; do
    q="${entry%%|*}"; slug="${entry##*|}"
    if [ -n "$ONLY" ] && [ "$ONLY" != "$slug" ]; then continue; fi
    verify_retrieval "$q" || FAILED_COUNT=$((FAILED_COUNT + 1))
  done

  log "================ build-rag summary ================"
  log "collection: $COLLECTION at $QDRANT_URL"
  log "data dir:   $QDRANT_DATA"
  log "log file:   $LOG_FILE"
  log "failed sources/steps: $FAILED_COUNT"
  [ -f "$STATE_DIR/failed.log" ] && log "failed slugs: $(tr '\n' ' ' < "$STATE_DIR/failed.log")"
  log "query it: python3 docs/query-rag.py \"<your question>\""
  log "or through the Qdrant MCP server (see the qdrant skills)."
  log "qdrant stays running (warm server); stop it with: kill \$(cat $RAG_DIR/qdrant.pid)"
  if [ "$FAILED_COUNT" -eq 0 ]; then
    log "build-rag DONE (all sources ingested, verification passed)"
    exit 0
  fi
  log "build-rag DONE WITH FAILURES ($FAILED_COUNT) — re-run with --resume to continue; done sources are skipped"
  exit 1
}

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  main "$@"
fi
