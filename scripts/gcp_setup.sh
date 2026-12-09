#!/usr/bin/env bash
# Initialize Google Cloud CLI (gcloud), bind project/billing, enable Cloud Run GPU APIs,
# and print official links for claiming monthly Google Developer Program GCP credits.
set -euo pipefail

SLOT="${1:-acc1}"
PROJECT_ID="${2:-}"
GCLOUD_DIR="${HOME}/.config/gcloud-${SLOT}"

if ! command -v gcloud >/dev/null 2>&1; then
  echo "gcloud CLI not found. Install it first:"
  echo "  macOS : brew install --cask google-cloud-sdk"
  echo "  Linux : curl -sSL https://sdk.cloud.google.com | bash"
  exit 1
fi

mkdir -p "$GCLOUD_DIR"
chmod 700 "$GCLOUD_DIR"
export CLOUDSDK_CONFIG="$GCLOUD_DIR"

echo "=== 1. Login gcloud & ADC (isolated dir: ${GCLOUD_DIR}) ==="
gcloud auth login
gcloud auth application-default login \
  --scopes="https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/colaboratory"

echo ""
echo "=== 2. Check Available Billing Accounts & Projects ==="
gcloud billing accounts list || true
gcloud projects list || true

if [[ -n "$PROJECT_ID" ]]; then
  echo ""
  echo "=== 3. Set Active Project (${PROJECT_ID}) & Enable Cloud Run / Monitoring APIs ==="
  gcloud config set project "$PROJECT_ID"
  gcloud services enable \
    run.googleapis.com \
    cloudbuild.googleapis.com \
    artifactregistry.googleapis.com \
    monitoring.googleapis.com \
    cloudbilling.googleapis.com \
    compute.googleapis.com
fi

echo ""
echo "=== 4. Claim Monthly Google Developer Program / AI Ultra GCP Credits ==="
echo "  Developer Benefits Portal : https://developers.google.com/profile"
echo "  GCP Billing Credits Page  : https://console.cloud.google.com/billing"
echo "  Next: put your project_id & monthly_credit_usd into config.json, then run:"
echo "    python3 -m colab_hunter gcp-check"
echo "    python3 -m colab_hunter credit-remind --force"
