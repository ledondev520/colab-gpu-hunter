#!/usr/bin/env bash
set -euo pipefail

LLAMA_BIN="$(find /opt/llama -name llama-server -type f | head -n 1)"
if [[ -z "$LLAMA_BIN" ]]; then
  echo "Error: llama-server not found under /opt/llama" >&2
  exit 1
fi

SO_DIRS="$(find /opt/llama -name '*.so*' -exec dirname {} \; | sort -u | tr '\n' ':')"
export LD_LIBRARY_PATH="${SO_DIRS}${LD_LIBRARY_PATH:-}"

MODEL_DIR="${MODEL_DIR:-/models}"
MODEL_FILE="${MODEL_FILE:-model.gguf}"
MODEL_PATH="${MODEL_DIR}/${MODEL_FILE}"
mkdir -p "$MODEL_DIR"

if [[ -n "${MODEL_FILES:-}" ]]; then
  if [[ "${REQUIRE_IAM:-0}" != "1" && -z "${API_KEY:-}" ]]; then
    echo "Error: a Qwen4 deployment requires IAM or a Secret Manager API key." >&2
    exit 1
  fi
  IFS=: read -ra shards <<< "$MODEL_FILES"
  for artifact in "${shards[@]}"; do
    if [[ "$artifact" == */* || ! -s "$MODEL_DIR/$artifact" ]]; then
      echo "Error: a required model artifact is missing from the mounted directory." >&2
      exit 1
    fi
  done
fi

# Download model on cold start if not already mounted from GCS FUSE volume
if [[ ! -s "$MODEL_PATH" ]]; then
  if [[ -z "${MODEL_URL:-}" ]]; then
    echo "Error: MODEL_PATH (${MODEL_PATH}) missing and MODEL_URL not set." >&2
    exit 1
  fi
  echo "Downloading ${MODEL_FILE} from MODEL_URL..."
  aria2c -x16 -s16 -k16M --file-allocation=none --continue=true \
    -d "$MODEL_DIR" -o "$MODEL_FILE" "$MODEL_URL"
fi

ARGS=(
  -m "$MODEL_PATH"
  --host 0.0.0.0
  --port "${PORT:-8080}"
  --alias "${MODEL_ID:-fallback-llm}"
  --jinja --flash-attn on -ngl 99
  --ctx-size "${CTX_SIZE:-32768}"
  -ctk q8_0 -ctv q8_0
  --parallel "${PARALLEL:-2}"
  --metrics
)

if [[ -n "${MMPROJ_FILE:-}" && -s "${MODEL_DIR}/${MMPROJ_FILE}" ]]; then
  ARGS+=(--mmproj "${MODEL_DIR}/${MMPROJ_FILE}")
fi
if [[ -n "${API_KEY:-}" ]]; then
  ARGS+=(--api-key "$API_KEY")
fi

exec "$LLAMA_BIN" "${ARGS[@]}"
