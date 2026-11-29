#!/usr/bin/env bash
# docs/build-rag.sh — Deterministic, reproducible build of the GodotNakama
# documentation RAG graph (mnem 0.1.3).
#
# What it does:
#   1. Installs the mnem 0.1.3 binary (pinned release, sha256-verified) and
#      pre-seeds the MiniLM embedder model (~92 MB, HuggingFace).
#   2. Installs the mnem agent skill (EpicSpartanRyan/mnem-skill) for Cline.
#   3. Downloads every documentation source — the Godot + Nakama docs plus
#      the 20 libraries Bryan listed — pins each repo to a fixed commit,
#      stages only .md/.rst/.txt doc files, and ingests them into a
#      dedicated mnem graph in small batches, one source at a time, each
#      committing separately.
#   4. Reindexes embeddings once at the end and verifies retrieval with
#      three test queries.
#
# Where the graph lives (override with RAG_DIR):
#   $HOME/.godotnakama-rag/graph
#   Restorable state = graph/.mnem/repo.redb + graph/.mnem/config.toml
#   (NOT the .car export alone). Nothing is written under the repo tree,
#   so no .gitignore change is needed, and the graph is never committed.
#
# HOW LONG IT TAKES (honest):
#   Hours. mnem 0.1.3 loads the whole graph on every invocation, and the
#   earlier run averaged ~12 minutes per ingest call on a 1.5-CPU VM; this
#   script makes roughly 30 mnem calls (one per source, plus one final
#   reindex). On a faster machine it is quicker, but plan for several
#   hours. Run it in the background:
#       nohup bash docs/build-rag.sh > /tmp/build-rag.out 2>&1 &
#   It is idempotent and resumable: completed sources are recorded in
#   $RAG_DIR/state/done-<slug> and skipped on re-run; re-running after an
#   interruption resumes where it left off. Pass --force to redo everything
#   (the graph itself is kept; re-ingesting unchanged files is a no-op in
#   mnem — same bytes produce the same commit IDs).
#
# Requirements: git, curl, tar, sha256sum, node 22 (for `npx skills`).
# Runs inside the GodotNakama devcontainer. Do NOT run it without network
# access: the first run downloads the mnem binary (~23 MB), the embedder
# model (~92 MB) and all documentation sources.
#
# This script exists so the ingest does NOT run on the maintainer's VM:
# it is written for the devcontainer on Bryan's machine, not for any
# VM-local paths. See also AGENTS.md ("Docs (RAG)").
set -uo pipefail

# ---------------------------------------------------------------- config ---
MNEM_VERSION="0.1.3"
MNEM_TARBALL_URL="https://github.com/Uranid/mnem/releases/download/v0.1.3/mnem-x86_64-unknown-linux-gnu.tar.gz"
MNEM_TARBALL_SHA256="bc6d69a99322f474ee3aac7b6cee66061e5fcfaeae7387577eef7220e89b1e9d"
# v0.1.3 is the newest release with a Linux tarball (verified 2026-11-27:
# v0.1.6 ships only a Windows binary; there is no v0.1.7 release tag).
# See the mnem skill (EpicSpartanRyan/mnem-skill) for the full caveat.

HF_MODEL_URL="https://huggingface.co/Xenova/all-MiniLM-L6-v2/resolve/main/onnx/model.onnx"
HF_TOKENIZER_URL="https://huggingface.co/Xenova/all-MiniLM-L6-v2/resolve/main/tokenizer.json"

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
GRAPH="$RAG_DIR/graph"
SOURCES_DIR="$RAG_DIR/sources"
STAGE_DIR="$RAG_DIR/staging"
STATE_DIR="$RAG_DIR/state"
LOG_DIR="$RAG_DIR/logs"
MNEM="${MNEM_BIN:-$HOME/.local/bin/mnem}"
export PATH="$HOME/.local/bin:$PATH"

FORCE=0
FAILED_COUNT=0
RAN_ANYTHING=0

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
    log "[$slug] already done (skip; use --force to redo)"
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

