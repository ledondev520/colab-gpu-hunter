#!/usr/bin/env bash
# Deploy a zero-idle (--min-instances=0) Cloud Run GPU fallback service.
# Costs $0 when Colab GPU is online; wakes on demand during Colab cold start or rotation.
#
# Required env vars:
#   PROJECT_ID   : GCP project ID
#   MODEL_URL    : Direct GGUF download URL (or mount GCS_BUCKET with MODEL_FILE)
# Optional env vars:
#   REGION       : default us-central1
#   SERVICE_NAME : default colab-fallback-llm
#   GPU_TYPE     : nvidia-l4 (default, 24GB) or nvidia-rtx-pro-6000 (96GB)
#   MODEL_FILE   : default model.gguf
#   MODEL_ID     : default fallback-llm
#   GCS_BUCKET   : optional GCS bucket name mounted at /models for fast cold boots
#   API_KEY      : optional Bearer API key
set -euo pipefail

PROJECT_ID="${PROJECT_ID:-}"
REGION="${REGION:-us-central1}"
SERVICE_NAME="${SERVICE_NAME:-colab-fallback-llm}"
GPU_TYPE="${GPU_TYPE:-nvidia-l4}"
MODEL_FILE="${MODEL_FILE:-model.gguf}"
MODEL_ID="${MODEL_ID:-fallback-llm}"
MODEL_URL="${MODEL_URL:-}"
GCS_BUCKET="${GCS_BUCKET:-}"
API_KEY="${API_KEY:-}"

if [[ -z "$PROJECT_ID" ]]; then
  echo "Usage: PROJECT_ID=your-project MODEL_URL=https://.../model.gguf $0"
  exit 1
fi
if [[ -z "$MODEL_URL" && -z "$GCS_BUCKET" ]]; then
  echo "Error: set either MODEL_URL or GCS_BUCKET."
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
IMAGE="gcr.io/${PROJECT_ID}/${SERVICE_NAME}:latest"

CPU="8"
MEM="32Gi"
if [[ "$GPU_TYPE" == "nvidia-rtx-pro-6000" ]]; then
  CPU="20"
  MEM="80Gi"
fi

echo "=== 1. Building Cloud Run GPU image via Cloud Build ==="
gcloud builds submit "$SCRIPT_DIR" --project="$PROJECT_ID" --tag="$IMAGE"

echo "=== 2. Deploying ${SERVICE_NAME} (${GPU_TYPE}, min-instances=0) ==="
ENV_STR="MODEL_ID=${MODEL_ID},MODEL_FILE=${MODEL_FILE}"
[[ -n "$MODEL_URL" ]] && ENV_STR="${ENV_STR},MODEL_URL=${MODEL_URL}"
[[ -n "$API_KEY" ]] && ENV_STR="${ENV_STR},API_KEY=${API_KEY}"

DEPLOY_ARGS=(
  run deploy "$SERVICE_NAME"
  --project="$PROJECT_ID"
  --region="$REGION"
  --image="$IMAGE"
  --cpu="$CPU" --memory="$MEM"
  --gpu=1 --gpu-type="$GPU_TYPE"
  --no-gpu-zonal-redundancy
  --min-instances=0 --max-instances=1
  --concurrency=8 --timeout=300
  --set-env-vars="$ENV_STR"
  --allow-unauthenticated
)

if [[ -n "$GCS_BUCKET" ]]; then
  DEPLOY_ARGS+=(
    --add-volume="name=models,type=cloud-storage,bucket=${GCS_BUCKET},readonly=true"
    --add-volume-mount="volume=models,mount-path=/models"
  )
fi

gcloud "${DEPLOY_ARGS[@]}"
URL="$(gcloud run services describe "$SERVICE_NAME" --project="$PROJECT_ID" --region="$REGION" --format='value(status.url)')"
echo ""
echo "Cloud Run GPU fallback deployed: ${URL}"
echo "Put this URL into deploy/nginx-fallback.example.conf (@backup_backend)."
