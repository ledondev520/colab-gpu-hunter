#!/usr/bin/env bash
set -euo pipefail

SLOT="${1:-}"
if [[ -z "$SLOT" ]]; then
  echo "Usage: $0 <account_slot>   (e.g. ./scripts/auth_account.sh acc1)"
  exit 1
fi

if ! command -v gcloud >/dev/null 2>&1; then
  echo "Error: gcloud CLI not found. Install Google Cloud SDK first."
  exit 1
fi

GCLOUD_DIR="${HOME}/.config/gcloud-${SLOT}"
COLAB_DIR="${HOME}/.config/colab-cli"
mkdir -p "$GCLOUD_DIR" "$COLAB_DIR"
chmod 700 "$GCLOUD_DIR"

echo "Authorizing Google Colab ADC credentials for slot: ${SLOT}"
echo "Credentials will be stored isolated under: ${GCLOUD_DIR}"
CLOUDSDK_CONFIG="$GCLOUD_DIR" gcloud auth application-default login \
  --scopes="https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/colaboratory"

ADC_FILE="${GCLOUD_DIR}/application_default_credentials.json"
if [[ -f "$ADC_FILE" ]]; then
  chmod 600 "$ADC_FILE"
  echo "Done! Saved ADC file: ${ADC_FILE}"
  echo "Verify with: GOOGLE_APPLICATION_CREDENTIALS=${ADC_FILE} colab --auth=adc --config ${COLAB_DIR}/${SLOT}.json usage"
else
  echo "Error: ADC file was not created at ${ADC_FILE}"
  exit 1
fi