# --- mnem install: pinned v0.1.3 release binary, sha256-verified.
# Layout replicates the working install: binary at ~/.local/bin/mnem with
# the onnxruntime lib in ~/.local/bin/mnem-lib/.
install_mnem() {
  if [ -x "$MNEM" ] && [ "$("$MNEM" --version 2>/dev/null)" = "mnem $MNEM_VERSION" ]; then
    log "mnem $MNEM_VERSION already installed at $MNEM"
    return 0
  fi
  log "installing mnem $MNEM_VERSION ..."
  local tmp
  tmp=$(mktemp -d)
  curl -fsSL --retry 2 --max-time 300 -o "$tmp/mnem.tar.gz" "$MNEM_TARBALL_URL" || {
    log "ERROR: download failed: $MNEM_TARBALL_URL"; rm -rf "$tmp"; return 1; }
  curl -fsSL --retry 2 --max-time 30 -o "$tmp/mnem.tar.gz.sha256" "${MNEM_TARBALL_URL}.sha256" || {
    log "ERROR: sha256 download failed"; rm -rf "$tmp"; return 1; }
  ( cd "$tmp" && echo "$MNEM_TARBALL_SHA256  mnem.tar.gz" | sha256sum -c - ) >>"$LOG_FILE" 2>&1 || {
    log "ERROR: sha256 mismatch for mnem $MNEM_VERSION"; rm -rf "$tmp"; return 1; }
  tar xzf "$tmp/mnem.tar.gz" -C "$tmp" || { log "ERROR: extract failed"; rm -rf "$tmp"; return 1; }
  mkdir -p "$HOME/.local/bin" "$HOME/.local/bin/mnem-lib"
  cp "$tmp/mnem-x86_64-unknown-linux-gnu/bin/mnem" "$HOME/.local/bin/mnem"
  cp "$tmp/mnem-x86_64-unknown-linux-gnu/lib/libonnxruntime.so.1.20.1" "$HOME/.local/bin/mnem-lib/"
  chmod +x "$HOME/.local/bin/mnem"
  rm -rf "$tmp"
  [ "$("$MNEM" --version 2>/dev/null)" = "mnem $MNEM_VERSION" ] || {
    log "ERROR: installed mnem does not report $MNEM_VERSION"; return 1; }
  log "mnem $MNEM_VERSION installed"
  "$MNEM" doctor >>"$LOG_FILE" 2>&1 || log "WARN: 'mnem doctor' reported problems (see log)"
  return 0
}

# --- embedder: the bundled MiniLM model is NOT in the binary; mnem
# downloads ~92 MB from HuggingFace on first use. Pre-seed it so a
# restricted first run still works; failure here is a warning, not fatal —
# mnem will try its own download, and the final verification will fail
# loudly if retrieval ends up empty (mock embedder).
preseed_embedder() {
  local cache="$HOME/.cache/huggingface/hub/models--Xenova--all-MiniLM-L6-v2/resolve/main"
  mkdir -p "$cache/onnx"
  if [ -s "$cache/onnx/model.onnx" ] && [ -s "$cache/tokenizer.json" ]; then
    log "embedder model already cached"
    return 0
  fi
  log "pre-seeding MiniLM embedder model (~92 MB) ..."
  curl -fsSL --retry 2 --max-time 600 -o "$cache/onnx/model.onnx" "$HF_MODEL_URL" 2>>"$LOG_FILE" || {
    log "WARN: could not pre-seed model.onnx — mnem will try its own download on first use"
    return 0; }
  curl -fsSL --retry 2 --max-time 120 -o "$cache/tokenizer.json" "$HF_TOKENIZER_URL" 2>>"$LOG_FILE" || {
    log "WARN: could not pre-seed tokenizer.json — mnem will try its own download on first use"
    return 0; }
  log "embedder model pre-seeded"
  return 0
}

# --- mnem skill: best-effort (the "Skills: Install" task also installs it
# from skills-lock.json, so a failure here must not block the RAG build).
install_mnem_skill() {
  if ! command -v node >/dev/null 2>&1; then
    log "WARN: node not found — skipping mnem skill install (run 'npx skills install' later)"
    return 0
  fi
  log "installing mnem skill for Cline ..."
  if npx skills add EpicSpartanRyan/mnem-skill -a cline >>"$LOG_FILE" 2>&1; then
    log "mnem skill installed"
  else
    log "WARN: 'npx skills add EpicSpartanRyan/mnem-skill -a cline' failed — the skill is also in skills-lock.json, install it with 'npx skills install'"
  fi
  return 0
}

# --- graph init. NOTE: `mnem -R <dir> init` IGNORES -R (verified
# 2026-11-29: it initialised $HOME/.mnem instead) — init must run with
# the graph dir as the working directory.
init_graph() {
  mkdir -p "$GRAPH"
  if [ -d "$GRAPH/.mnem" ]; then
    log "graph already initialised at $GRAPH"
    return 0
  fi
  log "initialising graph at $GRAPH ..."
  ( cd "$GRAPH" && "$MNEM" init ) >>"$LOG_FILE" 2>&1 || {
    log "ERROR: mnem init failed"; return 1; }
  log "graph initialised"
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
# ingested; mnem chunks it. Returns 1 (warn, not fatal) on fetch failure.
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
# ingest aborts the WHOLE batch on one bad file, and package.json-style
# files get parsed as chat JSON and break it (verified step 5).
stage_rst_as_txt() {
  # stage_rst_as_txt <repo-dir> <stage-dir>: .rst as byte-identical .txt
  # copies (mnem 0.1.3 recursive ingest does NOT see .rst, only
  # .md/.txt/.json) plus every .md file as-is.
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

split_halves() {
  # split_halves <file> <outdir>: two halves at a line boundary.
  local file="$1" outdir="$2"
  local ext="${file##*.}"
  mkdir -p "$outdir"
  local total half
  total=$(wc -l < "$file")
  half=$(( (total + 1) / 2 ))
  head -n "$half" "$file" > "$outdir/part1.$ext"
  tail -n +"$((half + 1))" "$file" > "$outdir/part2.$ext"
}

ingest_file_simple() {
  # Single attempt, no split retry. Returns 1 on failure.
  local file="$1" slug="$2"
  "$MNEM" -R "$GRAPH" ingest "$file" --no-embed -m "ingest $slug: $(basename "$file")" >>"$LOG_FILE" 2>&1
}

ingest_file_safe() {
  # ingest_file_safe <slug> <file>: one file; on a 0.1.3 extractor panic
  # (exit 101) split in halves and retry each half; a half that still
  # panics is skipped and logged (docs stay incomplete for that file).
  local slug="$1" file="$2"
  if ingest_file_simple "$file" "$slug"; then
    return 0
  fi
  local rc=$?
  if [ "$rc" -eq 101 ]; then
    log "WARN: ingest panicked (exit 101) for $file — splitting in halves and retrying"
    local halves_dir="$STAGE_DIR/.split/$(echo "$slug-$(basename "$file")" | tr '/' '_')"
    rm -rf "$halves_dir"
    split_halves "$file" "$halves_dir"
    local ok=0
    ingest_file_simple "$halves_dir/part1.${file##*.}" "$slug" || ok=1
    ingest_file_simple "$halves_dir/part2.${file##*.}" "$slug" || ok=1
    if [ "$ok" -eq 0 ]; then return 0; fi
    log "WARN: split halves still failing for $file — SKIPPING (see $STATE_DIR/skipped.log)"
    echo "$slug: $file" >> "$STATE_DIR/skipped.log"
    return 1
  fi
  log "WARN: ingest failed (exit $rc) for $file — SKIPPING"
  echo "$slug: $file" >> "$STATE_DIR/skipped.log"
  return 1
}

ingest_dir() {
  # ingest_dir <slug> <dir>: recursive ingest of a staging dir; on failure
  # fall back to per-file ingest so one bad file cannot abort the batch.
  # Returns 0 if anything was ingested, 1 if nothing was.
  local slug="$1" dir="$2"
  log "ingest dir $slug: $dir"
  if "$MNEM" -R "$GRAPH" ingest "$dir" --recursive --no-embed -m "ingest $slug" >>"$LOG_FILE" 2>&1; then
    log "ingest dir $slug OK"
    return 0
  fi
  local rc=$?
  log "WARN: ingest dir $slug failed (exit $rc) — falling back to per-file ingest"
  local f ok=0 failed=0
  while IFS= read -r -d '' f; do
    if ingest_file_safe "$slug" "$f"; then ok=1; else failed=1; fi
  done < <(find "$dir" -type f \( -name '*.md' -o -name '*.txt' \) -print0 | sort -z)
  if [ "$ok" -eq 1 ]; then
    log "ingest dir $slug: per-file fallback ingested at least one file (some files may be skipped: $STATE_DIR/skipped.log)"
    return 0
  fi
  log "ERROR: ingest dir $slug: nothing ingested"
  return 1
}

ingest_chunks() {
  # ingest_chunks <slug> <src-subdir> <nchunks>: split the sorted file list
  # of a large subdir into N line-chunks and ingest each chunk dir
  # separately (used for godot-docs classes/ and tutorials/).
  local slug="$1" src="$2" n="$3"
  local list="$STATE_DIR/.${slug}-list.txt"
  ( cd "$src" && find . -type f \( -name '*.md' -o -name '*.txt' \) | sort ) > "$list"
  local total
  total=$(wc -l < "$list")
  if [ "$total" -eq 0 ]; then log "no files for $slug (skipping)"; return 0; fi
  local tmp
  tmp=$(mktemp -d)
  split -n "l/$n" --numeric-suffixes=1 --suffix-length=2 "$list" "$tmp/chunk-"
  local chunk_list chunk_dir failed=0 nn rel
  for chunk_list in "$tmp"/chunk-*; do
    nn=${chunk_list##*-}
    chunk_dir="$STATE_DIR/.${slug}-chunk-${nn}"
    rm -rf "$chunk_dir"; mkdir -p "$chunk_dir"
    while IFS= read -r rel; do
      rel=${rel#./}
      [ -n "$rel" ] || continue
      mkdir -p "$chunk_dir/$(dirname "$rel")"
      cp "$src/$rel" "$chunk_dir/$rel"
    done < "$chunk_list"
    [ -n "$(find "$chunk_dir" -type f | head -1)" ] || continue
    ingest_dir "${slug}-${nn}" "$chunk_dir" || failed=1
  done
  rm -rf "$tmp"
  return $failed
}

# ------------------------------------------------------------- sources ----
# Each src_* function stages then ingests one source and returns 0/1.
# run_source() wraps them with resume markers.

src_godot_docs() {
  local clone="$SOURCES_DIR/godot-docs" stage="$STAGE_DIR/godot-docs"
  clone_at "https://github.com/godotengine/godot-docs.git" "$clone" "$GODOT_DOCS_SHA" || return 1
  stage_rst_as_txt "$clone" "$stage"
  # Top-level files (root .rst/.md) first.
  local root="$STAGE_DIR/godot-docs-root"
  rm -rf "$root"; mkdir -p "$root"
  find "$stage" -maxdepth 1 -type f \( -name '*.md' -o -name '*.txt' \) -exec cp {} "$root/" \;
  ingest_dir "godot-docs-root" "$root" || return 1
  # One batch per top-level section; classes/ and tutorials/ are too big
  # for one ingest, so they are split into 8 and 3 chunks respectively
  # (same split as step 5 of the setup).
  local d
  for d in about community engine_details getting_started; do
    [ -d "$stage/$d" ] && { ingest_dir "godot-docs-$d" "$stage/$d" || return 1; }
  done
  ingest_chunks "godot-docs-classes" "$stage/classes" 8 || return 1
  ingest_chunks "godot-docs-tutorials" "$stage/tutorials" 3 || return 1
  return 0
}

src_nakama_docs() {
  local clone="$SOURCES_DIR/nakama-docs" stage="$STAGE_DIR/nakama-docs"
  clone_at "https://github.com/heroiclabs/nakama-docs.git" "$clone" "$NAKAMA_DOCS_SHA" || return 1
  stage_md_except "$clone" "$stage" "docs/nakama/guides/gamesparks-migration.md"
  ingest_dir "nakama-docs" "$stage" || return 1
  # gamesparks-migration.md panics the 0.1.3 entity extractor as one file:
  # split it on '## ' headings first (13 sections + preamble; step 5 used
  # 8 section files for the first part and one file for the rest).
  local split="$STAGE_DIR/nakama-docs-gamesparks-split"
  rm -rf "$split"
  split_h2 "$clone/docs/nakama/guides/gamesparks-migration.md" "$split"
  ingest_dir "nakama-docs-gamesparks" "$split" || return 1
  return 0
}

src_nakamaclient() {
  local clone="$SOURCES_DIR/nakama-dotnet" stage="$STAGE_DIR/nakamaclient"
  clone_at "https://github.com/heroiclabs/nakama-dotnet.git" "$clone" "$NAKAMA_DOTNET_SHA" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$stage/" || return 1
  ingest_dir "nakamaclient" "$stage" || return 1
  return 0
}

src_di() {
  local stage="$STAGE_DIR/di"
  mkdir -p "$stage"
  fetch_text "https://learn.microsoft.com/en-us/dotnet/core/extensions/dependency-injection" "$stage/dependency-injection-overview.txt" || return 1
  fetch_text "https://learn.microsoft.com/en-us/dotnet/core/extensions/dependency-injection-guidelines" "$stage/dependency-injection-guidelines.txt" || return 1
  ingest_dir "di" "$stage" || return 1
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
  ingest_dir "testcontainers-net" "$stage" || return 1
  return 0
}

src_backtrace() {
  local clone="$SOURCES_DIR/backtrace-csharp" stage="$STAGE_DIR/backtrace"
  clone_at "https://github.com/backtrace-labs/backtrace-csharp.git" "$clone" "$BACKTRACE_SHA" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$stage/" || return 1
  ingest_dir "backtrace" "$stage" || return 1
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
  ingest_dir "discordrpc" "$stage" || return 1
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
  ingest_dir "testsdk" "$stage" || return 1
  return 0
}

src_xunit_runner_vs() {
  local clone="$SOURCES_DIR/visualstudio.xunit" stage="$STAGE_DIR/xunit-runner-vs"
  clone_at "https://github.com/xunit/visualstudio.xunit.git" "$clone" "$XUNIT_RUNNER_VS_SHA" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$stage/" || return 1
  ingest_dir "xunit-runner-vs" "$stage" || return 1
  return 0
}

src_xunit() {
  local clone="$SOURCES_DIR/xunit" stage="$STAGE_DIR/xunit"
  clone_at "https://github.com/xunit/xunit.git" "$clone" "$XUNIT_SHA" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$stage/xunit-readme.md" || return 1
  fetch_text "https://xunit.net/docs/getting-started/v3/getting-started" "$stage/xunit-v3-getting-started.txt" || return 1
  fetch_text "https://xunit.net/docs/getting-started/v3/microsoft-testing-platform" "$stage/xunit-v3-mtp.txt" || return 1
  ingest_dir "xunit" "$stage" || return 1
  return 0
}

src_gdplug() {
  local clone="$SOURCES_DIR/gd-plug" stage="$STAGE_DIR/gd-plug"
  clone_at "https://github.com/imjp94/gd-plug.git" "$clone" "$GDPLUG_SHA" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$clone/CHANGELOG.md" "$stage/" || return 1
  ingest_dir "gd-plug" "$stage" || return 1
  return 0
}

src_gut() {
  local clone="$SOURCES_DIR/Gut" stage="$STAGE_DIR/gut"
  clone_at "https://github.com/bitwes/Gut.git" "$clone" "$GUT_SHA" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$clone/GODOT_4_README.md" "$clone/CHANGES.md" "$stage/" || return 1
  # CHANGES.md panicked the 0.1.3 extractor in the earlier run; ingest_dir
  # falls back to per-file ingest and ingest_file_safe splits on panic.
  ( cd "$clone/documentation/docs" && find . -type f \( -name '*.md' -o -name '*.rst' \) | sort ) | while IFS= read -r rel; do
    rel=${rel#./}
    mkdir -p "$stage/docs/$(dirname "$rel")"
    if [ "${rel##*.}" = "rst" ]; then
      cp "$clone/documentation/docs/$rel" "$stage/docs/${rel%.rst}.txt"
    else
      cp "$clone/documentation/docs/$rel" "$stage/docs/$rel"
    fi
  done
  ingest_dir "gut" "$stage" || return 1
  return 0
}

src_aseprite_wizard() {
  local clone="$SOURCES_DIR/godot-aseprite-wizard" stage="$STAGE_DIR/aseprite-wizard"
  clone_at "https://github.com/viniciusgerevini/godot-aseprite-wizard.git" "$clone" "$ASEPRITE_WIZARD_SHA" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$clone/CHANGELOG.md" "$stage/" || return 1
  # CHANGELOG.md panicked the 0.1.3 extractor in the earlier run (byte
  # index 81); same per-file/split fallback as for Gut applies.
  ( cd "$clone/docs/en" && find . -type f -name '*.md' | sort ) | while IFS= read -r rel; do
    rel=${rel#./}
    mkdir -p "$stage/docs-en/$(dirname "$rel")"
    cp "$clone/docs/en/$rel" "$stage/docs-en/$rel"
  done
  ingest_dir "aseprite-wizard" "$stage" || return 1
  return 0
}

src_nakama_runtime() {
  local clone="$SOURCES_DIR/nakama-common" stage="$STAGE_DIR/nakama-runtime"
  clone_at "https://github.com/heroiclabs/nakama-common.git" "$clone" "$NAKAMA_COMMON_SHA" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$stage/nakama-common-readme.md" || return 1
  fetch_text "https://pkg.go.dev/github.com/heroiclabs/nakama-common/runtime" "$stage/pkg-go-dev-nakama-common-runtime.txt" || return 1
  ingest_dir "nakama-runtime" "$stage" || return 1
  return 0
}

src_do() {
  local clone="$SOURCES_DIR/do" stage="$STAGE_DIR/do"
  clone_at "https://github.com/samber/do.git" "$clone" "$DO_SHA" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$stage/" || return 1
  fetch_text "https://pkg.go.dev/github.com/samber/do/v2" "$stage/pkg-go-dev-samber-do-v2.txt" || return 1
  ingest_dir "do" "$stage" || return 1
  return 0
}

src_ttlcache() {
  local clone="$SOURCES_DIR/ttlcache" stage="$STAGE_DIR/ttlcache"
  clone_at "https://github.com/jellydator/ttlcache.git" "$clone" "$TTLCACHE_SHA" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$stage/" || return 1
  fetch_text "https://pkg.go.dev/github.com/jellydator/ttlcache/v3" "$stage/pkg-go-dev-ttlcache-v3.txt" || return 1
  ingest_dir "ttlcache" "$stage" || return 1
  return 0
}

src_ark() {
  local clone="$SOURCES_DIR/ark" stage="$STAGE_DIR/ark"
  clone_at "https://github.com/mlange-42/ark.git" "$clone" "$ARK_SHA" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$stage/" || return 1
  fetch_text "https://pkg.go.dev/github.com/mlange-42/ark/ecs" "$stage/pkg-go-dev-ark-ecs.txt" || return 1
  ingest_dir "ark" "$stage" || return 1
  return 0
}

src_ark_serde() {
  local clone="$SOURCES_DIR/ark-serde" stage="$STAGE_DIR/ark-serde"
  clone_at "https://github.com/mlange-42/ark-serde.git" "$clone" "$ARK_SERDE_SHA" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$stage/" || return 1
  fetch_text "https://pkg.go.dev/github.com/mlange-42/ark-serde" "$stage/pkg-go-dev-ark-serde.txt" || return 1
  ingest_dir "ark-serde" "$stage" || return 1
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
  ingest_dir "ark-tools" "$stage" || return 1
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
  ingest_dir "testify" "$stage" || return 1
  return 0
}

src_testcontainers_go() {
  local clone="$SOURCES_DIR/testcontainers-go" stage="$STAGE_DIR/testcontainers-go"
  clone_at "https://github.com/testcontainers/testcontainers-go.git" "$clone" "$TESTCONTAINERS_GO_TAG" || return 1
  mkdir -p "$stage"
  cp "$clone/README.md" "$clone/docs/quickstart.md" "$stage/" || return 1
  fetch_text "https://pkg.go.dev/github.com/testcontainers/testcontainers-go@v0.44.0" "$stage/pkg-go-dev-testcontainers-go.txt" || return 1
  fetch_text "https://golang.testcontainers.org/quickstart/" "$stage/testcontainers-go-quickstart.txt" || return 1
  ingest_dir "testcontainers-go" "$stage" || return 1
  return 0
}

src_s3() {
  local stage="$STAGE_DIR/s3"
  mkdir -p "$stage"
  fetch_text "https://pkg.go.dev/github.com/aws/aws-sdk-go-v2/service/s3@v1.114.0" "$stage/pkg-go-dev-aws-sdk-go-v2-s3.txt" || return 1
  curl -fsSL --retry 2 --max-time 60 -o "$stage/aws-sdk-go-v2-readme.md" \
    "https://raw.githubusercontent.com/aws/aws-sdk-go-v2/main/README.md" 2>>"$LOG_FILE" || {
    log "WARN: aws-sdk-go-v2 README fetch failed (continuing with pkg.go.dev page only)"; }
  ingest_dir "s3" "$stage" || return 1
  return 0
}

# --------------------------------------------------------- verification ---
verify_retrieval() {
  # verify_retrieval <query>: PASS if a Doc/Chunk hit appears. Sequential
  # on purpose — never run two `mnem retrieve` in parallel (DB lock).
  local query="$1"
  log "verify retrieve: $query"
  local out
  out=$("$MNEM" -R "$GRAPH" retrieve "$query" 2>&1) || {
    log "FAIL: retrieve error for: $query"; return 1; }
  echo "$out" | head -16 | tee -a "$LOG_FILE"
  if echo "$out" | grep -qE 'ntype: (Doc|Chunk)'; then
    log "verify OK: Doc/Chunk hit present"
    return 0
  fi
  log "FAIL: no Doc/Chunk hit for: $query"
  return 1
}

# ----------------------------------------------------------------- main ---
usage() {
  cat <<'EOF'
Usage: bash docs/build-rag.sh [--force] [--help]

Builds the GodotNakama documentation RAG graph (mnem 0.1.3) at
$HOME/.godotnakama-rag/graph (override with RAG_DIR).

  --force   Redo every source (ignores done markers; the graph is kept).
  --help    Show this help.

Expected duration: several hours. Run in the background:
  nohup bash docs/build-rag.sh > /tmp/build-rag.out 2>&1 &
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --force) FORCE=1; shift ;;
    --help|-h) usage; exit 0 ;;
    *) log "ERROR: unknown argument: $1"; usage; exit 1 ;;
  esac
done

log "build-rag start (mnem $MNEM_VERSION, RAG_DIR=$RAG_DIR, force=$FORCE)"
need git; need curl; need tar; need sha256sum

install_mnem || { log "FATAL: mnem install failed"; exit 1; }
preseed_embedder
install_mnem_skill
init_graph || { log "FATAL: graph init failed"; exit 1; }

mkdir -p "$SOURCES_DIR" "$STAGE_DIR"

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

# Final reindex (embeddings were deferred with --no-embed; a single
# reindex backfills everything — this is the slowest single step, a
# reindex of ~70 nodes took ~11 minutes in the earlier run).
if [ "$RAN_ANYTHING" -eq 1 ] || [ "$FORCE" -eq 1 ]; then
  log "final reindex ..."
  if "$MNEM" -R "$GRAPH" reindex >>"$LOG_FILE" 2>&1; then
    log "reindex OK"
  else
    log "ERROR: reindex failed"
    FAILED_COUNT=$((FAILED_COUNT + 1))
  fi
else
  log "nothing ingested this run (all sources already done) — skipping reindex"
fi

log "graph stats:"
"$MNEM" -R "$GRAPH" stats 2>&1 | tee -a "$LOG_FILE"

# Verification: three sequential retrieves (never in parallel — DB lock).
# Retrieve is entity-noisy, so success = a Doc/Chunk hit, not an Entity.
log "verification retrieves ..."
verify_retrieval "how to create a CharacterBody2D player" || FAILED_COUNT=$((FAILED_COUNT + 1))
verify_retrieval "Nakama realtime multiplayer match" || FAILED_COUNT=$((FAILED_COUNT + 1))
verify_retrieval "ark ECS World entity component" || FAILED_COUNT=$((FAILED_COUNT + 1))

log "================ build-rag summary ================"
log "graph:      $GRAPH"
log "log file:   $LOG_FILE"
log "failed sources/steps: $FAILED_COUNT"
[ -f "$STATE_DIR/failed.log" ] && log "failed slugs: $(tr '\n' ' ' < "$STATE_DIR/failed.log")"
[ -f "$STATE_DIR/skipped.log" ] && log "skipped files: $(wc -l < "$STATE_DIR/skipped.log") (see $STATE_DIR/skipped.log)"
log "query the graph: mnem -R $GRAPH retrieve \"<your question>\""
log "or point Cline's mnem MCP server at $GRAPH (see the mnem skill)."
if [ "$FAILED_COUNT" -eq 0 ]; then
  log "build-rag DONE (all sources ingested, verification passed)"
  exit 0
fi
log "build-rag DONE WITH FAILURES ($FAILED_COUNT) — re-run to resume; done sources are skipped"
exit 1
